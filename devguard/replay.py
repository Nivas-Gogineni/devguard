"""Benchmark devguard with labeled synthetic orders, from a few hundred to ~100k.

    python -m devguard.replay prepare [--size small|full|large|xl] [--seed 7]
    python -m devguard.replay run                      # in-process: fastest, any size
    DEVGUARD_DROP=data/replay/drop.json DEVGUARD_DB=data/replay/orders.db \\
        SHOPIFY_WEBHOOK_SECRET=... python -m devguard.webhook --port 8080 --quiet
    python -m devguard.replay send [--workers 8]       # through the real webhook over HTTP

Every size includes the bot-tactic profiles from synth.TACTICS (naive, ispproxy, farm,
resi, stagger, clean, stealth, stealthjig), so the per-actor table shows which tactic
gets past which check.

`prepare` generates honest shoppers, households, campuses, resellers and bot rings
(see synth.py), moves the whole drop so it ends a minute ago, and writes the orders and
a matching drop config. `send` posts them in time order, signed like Shopify would, and
scores the verdicts the server returns against the hidden `_truth` labels (which are
stripped before sending).

Two numbers per method:
  at arrival -- the verdict the order got when it came in (what a real-time hold sees)
  eventually -- the order's tag once the drop is over. The server re-scores every open
                 order on each arrival and reports what it re-tagged, so a reseller's
                 first order gets its hold when the second one links to it, and a hold
                 that stops holding up is cleared.

Point it at your own local server only. Run the server in dry-run mode (no
SHOPIFY_ADMIN_TOKEN): these orders don't exist in Shopify, so tagging them would fail.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import synth

OUT_DIR = "data/replay"
BASE = dict(legit=3000, households=150, buildings=60, resellers=15, rings=5, campuses=3)
SCALE = {"small": 0.2, "full": 1, "large": 5, "xl": 25}  # ~1.4k, ~5.8k, ~29k, ~146k orders


def size_args(size: str, scale: float | None = None) -> dict:
    k = scale if scale is not None else SCALE[size]
    args = {name: max(1, round(n * k)) for name, n in BASE.items()}
    args["tactics"] = {t: max(1, round(2 * k)) for t in synth.TACTICS}
    # More shoppers need more distinct fake inboxes, or unrelated fake people start
    # sharing one (a generator artifact, not something real stores see at this rate).
    args["email_space"] = 999 * max(1, round(k))
    # A day of ordinary orders before the drop, as a live store's 48h window would hold.
    args["background"] = round(1500 * k)
    return args


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def shift_drop(orders: list[dict], drop: dict, end: datetime) -> tuple[list[dict], dict]:
    """Move every timestamp by the same amount so the last order lands at `end`.
    Gaps (seconds after release, account age) are unchanged, so every signal still fires."""
    delta = end - max(_dt(o["created_at"]) for o in orders)

    def mv(s):
        return (_dt(s) + delta).isoformat() if s else s

    for o in orders:
        o["created_at"] = mv(o["created_at"])
        if o.get("customer"):
            o["customer"]["created_at"] = mv(o["customer"].get("created_at"))
    drop = dict(drop, go_live=mv(drop["go_live"]), restocks=[mv(r) for r in drop["restocks"]])
    return orders, drop


def prepare(size: str, seed: int, out_dir: str = OUT_DIR, scale: float | None = None) -> str:
    orders, drop, asn_lines = synth.generate(seed=seed, **size_args(size, scale))
    orders, drop = shift_drop(orders, drop, datetime.now(timezone.utc) - timedelta(minutes=1))
    orders.sort(key=lambda o: o["created_at"])
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, drop["asn_db"]), "w") as f:
        f.write("\n".join(asn_lines) + "\n")
    with open(os.path.join(out_dir, "drop.json"), "w") as f:
        json.dump(drop, f, indent=1)
    with open(os.path.join(out_dir, "orders.json"), "w") as f:
        json.dump(orders, f)
    db = os.path.join(out_dir, "orders.db")
    if os.path.exists(db):
        os.remove(db)
    bots = sum(o["_truth"]["is_bot"] for o in orders)
    print(f"wrote {len(orders)} orders ({bots} bot, {len(orders) - bots} honest) to {out_dir}/")
    print(f"drop went live {drop['go_live']}; replay must start within 48h.\n")
    print("Start the webhook with the replay drop and its own database (no admin token):")
    print(f"  DEVGUARD_DROP={out_dir}/drop.json DEVGUARD_DB={db} "
          f"SHOPIFY_WEBHOOK_SECRET=$SHOPIFY_WEBHOOK_SECRET python3 -m devguard.webhook --port 8080 --quiet")
    print("then, in another terminal:\n  python3 -m devguard.replay send --workers 8")
    print("or skip the server and score in-process:\n  python3 -m devguard.replay run")
    return out_dir


def sign(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def post(url: str, body: bytes, sig: str | None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json", "X-Shopify-Topic": "orders/create"}
    if sig:
        headers["X-Shopify-Hmac-Sha256"] = sig
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}


def prf(pred: set, truth: set) -> tuple[float, float]:
    tp = len(pred & truth)
    return (tp / len(pred) if pred else 0.0), (tp / len(truth) if truth else 0.0)


def summarize(orders: list[dict], arrival: dict, eventual: dict, latencies: list[float],
              label: str = "server time per order") -> str:
    bots = {str(o["id"]) for o in orders if o["_truth"]["is_bot"]}
    kind = {str(o["id"]): o["_truth"]["actor"].split("-", 1)[0] for o in orders}
    lines = [f"orders sent: {len(orders)}  bot orders: {len(bots)}", "",
             f"{'method':<28}{'flagged':>8}{'precision':>11}{'recall':>8}"]
    for when, verdicts in (("at arrival", arrival), ("eventually", eventual)):
        for name, levels in (("hold", {"hold"}), ("hold + review", {"hold", "review"})):
            pred = {i for i, d in verdicts.items() if d in levels}
            p, r = prf(pred, bots)
            lines.append(f"{when + ': ' + name:<28}{len(pred):>8}{p:>11.3f}{r:>8.3f}")
    fp = [i for i, d in eventual.items() if d == "hold" and i not in bots]
    lines += ["", f"honest orders eventually held (false positives): {len(fp)}", "",
              f"{'actor type':<12}{'orders':>7}{'held':>6}{'review':>8}{'allowed':>9}"
              f"{'held at arrival':>17}"]
    by = defaultdict(Counter)
    for i, k in kind.items():
        by[k][eventual.get(i, "allow")] += 1
        by[k]["n"] += 1
        by[k]["arr"] += arrival.get(i) == "hold"
    for k in sorted(by):
        c = by[k]
        lines.append(f"{k:<12}{c['n']:>7}{c['hold']:>6}{c['review']:>8}{c['allow']:>9}{c['arr']:>17}")
    if latencies:
        s = sorted(latencies)
        lines += ["", f"{label}: median {s[len(s) // 2]:.2f} ms, "
                      f"p95 {s[int(len(s) * 0.95) - 1]:.2f} ms, max {s[-1]:.1f} ms "
                      f"(Shopify gives up after 5,000 ms)"]
    return "\n".join(lines)


def run(src: str, drop_path: str) -> int:
    """Score the prepared drop in-process with the same incremental engine the webhook
    uses, minus HTTP and SQLite. Handles ~100k orders in well under a minute."""
    from .engine import Engine
    from .score import score_cluster
    from .signals import DropConfig
    orders = json.load(open(src))
    cfg = DropConfig.load(drop_path)
    eng, arrival, eventual, lat = Engine(cfg), {}, {}, []
    t0 = time.perf_counter()
    for n, o in enumerate(orders, 1):
        t = time.perf_counter()
        body = {k: v for k, v in o.items() if k != "_truth"}
        for c in eng.clusters_of(eng.add(body)):
            v = score_cluster(c, cfg)
            for i in v.order_ids:
                eventual[i] = v.decision
        arrival[str(o["id"])] = eventual[str(o["id"])]
        lat.append((time.perf_counter() - t) * 1000)
        if n % 10000 == 0:
            print(f"  scored {n}/{len(orders)}", file=sys.stderr)
    took = time.perf_counter() - t0
    print(summarize(orders, arrival, eventual, lat, label="engine time per order"))
    print(f"throughput: {len(orders) / took:,.0f} orders/s in-process")
    return 0


def send(url: str, secret: str, src: str, workers: int = 1) -> int:
    if not secret:
        print("set SHOPIFY_WEBHOOK_SECRET (the same one the server uses)")
        return 2
    if not url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]")):
        print(f"refusing to send to {url}: replay only targets your local devguard server")
        return 2
    orders = json.load(open(src))
    status, _ = post(url, b"{}", None)  # unsigned probe: a devguard server answers 401
    if status != 401:
        print(f"no devguard server at {url} (probe got {status}); start it first")
        return 2
    from concurrent.futures import ThreadPoolExecutor

    def one(o):
        body = json.dumps({k: v for k, v in o.items() if k != "_truth"}).encode()
        t = time.perf_counter()
        st, res = post(url, body, sign(body, secret))
        return o, st, res, (time.perf_counter() - t) * 1000

    arrival, latencies, results, retags = {}, [], [], 0
    t0 = time.perf_counter()
    # Orders go out in time order; with workers > 1 several are in flight at once, like the
    # webhook burst right after a release.
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for n, (o, st, res, ms) in enumerate(pool.map(one, orders), 1):
            if st == 401:
                print("server rejected the signature: secret differs from the server's")
                return 2
            if st != 200:
                print(f"order {o['id']}: HTTP {st}")
                continue
            latencies.append(ms)
            arrival[str(o["id"])] = res.get("decision", "allow")
            results.append(res)
            if n % 1000 == 0 or n == len(orders):
                print(f"  sent {n}/{len(orders)}", file=sys.stderr)
    took = time.perf_counter() - t0
    eventual = {}
    for res in sorted(results, key=lambda r: r.get("seq", 0)):  # server's processing order
        eventual[res["id"]] = res.get("decision", "allow")
        for ch in res.get("changed") or []:  # the server's sweep re-tagged older orders
            eventual[ch["id"]] = ch["to"]
            retags += 1
    print(summarize(orders, arrival, eventual, latencies, label="round trip per order"))
    print(f"older orders re-tagged by the sweep: {retags}")
    print(f"throughput: {len(latencies) / took:,.0f} orders/s with {workers} worker(s)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="devguard.replay")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare", help="write a time-shifted labeled drop for replay")
    p.add_argument("--size", choices=SCALE, default="small")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--scale", type=float, help="custom size: 1 = full (~4.5k orders)")
    s = sub.add_parser("send", help="post the prepared orders to the local webhook and score")
    s.add_argument("--url", default="http://127.0.0.1:8080/")
    s.add_argument("--src", default=os.path.join(OUT_DIR, "orders.json"))
    s.add_argument("--workers", type=int, default=1, help="requests in flight at once")
    r = sub.add_parser("run", help="score the prepared orders in-process (no server)")
    r.add_argument("--src", default=os.path.join(OUT_DIR, "orders.json"))
    r.add_argument("--drop", default=os.path.join(OUT_DIR, "drop.json"))
    a = ap.parse_args(argv)
    if a.cmd == "prepare":
        prepare(a.size, a.seed, scale=a.scale)
        return 0
    if a.cmd == "run":
        return run(a.src, a.drop)
    return send(a.url, os.environ.get("SHOPIFY_WEBHOOK_SECRET", ""), a.src, a.workers)


if __name__ == "__main__":
    sys.exit(main())
