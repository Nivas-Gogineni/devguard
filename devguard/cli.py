"""python -m devguard.cli {synth,scan,eval} ..."""
from __future__ import annotations

import argparse
import json
import sys

from . import evaluate, synth
from .cluster import cluster_orders
from .score import score_cluster
from .signals import DropConfig


def main(argv=None):
    ap = argparse.ArgumentParser(prog="devguard")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("synth", help="write a labeled synthetic drop")
    s.add_argument("--out", default="data/orders.json")
    s.add_argument("--seed", type=int, default=7)

    sc = sub.add_parser("scan", help="cluster + score an order dump, print risky clusters")
    sc.add_argument("path")
    sc.add_argument("--drop", help="drop config JSON (go_live, restocks, virtual_card_bins, ...)")
    sc.add_argument("--show", type=int, default=10)

    ev = sub.add_parser("eval", help="score against _truth labels")
    ev.add_argument("path")
    ev.add_argument("--drop")
    ev.add_argument("--no-asn", action="store_true", help="ignore asn_db (compare with/without)")

    a = ap.parse_args(argv)
    if a.cmd == "synth":
        import os
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        orders, drop, asn_lines = synth.generate(seed=a.seed)
        with open(os.path.join(os.path.dirname(a.out) or ".", drop["asn_db"]), "w") as f:
            f.write("\n".join(asn_lines) + "\n")
        with open(a.out, "w") as f:
            json.dump(orders, f, indent=1)
        drop_path = os.path.join(os.path.dirname(a.out) or ".", "drop.json")
        with open(drop_path, "w") as f:
            json.dump(drop, f, indent=1)
        print(f"wrote {len(orders)} orders to {a.out}, drop config to {drop_path}, "
              f"{len(asn_lines)} ASN ranges to {drop['asn_db']}")
    elif a.cmd == "scan":
        orders, cfg = json.load(open(a.path)), DropConfig.load(a.drop)
        verdicts = sorted((score_cluster(c, cfg) for c in cluster_orders(orders, cfg)),
                          key=lambda v: -v.score)
        counts = {d: sum(v.decision == d for v in verdicts) for d in ("hold", "review", "allow")}
        print(f"clusters: {counts}")
        for v in verdicts[: a.show]:
            if v.decision == "allow":
                break
            print(f"\n[{v.decision.upper()} {v.score}] {len(v.order_ids)} orders: "
                  f"{', '.join(v.order_ids[:8])}{' …' if len(v.order_ids) > 8 else ''}")
            for r in v.reasons:
                print(f"   {r}")
    elif a.cmd == "eval":
        cfg = DropConfig.load(a.drop)
        if a.no_asn:
            cfg.asn_db = None
        print(evaluate.report(json.load(open(a.path)), cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
