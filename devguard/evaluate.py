"""Measure the engine against `_truth` labels, next to a naive exact-match baseline."""
from __future__ import annotations

from collections import Counter, defaultdict

from .cluster import cluster_orders
from .score import score_cluster
from .signals import DropConfig


def run(orders: list[dict], cfg: DropConfig | None = None):
    clusters = cluster_orders(orders, cfg)
    verdicts = [score_cluster(c, cfg) for c in clusters]
    decision = {oid: v.decision for v in verdicts for oid in v.order_ids}
    return clusters, verdicts, decision


def naive_flags(orders: list[dict]) -> set[str]:
    """What a store gets from exact duplicate checks: same raw email or same raw address."""
    groups = defaultdict(list)
    for o in orders:
        s = o.get("shipping_address") or {}
        groups[("e", (o.get("email") or "").lower())].append(str(o["id"]))
        groups[("a", (s.get("address1") or "").lower(), s.get("zip"))].append(str(o["id"]))
    return {i for ids in groups.values() if len(ids) > 1 for i in ids}


def prf(pred: set[str], truth: set[str]) -> tuple[float, float, float]:
    tp = len(pred & truth)
    p = tp / len(pred) if pred else 0.0
    r = tp / len(truth) if truth else 0.0
    f = 2 * p * r / (p + r) if p + r else 0.0
    return p, r, f


def pairwise(clusters, actor_of: dict[str, str]) -> tuple[float, float]:
    tp = pred_pairs = 0
    for c in clusters:
        ids = [p.id for p in c.orders]
        n = len(ids)
        pred_pairs += n * (n - 1) // 2
        counts = Counter(actor_of[i] for i in ids)
        tp += sum(k * (k - 1) // 2 for k in counts.values())
    true_pairs = sum(k * (k - 1) // 2 for k in Counter(actor_of.values()).values())
    return (tp / pred_pairs if pred_pairs else 0.0, tp / true_pairs if true_pairs else 0.0)


def report(orders: list[dict], cfg: DropConfig | None = None) -> str:
    bots = {str(o["id"]) for o in orders if o["_truth"]["is_bot"]}
    actor_of = {str(o["id"]): o["_truth"]["actor"] for o in orders}
    clusters, verdicts, decision = run(orders, cfg)
    held = {i for i, d in decision.items() if d == "hold"}
    held_or_review = {i for i, d in decision.items() if d in ("hold", "review")}
    naive = naive_flags(orders)
    pp, pr = pairwise(clusters, actor_of)

    lines = [f"orders: {len(orders)}  bot orders: {len(bots)}  "
             f"clusters: {len(clusters)}  multi-order clusters: {sum(len(c.orders) > 1 for c in clusters)}",
             "",
             f"{'method':<28}{'flagged':>8}{'precision':>11}{'recall':>8}{'F1':>7}"]
    for name, pred in [("naive exact-match dedupe", naive), ("devguard: hold", held),
                       ("devguard: hold + review", held_or_review)]:
        p, r, f = prf(pred, bots)
        lines.append(f"{name:<28}{len(pred):>8}{p:>11.3f}{r:>8.3f}{f:>7.3f}")
    lines += ["", f"pairwise linking: precision {pp:.3f}  recall {pr:.3f}"]

    fp = sorted(held - bots)
    fn = sorted(bots - held)
    lines.append(f"legit orders held (false positives): {len(fp)}   bot orders missed: {len(fn)}")
    review_legit = len((held_or_review - held) - bots)
    lines.append(f"legit orders sent to manual review: {review_legit}")

    # breakdown by actor type: "reseller" = identity jiggers, "ring" = fresh identities
    lines += ["", f"{'actor type':<12}{'orders':>8}{'held':>7}{'review':>8}{'allowed':>9}"]
    kinds = defaultdict(list)
    for o in orders:
        kinds[o["_truth"]["actor"].split("-")[0]].append(str(o["id"]))
    for kind, ids in sorted(kinds.items()):
        d = Counter(decision[i] for i in ids)
        lines.append(f"{kind:<12}{len(ids):>8}{d['hold']:>7}{d['review']:>8}{d['allow']:>9}")
    return "\n".join(lines)
