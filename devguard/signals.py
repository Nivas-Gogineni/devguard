"""Behavioral signals aimed at how commercial drop bots actually operate.

Vendor pages for commercial Shopify drop bots (Dec 2026) describe:
  * monitors + "wait-for-monitor" tasks armed before the drop that fire the instant
    stock goes live, and park on the password page until it lifts   -> go-live timing
  * hundreds of simultaneous tasks, retried through errors           -> bursts per variant
  * ISP proxies (sold in subnets), residential proxies as backup     -> hot IP subnets
  * guest checkout; generated accounts on other sites                -> fresh / no account
  * 3-D Secure auto-approval for virtual cards (e.g. Wise)           -> virtual-card BINs
  * creator/promo "discount groups"                                  -> shared codes
  * per-size monitors with locked size ranges                        -> one-variant targeting
None of these need the identity to repeat, so they catch rings that jigging detection misses.

Every field read here exists in Shopify's order webhook payload: `client_details`
(browser_ip, user_agent), `customer` (created_at, orders_count), `discount_codes`,
`line_items[].variant_id`, and card BIN/last4 from `payment_details` (older API versions)
or the order's transactions (newer versions: copy them into `payment_details` before
calling devguard).
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from . import asn as asnmod
from .asn import AsnDB, AsnInfo

INSTANT_SECONDS = 10      # checkout this soon after go-live is beyond most humans
FRESH_ACCOUNT_HOURS = 72  # account created this close to the drop
HOT_SUBNET_MIN = 4        # distinct buyers from one /24 (IPv4) or /48 (IPv6) in a drop
BURST_ASN_SHARE = 0.8     # an ASN whose buyers show up almost only right at release
RELEASE_LIFT = 4.0        # a network whose release-burst share is this many times normal
CART_PERMALINK = re.compile(r"^(https?://[^/]+)?/cart/\d+:\d+")
AUTOMATION_UA = re.compile(
    r"headless|phantomjs|selenium|puppeteer|playwright|python-requests|httpx|aiohttp|"
    r"go-http-client|okhttp|curl/|wget|node-fetch|axios|^$", re.I)


@dataclass
class DropConfig:
    """What the store knows about the drop. All optional; missing pieces disable a signal."""
    go_live: datetime | None = None                    # when the password page lifted / product published
    restocks: list[datetime] = field(default_factory=list)
    limited_variants: set[str] = field(default_factory=set)
    virtual_card_bins: set[str] = field(default_factory=set)  # BINs your processor reports as virtual/prepaid
    per_customer_limit: int = 2
    asn_db: AsnDB | None = None   # IP -> network owner table; see asn.py
    # Share of a normal network's buyers who check out inside the release burst. A
    # network far above it (RELEASE_LIFT x) is over-represented at release.
    expected_burst_share: float = 0.1

    @classmethod
    def load(cls, path: str | None) -> "DropConfig":
        if not path:
            return cls()
        d = json.load(open(path))
        p = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
        db = None
        if d.get("asn_db"):  # path relative to the drop config file
            db_path = os.path.join(os.path.dirname(os.path.abspath(path)), d["asn_db"])
            db = asnmod.load(db_path, d.get("hosting_asns", ()), d.get("proxy_asns", ()),
                             d.get("vpn_asns", ()))
        return cls(go_live=p(d["go_live"]) if d.get("go_live") else None,
                   restocks=[p(x) for x in d.get("restocks", [])],
                   limited_variants=set(map(str, d.get("limited_variants", []))),
                   virtual_card_bins=set(map(str, d.get("virtual_card_bins", []))),
                   per_customer_limit=int(d.get("per_customer_limit", 2)),
                   asn_db=db,
                   expected_burst_share=float(d.get("expected_burst_share", 0.1)))

    def seconds_after_release(self, t: datetime | None) -> float | None:
        """Seconds since the most recent go-live/restock before `t`."""
        if not t:
            return None
        starts = [s for s in [self.go_live, *self.restocks] if s and s <= t]
        return (t - max(starts)).total_seconds() if starts else None


@dataclass
class Behavior:
    ip: str | None = None
    subnet: str | None = None
    user_agent: str = ""
    automation_ua: bool = False
    guest: bool = True
    account_age_hours: float | None = None
    prior_orders: int = 0
    discount_codes: tuple[str, ...] = ()
    card: tuple[str, str] | None = None   # (bin, last4)
    variants: tuple[str, ...] = ()
    asn: AsnInfo | None = None
    device: str | None = None          # browser fingerprint: UA + window size + language
    account_batch: str | None = None   # 10-minute slot the (not new) account was created in
    cart_permalink: bool = False       # checkout opened straight from /cart/<variant>:<qty>
    ship_country: str | None = None
    history_known: bool = True         # False when the source has no account data (CSV export)


def subnet_of(ip: str | None) -> str | None:
    if not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


def _dt(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


def extract(order: dict, created_at: datetime | None, asn_db: AsnDB | None = None) -> Behavior:
    cd = order.get("client_details") or {}
    cust = order.get("customer") or {}
    pay = order.get("payment_details") or {}
    ua = cd.get("user_agent") or ""
    b = Behavior(ip=cd.get("browser_ip") or order.get("browser_ip"), user_agent=ua,
                 automation_ua=bool(cd) and bool(AUTOMATION_UA.search(ua)))
    b.subnet = subnet_of(b.ip)
    b.history_known = not order.get("_no_history")
    if asn_db:
        b.asn = asn_db.lookup(b.ip)
    if cust.get("id"):
        b.guest = False
        # orders_count left order payloads in 2025-01; shopify.enrich() puts it back.
        # Missing -> 0, so only a fresh account (below) counts as "no history".
        b.prior_orders = int(cust.get("orders_count") or 0)
        acct = _dt(cust.get("created_at"))
        if acct and created_at:
            b.account_age_hours = (created_at - acct).total_seconds() / 3600
    b.discount_codes = tuple(sorted(str(d.get("code", "")).upper()
                                    for d in order.get("discount_codes") or [] if d.get("code")))
    # Old payloads: payment_details.credit_card_bin. Transaction-style: bin / number.
    bin_ = str(pay.get("credit_card_bin") or pay.get("bin") or "")
    last4 = re.sub(r"\D", "", str(pay.get("credit_card_number") or pay.get("number") or ""))[-4:]
    if bin_ and last4:
        b.card = (bin_, last4)
    # Browser fingerprint. Shopify's client_details carries the window size and
    # Accept-Language next to the user agent (when the payload has them). One bot profile
    # reused across tasks repeats all three; antidetect browsers randomize them.
    w, h = cd.get("browser_width"), cd.get("browser_height")
    if ua and w and h:
        b.device = f"{ua}|{w}x{h}|{cd.get('accept_language') or ''}"
    # Account farms create accounts in bulk, then age them. Brand-new accounts are left
    # to the fresh-account check: real fans sign up in the hour before a drop too.
    if acct_dt := (_dt(cust.get("created_at")) if cust.get("id") else None):
        if created_at and (created_at - acct_dt).total_seconds() > FRESH_ACCOUNT_HOURS * 3600:
            # 10-minute buckets: a farm script makes its accounts minutes apart, while
            # a store with 100k customers sees several unrelated signups every hour
            b.account_batch = f"{acct_dt:%Y-%m-%dT%H}:{acct_dt.minute // 10}0"
    b.cart_permalink = bool(CART_PERMALINK.match(str(order.get("landing_site") or "")))
    b.ship_country = ((order.get("shipping_address") or {}).get("country_code") or None)
    b.variants = tuple(str(li.get("variant_id") or li.get("sku") or "")
                       for li in order.get("line_items", []))
    return b


def _concentrated(rows, key_of) -> set:
    total, burst = defaultdict(set), defaultdict(set)
    for buyer, b, in_burst in rows:
        k = key_of(b)
        if k is None:
            continue
        total[k].add(buyer)
        if in_burst:
            burst[k].add(buyer)
    return {k for k, ks in burst.items()
            if len(ks) >= HOT_SUBNET_MIN and len(ks) / len(total[k]) >= BURST_ASN_SHARE}


def _not_relay(b: Behavior) -> bool:
    return not (b.asn and b.asn.kind == "relay")


def burst_concentrated_subnets(rows: list[tuple[str, Behavior, bool]]) -> set[str]:
    """/24s (or /48s) where >= HOT_SUBNET_MIN buyers checked out right at release *and*
    almost nobody from them buys at any other time: a proxy block. A VPN exit, campus or
    office NAT is busy at release too, but its buyers keep arriving all day."""
    return _concentrated(rows, lambda b: b.subnet if _not_relay(b) else None)


def burst_concentrated_devices(rows) -> set[str]:
    """Browser fingerprints that many buyers share right at release and rarely otherwise:
    one bot profile reused across tasks, even when every task has its own IP."""
    return _concentrated(rows, lambda b: b.device)


def burst_concentrated_batches(rows) -> set[str]:
    """Account-creation hours shared by many release-burst buyers: an account farm."""
    return _concentrated(rows, lambda b: b.account_batch)


def release_lift(burst: int, total: int, expected: float) -> bool:
    """Over-represented at release, but short of the near-total concentration test."""
    if burst < HOT_SUBNET_MIN:
        return False
    share = burst / total
    return share >= RELEASE_LIFT * expected and share < BURST_ASN_SHARE


def lifted_asns(rows, expected: float) -> set[int]:
    """Networks with ordinary traffic all day whose buyers still crowd the release far
    beyond normal: a VPN or proxy provider that bots share with real users."""
    total, burst = defaultdict(set), defaultdict(set)
    for buyer, b, in_burst in rows:
        if b.asn and b.asn.asn and _not_relay(b):
            total[b.asn.asn].add(buyer)
            if in_burst:
                burst[b.asn.asn].add(buyer)
    return {a for a, ks in burst.items() if release_lift(len(ks), len(total[a]), expected)}


def burst_concentrated_asns(rows: list[tuple[str, Behavior, bool]]) -> set[int]:
    """Same test for whole networks. A consumer ISP's customers trickle in all day; an
    ISP-proxy provider's addresses are only used when the bots fire. This finds proxy
    networks by *when* they show up, without needing their names.
    `rows` is (buyer_key, Behavior, in_burst)."""
    return _concentrated(rows, lambda b: (b.asn.asn or None) if b.asn and _not_relay(b) else None)
