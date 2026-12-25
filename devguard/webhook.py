"""Minimal Shopify `orders/create` webhook receiver (stdlib only).

    SHOPIFY_WEBHOOK_SECRET=...  python -m devguard.webhook --port 8080

Set the webhook's API version to 2026-10 in Shopify (SHOPIFY_API_VERSION defaults to it).

On each order: verify HMAC, fill in fields newer payloads dropped (see shopify.py),
store it, add it to the in-memory incremental engine (engine.py) and re-score every group
it touched (the sweep). Any order whose decision changed is re-tagged in Shopify: an earlier order
that a new one just linked to gets its hold, and a hold that no longer holds up is
cleared. Tags (devguard-hold / devguard-review) drive a Shopify Flow that holds fulfillment.
Tagging only happens when SHOPIFY_SHOP and SHOPIFY_ADMIN_TOKEN are set; without them it
logs what it would do (dry run).

    python -m devguard.webhook --sweep      # re-score now, e.g. after editing drop.json
    python -m devguard.webhook --quiet      # log only holds, reviews and re-tags (load tests)

The engine is rebuilt from the database at startup and whenever orders age out of the
window, so per-order cost stays well under a millisecond at tens of thousands of orders.

Point this at a Shopify *development store* you own while building it.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import netlists
from .engine import Engine
from .score import Verdict, score_cluster
from .shopify import API_VERSION, credentials, enrich, retag
from .signals import DropConfig

def _env(name: str, default=None):
    """DEVGUARD_<name>, or the old DEJIG_<name> from before the rename."""
    return os.environ.get(f"DEVGUARD_{name}", os.environ.get(f"DEJIG_{name}", default))


WINDOW_HOURS = int(_env("WINDOW_HOURS", "48"))
DB_PATH = _env("DB", "data/orders.db")
DROP = DropConfig.load(
    _env("DROP")
)  # path to drop.json; reload on restart
QUIET = False
LOCK = threading.Lock()  # one order at a time through the engine and the database
_seq = 0                 # processing order, so concurrent clients can replay changes in order


def verify_hmac(body: bytes, header: str | None, secret: str) -> bool:
    if not header:
        return False
    digest = base64.b64encode(
        hmac.new(secret.encode(), body, hashlib.sha256).digest()
    ).decode()
    return hmac.compare_digest(digest, header)


def db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute(
        "CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, created_at TEXT, body TEXT)"
    )
    cols = {r[1] for r in con.execute("PRAGMA table_info(orders)")}
    for col, typ in (("decision", "TEXT"), ("score", "INTEGER")):  # what Shopify is tagged with
        if col not in cols:
            con.execute(f"ALTER TABLE orders ADD COLUMN {col} {typ}")
    return con


def _since() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=WINDOW_HOURS)).isoformat()


def recent_orders(con) -> list[dict]:
    return [json.loads(b) for (b,) in
            con.execute("SELECT body FROM orders WHERE created_at >= ?", (_since(),))]


def tags_for(decision: str | None, score: int | None) -> list[str]:
    if not decision or decision == "allow":
        return []
    return [f"devguard-{decision}", f"devguard-score-{score}"]


@dataclass
class State:
    engine: Engine
    tagged: dict = field(default_factory=dict)  # order id -> (decision, score) in Shopify
    oldest: str = ""                            # earliest created_at in the engine


_states: dict = {}  # connection -> State


def _rebuild(con) -> State:
    orders = recent_orders(con)
    eng = Engine(DROP)
    for o in sorted(orders, key=lambda o: o.get("created_at") or ""):
        eng.add(o)
    tagged = {i: (d, s) for i, d, s in con.execute("SELECT id, decision, score FROM orders")}
    st = State(eng, tagged, min((o.get("created_at") or "" for o in orders), default=""))
    _states[con] = st
    return st


def _state(con) -> State:
    st = _states.get(con)
    if st is None:
        return _rebuild(con)
    # Orders that aged out still sit in the engine: rebuild about once an hour for them.
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=WINDOW_HOURS + 1)).isoformat()
    if st.oldest and st.oldest < cutoff:
        return _rebuild(con)
    return st


def _apply(con, st: State, verdicts: dict[str, Verdict], new_id: str | None) -> list[dict]:
    """Re-tag orders whose decision changed. Returns changes to orders other than new_id."""
    changes = []
    for oid, v in verdicts.items():
        old_d, old_s = st.tagged.get(oid, (None, None))
        if (old_d or "allow") == v.decision:
            if old_d is None:
                st.tagged[oid] = (v.decision, v.score)
                con.execute("UPDATE orders SET decision = ?, score = ? WHERE id = ?",
                            (v.decision, v.score, oid))
            continue
        try:
            retag(oid, remove=tags_for(old_d, old_s), add=tags_for(v.decision, v.score))
        except Exception as e:  # leave the stored decision alone so the next sweep retries
            print(f"  tagging {oid} failed: {e}")
            continue
        st.tagged[oid] = (v.decision, v.score)
        con.execute("UPDATE orders SET decision = ?, score = ? WHERE id = ?",
                    (v.decision, v.score, oid))
        if oid != new_id:
            changes.append({"id": oid, "from": old_d or "allow", "to": v.decision,
                            "score": v.score})
            if not QUIET or v.decision != "allow" or old_d == "hold":
                print(f"  sweep: order {oid} {old_d or 'allow'} -> {v.decision} ({v.score})")
    con.commit()
    return changes


def sweep(con, new_id: str | None = None) -> tuple[dict, list[dict]]:
    """Rebuild from the database and re-score every group in the window."""
    st = _rebuild(con)
    verdicts = {}
    for c in st.engine.clusters():
        v = score_cluster(c, DROP)
        for oid in v.order_ids:
            verdicts[oid] = v
    return verdicts, _apply(con, st, verdicts, new_id)


def handle_order(order: dict, con) -> dict:
    order = enrich(order)  # 2026-10 payloads lack card BIN and orders_count
    global _seq
    oid = str(order["id"])
    created = order.get("created_at") or datetime.now(timezone.utc).isoformat()
    order["created_at"] = created
    with LOCK:
        _seq += 1
        seq = _seq
        # Upsert, not replace: a webhook retry must not forget how the order is tagged.
        con.execute(
            "INSERT INTO orders (id, created_at, body) VALUES (?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET created_at = excluded.created_at, body = excluded.body",
            (oid, created, json.dumps(order)),
        )
        st = _state(con)
        if created < _since():  # too old to link with anything in the window
            con.commit()
            return {"id": oid, "seq": seq, "decision": "allow", "score": 0, "reasons": [],
                    "order_ids": [oid], "changed": []}
        verdicts = {}
        for c in st.engine.clusters_of(st.engine.add(order)):
            v = score_cluster(c, DROP)
            for i in v.order_ids:
                verdicts[i] = v
        changes = _apply(con, st, verdicts, oid)
    v = verdicts[oid]
    if not QUIET or v.decision != "allow":
        print(f"order {oid}: {v.decision} ({v.score}) cluster={len(v.order_ids)}")
        for r in v.reasons:
            print(f"   {r}")
    return {"id": oid, "seq": seq, "decision": v.decision, "score": v.score,
            "reasons": v.reasons, "order_ids": v.order_ids, "changed": changes}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        secret = os.environ.get("SHOPIFY_WEBHOOK_SECRET", "")
        if not secret or not verify_hmac(
            body, self.headers.get("X-Shopify-Hmac-Sha256"), secret
        ):
            self.send_response(401)
            self.end_headers()
            return
        # Acknowledge fast; Shopify retries if it waits > 5s. Fine for a demo to do it inline.
        result = handle_order(json.loads(body), self.server.con)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

    def log_message(self, fmt, *args):
        if not QUIET:
            super().log_message(fmt, *args)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--sweep", action="store_true", help="re-score stored orders once and exit")
    ap.add_argument("--quiet", action="store_true", help="log only holds, reviews and re-tags")
    a = ap.parse_args()
    global QUIET
    QUIET = a.quiet
    if note := netlists.attach(DROP):
        print(note)
    if a.sweep:
        _, changes = sweep(db())
        print(f"sweep done: {len(changes)} order(s) changed")
        return
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.con = db()
    st = _rebuild(srv.con)
    print(f"loaded {len(st.engine)} orders from the last {WINDOW_HOURS}h")
    print(
        f"listening on http://127.0.0.1:{a.port}  (window {WINDOW_HOURS}h, db {DB_PATH}, "
        f"API {API_VERSION}, {'live' if credentials() else 'dry run'})"
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
