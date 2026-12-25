"""Drop report and review page for a store owner (stdlib only, runs on your computer).

    python3 -m devguard.review data/orders.json --drop data/drop.json
    python3 -m devguard.review orders_export.csv --go-live 2026-11-28T12:00:00-05:00
    python3 -m devguard.review data/orders.db --drop data/drop.json     # webhook's orders

Shows each suspicious group with its reasons and records Hold or Approve for it, in
<orders file>.reviews.db. Report only: nothing is sent to Shopify, no order changes.
The page can export those decisions as CSV: the labels that public data couldn't give.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import secrets
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import netlists
from .report import WINDOW_HOURS, build, load_orders
from .signals import DropConfig

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "review.html")
LABELS = ("hold", "approve")
MAX_BODY = 5_000_000


class Reviews:
    """The owner's decision per order. Per order, not per group, because groups change
    as more orders arrive and one real customer can sit inside a bad group."""

    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.con = sqlite3.connect(path, check_same_thread=False)
        # created_at guards against another file reusing the same order ids
        self.con.execute("CREATE TABLE IF NOT EXISTS reviews (order_id TEXT PRIMARY KEY, "
                         "created_at TEXT, label TEXT, decided_at TEXT)")
        self.con.commit()

    def set(self, orders: list[tuple[str, str]], label: str | None) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock, self.con:
            if label is None:
                self.con.executemany("DELETE FROM reviews WHERE order_id = ?",
                                     [(i,) for i, _ in orders])
            else:
                self.con.executemany("INSERT OR REPLACE INTO reviews VALUES (?, ?, ?, ?)",
                                     [(i, c, label, now) for i, c in orders])

    def all(self) -> dict[str, tuple[str, str, str]]:
        with self.lock:
            return {i: (c, label, at) for i, c, label, at in
                    self.con.execute("SELECT * FROM reviews")}


class App:
    def __init__(self, path: str, cfg: DropConfig, reviews: str, hours: int = WINDOW_HOURS):
        self.path, self.cfg, self.hours = path, cfg, hours
        self.reviews = Reviews(reviews)
        self.reload()

    def reload(self) -> None:
        report = build(load_orders(self.path), self.cfg, self.hours)
        report["source"] = os.path.basename(self.path)
        orders = {o["id"]: (g, o) for g in report["groups"] + report["spot"] for o in g["orders"]}
        self.report, self.orders = report, orders

    def labels(self) -> dict[str, str]:
        return {i: label for i, (c, label, _) in self.reviews.all().items()
                if i in self.orders and self.orders[i][1]["created_at"] == c}

    def decide(self, ids, label) -> None:
        if label is not None and label not in LABELS:
            raise ValueError("label must be hold, approve or null")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError("order_ids must be a non-empty list of strings")
        unknown = [i for i in ids if i not in self.orders]
        if unknown:
            raise ValueError(f"not in this report: {', '.join(unknown[:5])}")
        self.reviews.set([(i, self.orders[i][1]["created_at"]) for i in ids], label)

    def labels_csv(self) -> str:
        """Decisions without names, full emails or street addresses. The reasons can still
        quote a private email domain or an IP range, so it isn't fully anonymous."""
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["order_id", "group_id", "devguard_decision", "score", "your_decision",
                    "decided_at", "reasons"])
        saved, mine = self.reviews.all(), self.labels()
        for i, (g, _) in self.orders.items():
            if i in mine:
                # Reason text can quote customer input (an email domain), and it is never
                # first in the cell, so a spreadsheet can't run it as a formula.
                why = "; ".join(f"{r['points']} pts {r['text']}" for r in g["reasons"])
                w.writerow([i, g["id"], g["decision"], g["score"], mine[i], saved[i][2], why])
        return out.getvalue()


class Handler(BaseHTTPRequestHandler):
    server_version = "devguard"

    def _send(self, code: int, body: bytes, ctype: str, extra=()) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data) -> None:
        self._send(code, json.dumps(data).encode(), "application/json")

    def _local(self) -> bool:
        """The page shows customer data. Another website open in the same browser must not
        reach it, including by pointing its own domain at 127.0.0.1 (DNS rebinding)."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return (self.headers.get("Host") in hosts
                and (origin is None or origin in {f"http://{h}" for h in hosts}))

    def do_GET(self):
        app = self.server.app
        if not self._local():
            return self._json(403, {"error": "forbidden"})
        if self.path == "/":
            nonce = secrets.token_urlsafe(16)
            with open(PAGE, encoding="utf-8") as f:
                html = f.read().replace("__NONCE__", nonce)
            csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                   "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; "
                   "frame-ancestors 'none'")
            return self._send(200, html.encode(), "text/html; charset=utf-8",
                              [("Content-Security-Policy", csp)])
        if self.path == "/api/report":
            return self._json(200, {**app.report, "labels": app.labels()})
        if self.path == "/decisions.csv":
            return self._send(200, app.labels_csv().encode(), "text/csv; charset=utf-8",
                              [("Content-Disposition", 'attachment; filename="decisions.csv"')])
        self._json(404, {"error": "not found"})

    def do_POST(self):
        app = self.server.app
        # A JSON content type forces cross-site pages through a CORS preflight, which fails.
        if not self._local() or self.headers.get_content_type() != "application/json":
            return self._json(403, {"error": "forbidden"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= MAX_BODY:
                raise ValueError("request too large")
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            if self.path == "/api/decide":
                app.decide(body.get("order_ids"), body.get("label"))
                return self._json(200, {"labels": app.labels()})
            if self.path == "/api/reload":
                app.reload()
                return self._json(200, {**app.report, "labels": app.labels()})
        except (ValueError, OSError, sqlite3.Error) as e:
            return self._json(400, {"error": str(e)})
        self._json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devguard.review", description=__doc__.split("\n")[0])
    ap.add_argument("orders", help="orders .json, Shopify export .csv, or the webhook's .db")
    ap.add_argument("--drop", help="drop config JSON (go_live, limited_variants, ...)")
    ap.add_argument("--go-live", help="drop time with its UTC offset, e.g. 2026-11-28T12:00:00-05:00")
    ap.add_argument("--limit", type=int, help="units allowed per customer (default 2)")
    ap.add_argument("--hours", type=int, default=WINDOW_HOURS,
                    help="hours around the drop to include (default 48)")
    ap.add_argument("--reviews", help="where to save decisions (default: next to the orders)")
    ap.add_argument("--port", type=int, default=8090)
    a = ap.parse_args(argv)
    try:
        cfg = DropConfig.load(a.drop)
        if a.go_live:
            cfg.go_live = datetime.fromisoformat(a.go_live.replace("Z", "+00:00"))
            if cfg.go_live.tzinfo is None:
                ap.error("--go-live needs a UTC offset, such as -05:00 or Z")
        if a.limit is not None:
            cfg.per_customer_limit = a.limit
        orders = load_orders(a.orders)  # fail before creating a reviews file for a wrong path
        if any((o.get("client_details") or {}).get("browser_ip") for o in orders):
            if note := netlists.attach(cfg):
                print(note)
        app = App(a.orders, cfg, a.reviews or os.path.splitext(a.orders)[0] + ".reviews.db", a.hours)
    except (OSError, ValueError, sqlite3.Error) as e:
        print(f"could not load the drop: {e}", file=sys.stderr)
        return 2
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    except OSError as e:
        print(f"port {a.port}: {e.strerror}. Try --port {a.port + 1}", file=sys.stderr)
        return 2
    srv.app = app
    r = app.report
    print(f"{r['orders']:,} orders: {r['hold']['groups']} groups to hold, "
          f"{r['review']['groups']} to review")
    print(f"open http://127.0.0.1:{a.port}   (Ctrl+C to stop; nothing is sent to Shopify)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
