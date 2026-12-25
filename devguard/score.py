"""Turn a cluster of linked orders into an explainable risk score and a decision.

Rules, not ML, on purpose: every point comes with a human-readable reason a support
agent can check. Once you have labeled outcomes, these features feed a model directly.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .cluster import Cluster
from .signals import FRESH_ACCOUNT_HOURS, INSTANT_SECONDS, DropConfig

HOLD_AT = 60
REVIEW_AT = 35


@dataclass
class Verdict:
    decision: str            # "allow" | "review" | "hold"
    score: int
    reasons: list[str] = field(default_factory=list)
    order_ids: list[str] = field(default_factory=list)


def limited_units(p, cfg: DropConfig) -> int:
    """Units of drop items in an order (every item if no limited variants are configured)."""
    total = 0
    for li in p.order.get("line_items", []):
        key = str(li.get("variant_id") or li.get("sku") or "")
        if not cfg.limited_variants or key in cfg.limited_variants:
            total += int(li.get("quantity", 1))
    return total


def is_undisguised_repeat(c: Cluster) -> bool:
    """Same person, same details, several orders: nothing was changed to hide the link.

    Someone checking out twice because they forgot a size, or a double-tap on Pay, looks
    like this. A reseller rotating identities never does, since the whole point of their
    tooling is to make each order look like a different customer.
    """
    if len(c.orders) < 2 or c.catchall_domains:
        return False
    emails = {p.email.raw for p in c.orders if p.email}
    names = {p.name for p in c.orders if p.name}
    addrs = {p.addr.raw.lower() for p in c.orders if p.addr}
    junk = any(p.addr and p.addr.has_junk for p in c.orders)
    return len(emails) == 1 and len(names) <= 1 and len(addrs) <= 1 and not junk


def duplicate_carts(c: Cluster, within_seconds: int = 120) -> int:
    """Pairs of orders with the identical cart placed within `within_seconds`."""
    carts = sorted(
        (p.created_at, tuple(sorted((str(li.get("variant_id") or li.get("sku")),
                                     int(li.get("quantity", 1)))
                                    for li in p.order.get("line_items", []))))
        for p in c.orders if p.created_at)
    dupes = 0
    for i in range(len(carts)):
        for j in range(i + 1, len(carts)):
            if (carts[j][0] - carts[i][0]).total_seconds() > within_seconds:
                break
            if carts[i][1] == carts[j][1]:
                dupes += 1
    return dupes


def score_cluster(c: Cluster, cfg: DropConfig | None = None) -> Verdict:
    cfg = cfg or DropConfig()
    limit = cfg.per_customer_limit
    n = len(c.orders)
    names = {p.name for p in c.orders if p.name}
    raw_addrs = {p.addr.raw.lower() for p in c.orders if p.addr}
    units = sum(limited_units(p, cfg) for p in c.orders)
    pts, why = 0, []

    def add(points: int, reason: str):
        nonlocal pts
        pts += points
        why.append(f"+{points} {reason}")

    if is_undisguised_repeat(c):
        # One customer, nothing hidden. Not a bot signal by itself: the only questions are
        # whether they went over the limit and whether an order is an accidental duplicate.
        # Bot-like *behavior* (proxies, instant checkout, headless browser) still counts below.
        why.append(f"+0 same customer placed {n} orders with identical details")
        dupes = duplicate_carts(c)
        if dupes:
            add(REVIEW_AT, f"{dupes} identical cart(s) within 2 min: likely double checkout, "
                           "refund the duplicate")
        elif units >= 3 * limit:
            add(HOLD_AT, f"{units} limited units across {n} orders vs limit {limit}: "
                         "far past the limit, hold all")
        elif units > limit:
            add(REVIEW_AT, f"{units} limited units across {n} orders vs limit {limit}: "
                           f"cancel {units - limit} extra")
        _behavior(c, cfg, n, add, repeat_customer=True)
    else:
        _identity(c, cfg, n, names, raw_addrs, units, add)
        _behavior(c, cfg, n, add)

    pts = min(pts, 100)
    decision = "hold" if pts >= HOLD_AT else "review" if pts >= REVIEW_AT else "allow"
    return Verdict(decision, pts, why, [p.id for p in c.orders])


def _identity(c: Cluster, cfg: DropConfig, n: int, names, raw_addrs, units, add) -> None:
    """Signals that several 'customers' are one buyer in disguise."""
    if n >= 2:
        add(min(15 * (n - 1), 60), f"{n} orders linked ({_fmt(c.reasons)})")
    if len(names) >= 3:
        add(20, f"{len(names)} different names on one identity")
    if any(p.addr and p.addr.has_junk for p in c.orders):
        add(25, "junk tokens before house number (address jig)")
    if n >= 2 and len(raw_addrs) >= 2 and c.reasons.get("address"):
        add(10, f"{len(raw_addrs)} spellings of the same address")
    if c.catchall_domains:
        add(30, f"catch-all email domain(s): {', '.join(sorted(c.catchall_domains))}")
    spellings: dict[str, set[str]] = {}
    for p in c.orders:
        if p.email:
            spellings.setdefault(p.email.canonical, set()).add(p.email.raw)
    if any(len(v) >= 2 for v in spellings.values()):
        add(20, "email dot/plus variants of one inbox")
    if units > cfg.per_customer_limit and n >= 2:
        add(20, f"{units} limited units vs per-customer limit {cfg.per_customer_limit}")
    times = sorted(p.created_at for p in c.orders if p.created_at)
    if n >= 3 and len(times) >= 3 and (times[-1] - times[0]).total_seconds() <= 600:
        add(15, "3+ checkouts within 10 minutes")


def _fmt(reasons: dict[str, int]) -> str:
    return ", ".join(f"{k}×{v}" for k, v in sorted(reasons.items())) or "-"


def _behavior(c: Cluster, cfg: DropConfig, n: int, add, repeat_customer: bool = False) -> None:
    """Signals from how the checkout happened rather than who it claims to be.

    For an undisguised repeat customer, the signals that only mean "these orders are
    linked" (shared code, one variant) are skipped: one person reusing their own code
    or buying the same item twice is normal."""
    bs = [p.behavior for p in c.orders]
    instant = [p for p in c.orders
               if p.secs_after_release is not None and p.secs_after_release <= INSTANT_SECONDS]
    if instant and len(instant) * 2 >= n:
        add(15, f"{len(instant)}/{n} checkouts within {INSTANT_SECONDS}s of go-live (pre-armed task)")
        no_history = [p for p in instant if p.behavior.history_known and (
                      p.behavior.guest or (p.behavior.prior_orders == 0
                      and (p.behavior.account_age_hours or 0) < FRESH_ACCOUNT_HOURS))]
        if len(no_history) == len(instant):
            add(10, "instant checkout with no account history (guest or brand-new account)")
    if any(b.automation_ua for b in bs):
        add(35, "automation user agent (headless browser / HTTP library)")
    if c.hot_subnets:
        add(20, f"IP subnet crowded at release (proxy pool): {', '.join(sorted(c.hot_subnets))}")
    kinds = {b.asn.kind: b.asn for b in
             sorted((b for b in bs if b.asn and b.asn.kind), key=lambda b: not b.asn.soft)}
    if "proxy" in kinds:
        a = kinds["proxy"]
        add(30, f"known proxy network AS{a.asn} {a.name}")
    if "hosting" in kinds:
        a = kinds["hosting"]
        if a.soft:
            add(15, f"datacenter network (possibly a VPN) AS{a.asn} {a.name}")
        else:
            add(25, f"datacenter/cloud network AS{a.asn} {a.name}")
    if "vpn" in kinds:
        a = kinds["vpn"]
        add(15, f"consumer VPN {a.label or f'AS{a.asn} {a.name}'}")
    if "tor" in kinds:
        add(20, "Tor network")
    if c.burst_asns:
        add(20, "network seen almost only at release (ISP proxy provider): "
                + ", ".join(f"AS{a}" for a in sorted(c.burst_asns)))
    if c.lifted_asns:
        add(15, "network over-represented at release (VPN/proxy shared with real users): "
                + ", ".join(f"AS{a}" for a in sorted(c.lifted_asns)))
    # Only for home and mobile networks: a VPN or server is often registered abroad whoever
    # uses it, so counting the country too would charge a shopper twice for one VPN.
    abroad = sorted({(b.asn.country, b.ship_country) for b in bs if b.asn and b.ship_country
                     and b.asn.kind in (None, "proxy") and b.asn.country not in ("", "ZZ", b.ship_country)})
    if abroad:
        add(10, "IP registered in " + ", ".join(f"{ip} but ships to {to}" for ip, to in abroad))
    if c.hot_devices:
        add(20, f"same browser fingerprint on {len({p.buyer_key for p in c.orders if p.behavior.device in c.hot_devices})}"
                " buyers at release (one bot profile, rotating IPs)")
    if c.account_batches:
        add(20, "accounts created in one batch: " + ", ".join(sorted(c.account_batches))
                + " (account farm)")
    permalink = [b for b in bs if b.cart_permalink]
    if permalink and len(permalink) * 2 >= n:
        add(10, f"{len(permalink)}/{n} checkouts opened straight from a cart permalink "
                "(skipped the product page)")
    bins = [b.card[0] for b in bs if b.card]
    if any(x in cfg.virtual_card_bins for x in bins):
        add(15, "virtual/prepaid card BIN")
    by_bin = Counter(b.card[0] for b in {b.card: b for b in bs if b.card}.values())
    if by_bin and max(by_bin.values()) >= 3:
        add(15, f"{max(by_bin.values())} different cards from one BIN (card generator)")
    if repeat_customer:
        return
    codes = Counter(code for b in bs for code in set(b.discount_codes))
    if n >= 2 and codes and max(codes.values()) >= 2:
        add(10, f"same discount code on {max(codes.values())} linked orders")
    variants = {v for b in bs for v in b.variants}
    if n >= 3 and len(variants) == 1 and (not cfg.limited_variants or variants <= cfg.limited_variants):
        add(10, f"all {n} orders target one variant (per-size monitor)")
