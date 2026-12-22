"""Compare devguard's hand-set points with weights learned from a public fraud dataset.

    python -m devguard.learn [data/external/Fraud_Data.csv]

Dataset: https://www.kaggle.com/datasets/vbinh002/fraud-ecommerce (not redistributed here).

This checks a *mapping* of some signals, not devguard itself. The data has signup and
purchase times, a device id and an IP. It has no release time, address, email, card,
user agent or network owner, so most of devguard (jigging, release bursts, VPNs) can't be
tested on it. Its label is payment fraud, not "bot at a drop".

Features only look at purchases that had already happened, within devguard's 48h window.
Pure stdlib: rows collapse into a few feature patterns, so Newton's method is instant.
"""
from __future__ import annotations

import csv
import math
import random
import sys
from collections import Counter, defaultdict, deque
from datetime import datetime

from .cluster import UnionFind
from .score import HOLD_AT, REVIEW_AT
from .signals import FRESH_ACCOUNT_HOURS, HOT_SUBNET_MIN, INSTANT_SECONDS

WINDOW = 48 * 3600
# (name, devguard points per unit). Zero = devguard gives it nothing by itself.
FEATURES = [
    ("bought within 10s of signup", 25),       # instant (+15) and no history (+10)
    ("account under 72h old, not instant", 0),
    ("device on 4+ buyers in 48h", 20),        # device-burst
    ("/24 on 4+ buyers in 48h", 20),           # crowded subnet
    ("each extra linked order (max 4)", 15),   # min(15 * (n - 1), 60)
    ("3+ linked orders within 10 min", 15),
    ("device on 2-3 buyers in 48h", 0),        # below devguard's minimum of 4
    ("device seen before, over 48h ago", 0),   # outside devguard's window
]
HAND = [p for _, p in FEATURES]


def load(path: str) -> list[dict]:
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            rows.append({"user": r["user_id"], "device": r["device_id"],
                         "net": int(float(r["ip_address"])) >> 8,
                         "signup": datetime.fromisoformat(r["signup_time"]).timestamp(),
                         "t": datetime.fromisoformat(r["purchase_time"]).timestamp(),
                         "month": r["purchase_time"][:7], "y": int(r["class"])})
    rows.sort(key=lambda r: r["t"])
    return rows


def add_features(rows: list[dict]) -> None:
    """Rows must be in purchase order. Each row sees itself and earlier rows only."""
    recent = {"device": defaultdict(deque), "net": defaultdict(deque)}
    seen: set[str] = set()
    for r in rows:
        for k, q_of in recent.items():
            q = q_of[r[k]]
            while q and r["t"] - q[0] > WINDOW:
                q.popleft()
            q.append(r["t"])
        dev, net = recent["device"][r["device"]], recent["net"][r["net"]]
        age = r["t"] - r["signup"]
        linked = len(dev) if len(dev) >= HOT_SUBNET_MIN else 1
        r["x"] = (int(age <= INSTANT_SECONDS),
                  int(INSTANT_SECONDS < age < FRESH_ACCOUNT_HOURS * 3600),
                  int(len(dev) >= HOT_SUBNET_MIN), int(len(net) >= HOT_SUBNET_MIN),
                  min(linked - 1, 4),
                  int(linked >= 3 and r["t"] - dev[-3] <= 600),
                  int(2 <= len(dev) < HOT_SUBNET_MIN),
                  int(r["device"] in seen and len(dev) == 1))
        seen.add(r["device"])


def groups(rows: list[dict]) -> list[str]:
    """Rows sharing a device or /24 must land on the same side of a split."""
    uf = UnionFind({k for r in rows for k in (("d", r["device"]), ("n", r["net"]))})
    for r in rows:
        uf.union(("d", r["device"]), ("n", r["net"]))
    return [uf.find(("d", r["device"])) for r in rows]


def solve(a: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    m = [row[:] + [v] for row, v in zip(a, b)]
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(m[k][i]))
        m[i], m[p] = m[p], m[i]
        for k in range(i + 1, n):
            f = m[k][i] / m[i][i]
            for j in range(i, n + 1):
                m[k][j] -= f * m[i][j]
    x = [0.0] * n
    for i in reversed(range(n)):
        x[i] = (m[i][n] - sum(m[i][j] * x[j] for j in range(i + 1, n))) / m[i][i]
    return x


def sigmoid(z: float) -> float:
    return 1 / (1 + math.exp(-max(-35.0, min(35.0, z))))


def fit(xs, ys, l2: float = 1.0) -> list[float]:
    """L2-regularized logistic regression by Newton's method; [intercept, w1, ...]."""
    cells: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for x, y in zip(xs, ys):
        cells[x][0] += 1
        cells[x][1] += y
    d = len(next(iter(cells))) + 1
    rate = sum(c[1] for c in cells.values()) / sum(c[0] for c in cells.values())
    w = [math.log(rate / (1 - rate))] + [0.0] * (d - 1)

    def loss(v):
        s = l2 / 2 * sum(a * a for a in v[1:])
        for x, (n, pos) in cells.items():
            z = v[0] + sum(a * b for a, b in zip(v[1:], x))
            s += n * (max(z, 0) + math.log1p(math.exp(-abs(z)))) - pos * z
        return s

    cur = loss(w)
    for _ in range(100):
        g = [0.0] + [l2 * v for v in w[1:]]
        h = [[l2 if i == j and i else 0.0 for j in range(d)] for i in range(d)]
        for x, (n, pos) in cells.items():
            v = (1, *x)
            p = sigmoid(sum(a * b for a, b in zip(w, v)))
            for i in range(d):
                if v[i]:
                    g[i] += (n * p - pos) * v[i]
                    for j in range(d):
                        h[i][j] += n * p * (1 - p) * v[i] * v[j]
        h[0][0] += 1e-9
        step, size = solve(h, g), 1.0
        while size > 1e-6:  # backtrack: a full Newton step can overshoot
            new = [a - size * s for a, s in zip(w, step)]
            if (val := loss(new)) <= cur:
                break
            size /= 2
        else:
            break
        done = cur - val < 1e-9
        w, cur = new, val
        if done:
            break
    return w


def hand_score(x) -> int:
    return min(sum(a * p for a, p in zip(x, HAND)), 100)


def ranking(scores, ys) -> tuple[float, float]:
    """(ROC AUC, average precision). Tied scores count as one step, not in row order."""
    by: dict[float, list[int]] = defaultdict(lambda: [0, 0])
    for s, y in zip(scores, ys):
        by[s][y] += 1
    P, N = sum(c[1] for c in by.values()), sum(c[0] for c in by.values())
    tp = fp = 0
    auc = ap = 0.0
    for s in sorted(by, reverse=True):
        neg, pos = by[s]
        auc += neg * (tp + pos / 2)
        tp, fp = tp + pos, fp + neg
        ap += pos / P * tp / (tp + fp)
    return auc / (P * N), ap


def at(scores, ys, cut) -> tuple[int, float, float]:
    hit = [y for s, y in zip(scores, ys) if s >= cut]
    return len(hit), sum(hit) / len(hit) if hit else 0.0, sum(hit) / sum(ys)


def compare(train: list[dict], test: list[dict]) -> dict:
    w = fit([r["x"] for r in train], [r["y"] for r in train])
    ys = [r["y"] for r in test]
    learned = [round(w[0] + sum(a * b for a, b in zip(w[1:], r["x"])), 9) for r in test]
    hand = [hand_score(r["x"]) for r in test]
    # Learned cut-off = highest F1 on the training rows, never on the test rows.
    tr = [round(w[0] + sum(a * b for a, b in zip(w[1:], r["x"])), 9) for r in train]
    ty = [r["y"] for r in train]

    def f1(cut):
        _, p, r = at(tr, ty, cut)
        return 2 * p * r / (p + r) if p + r else 0.0
    cut = max(sorted(set(tr)), key=f1)
    return {"w": w, "n": len(test), "fraud": sum(ys),
            "hand": ranking(hand, ys), "learned": ranking(learned, ys),
            "hold": at(hand, ys, HOLD_AT), "review": at(hand, ys, REVIEW_AT),
            "learned_cut": at(learned, ys, cut)}


def after_sweep(rows: list[dict]) -> list[dict]:
    """Rows held once the sweep has run: any row on a device that reached a hold within
    the following 48h, not just the rows that scored a hold on arrival."""
    holds = defaultdict(list)
    for r in rows:
        if hand_score(r["x"]) >= HOLD_AT:
            holds[r["device"]].append(r["t"])
    return [r for r in rows if any(0 <= t - r["t"] <= WINDOW for t in holds[r["device"]])]


def show(title: str, r: dict) -> None:
    base = r["fraud"] / r["n"]
    print(f"\n{title}\n  test rows {r['n']:,}, fraud {r['fraud']:,} ({base:.1%})")
    print(f"  {'':<28}{'ROC AUC':>9}{'avg prec':>10}")
    for k, name in (("hand", "devguard points"), ("learned", "learned weights")):
        print(f"  {name:<28}{r[k][0]:>9.3f}{r[k][1]:>10.3f}")
    print(f"  {'random guessing':<28}{0.5:>9.3f}{base:>10.3f}")
    print(f"  {'':<28}{'flagged':>9}{'precision':>10}{'recall':>8}")
    for k, name in (("hold", f"devguard hold (>= {HOLD_AT})"),
                    ("review", f"devguard review (>= {REVIEW_AT})"),
                    ("learned_cut", "learned, best F1 on train")):
        n, p, rec = r[k]
        print(f"  {name:<28}{n:>9,}{p:>10.3f}{rec:>8.3f}")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    path = argv[0] if argv else "data/external/Fraud_Data.csv"
    try:
        rows = load(path)
    except FileNotFoundError:
        print(f"{path} not found; download it from "
              "https://www.kaggle.com/datasets/vbinh002/fraud-ecommerce")
        return 2
    add_features(rows)
    gs = groups(rows)

    print(f"{len(rows):,} purchases, {sum(r['y'] for r in rows):,} fraud")
    print(f"\n{'signal':<38}{'rows':>8}{'fraud rate':>12}{'without it':>12}")
    for i, (name, _) in enumerate(FEATURES):
        on = [r["y"] for r in rows if r["x"][i]]
        off = [r["y"] for r in rows if not r["x"][i]]
        rate = f"{sum(on) / len(on):.1%}" if on else "-"
        print(f"{name:<38}{len(on):>8,}{rate:>12}{sum(off) / len(off):>12.1%}")

    def split(seed, keep=lambda r: True):
        rng = random.Random(seed)
        side = {g: rng.random() < 0.7 for g in sorted(set(gs))}
        tr = [r for r, g in zip(rows, gs) if side[g] and keep(r)]
        return tr, [r for r, g in zip(rows, gs) if not side[g] and keep(r)]

    runs = [compare(*split(s)) for s in range(5)]
    later = compare([r for r in rows if r["month"] <= "2015-05"],
                    [r for r in rows if r["month"] > "2015-05"])
    slow = compare(*split(0, lambda r: not r["x"][0]))
    show("A. Unseen device/IP groups (70/30 split, seed 0)", runs[0])
    show("B. Later months (train Jan-May, test Jun-Dec)", later)
    show("C. As A, without the bought-within-10s rows", slow)

    # One scale for all: learned weights stretched so their positive part totals the same
    # number of points as devguard's.
    def points(w):
        k = sum(HAND) / sum(v for v in w[1:] if v > 0)
        return [v * k for v in w[1:]]
    pts = [points(r["w"]) for r in runs]
    print("\nWeights (A, range over 5 splits; learned rescaled to the same total points)")
    print(f"{'signal':<38}{'devguard':>9}{'learned':>9}{'range':>14}{'log-odds':>10}")
    for i, (name, p) in enumerate(FEATURES):
        v = [q[i] for q in pts]
        print(f"{name:<38}{p:>9}{sum(v) / 5:>9.0f}{f'{min(v):.0f}..{max(v):.0f}':>14}"
              f"{runs[0]['w'][i + 1]:>10.2f}")
    held, fast = after_sweep(rows), sum(r["x"][0] for r in rows)
    print(f"\nAll rows, after the sweep: {len(held):,} held, "
          f"{sum(r['y'] for r in held) / max(1, len(held)):.1%} fraud, catching "
          f"{sum(r['y'] for r in held) / sum(r['y'] for r in rows):.1%} of all fraud and "
          f"{sum(r['x'][0] for r in held) / max(1, fast):.1%} of the bought-within-10s rows")
    pat = Counter(r["x"][2:6] for r in rows if any(r["x"][2:6]))
    print(f"\nThe four ring signals fire in {len(pat)} combinations: "
          + ", ".join(f"{k}: {n:,}" for k, n in pat.most_common(6)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
