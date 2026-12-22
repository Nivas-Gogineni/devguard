"""Link orders that belong to the same real-world buyer, then group them with union-find.

Blocking keeps this near-linear: we only compare orders that share a zip+house number,
a canonical email, a phone number, or a catch-all email domain.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .normalize import (FREEMAIL, Address, Email, normalize_email, normalize_name,
                        normalize_phone, parse_address)
from .signals import (Behavior, DropConfig, burst_concentrated_asns,
                      burst_concentrated_batches, burst_concentrated_devices,
                      burst_concentrated_subnets, extract, lifted_asns)

CATCHALL_MIN_LOCALS = 4  # distinct mailboxes on one private domain within a drop
BURST_SECONDS = 120      # "proxy burst": same hot subnet, both this soon after a release


@dataclass
class Prepared:
    order: dict
    id: str
    email: Email | None
    phone: str | None
    name: str
    addr: Address | None
    created_at: datetime | None
    qty: int
    behavior: Behavior = field(default_factory=Behavior)
    secs_after_release: float | None = None

    @property
    def buyer_key(self) -> str:
        return self.email.canonical if self.email else self.id


def prepare(order: dict, cfg: DropConfig | None = None) -> Prepared:
    ship = order.get("shipping_address") or {}
    cust = order.get("customer") or {}
    name = normalize_name(ship.get("first_name") or cust.get("first_name"),
                          ship.get("last_name") or cust.get("last_name"))
    created = order.get("created_at")
    try:
        created_at = datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None
    except ValueError:
        created_at = None
    return Prepared(
        behavior=extract(order, created_at, (cfg or DropConfig()).asn_db),
        secs_after_release=(cfg or DropConfig()).seconds_after_release(created_at),
        order=order,
        id=str(order["id"]),
        email=normalize_email(order.get("email") or cust.get("email")),
        phone=normalize_phone(order.get("phone") or ship.get("phone") or cust.get("phone")),
        name=name,
        addr=parse_address(ship),
        created_at=created_at,
        qty=sum(int(li.get("quantity", 1)) for li in order.get("line_items", [])),
    )


def osa_distance(a: str, b: str) -> int:
    """Optimal-string-alignment edit distance: insert/delete/substitute/adjacent swap."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


def streets_match(a: str, b: str) -> bool:
    a, b = a.replace(" ", ""), b.replace(" ", "")
    if not a or not b:
        return False
    if a == b:
        return True
    allowed = 1 if max(len(a), len(b)) <= 7 else 2
    return osa_distance(a, b) <= allowed


def units_match(a: str, b: str) -> bool:
    # A missing unit matches anything: jiggers add/remove fake units freely.
    return not a or not b or a == b


def same_address(x: Address, y: Address) -> bool:
    return (x.zip5 and x.block_key == y.block_key and units_match(x.unit, y.unit)
            and streets_match(x.street_core, y.street_core))


class UnionFind:
    def __init__(self, items):
        self.parent = {i: i for i in items}

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


@dataclass
class Cluster:
    orders: list[Prepared]
    reasons: dict[str, int] = field(default_factory=dict)  # link reason -> count
    catchall_domains: set[str] = field(default_factory=set)
    hot_subnets: set[str] = field(default_factory=set)
    burst_asns: set[int] = field(default_factory=set)
    hot_devices: set[str] = field(default_factory=set)      # one browser profile at release
    account_batches: set[str] = field(default_factory=set)  # accounts made in one batch
    lifted_asns: set[int] = field(default_factory=set)      # network over-represented at release


def find_catchall_domains(prepped: list[Prepared]) -> set[str]:
    locals_by_domain: dict[str, set[str]] = defaultdict(set)
    for p in prepped:
        if p.email and p.email.domain not in FREEMAIL:
            locals_by_domain[p.email.domain].add(p.email.local)
    return {d for d, locs in locals_by_domain.items() if len(locs) >= CATCHALL_MIN_LOCALS}


def cluster_orders(orders: list[dict], cfg: DropConfig | None = None) -> list[Cluster]:
    prepped = [prepare(o, cfg) for o in orders]
    by_id = {p.id: p for p in prepped}
    uf = UnionFind(by_id)
    edges: list[tuple[str, str, str]] = []

    def link_all(group: list[str], reason: str):
        for other in group[1:]:
            edges.append((group[0], other, reason))
            uf.union(group[0], other)

    # exact-key blocks
    catchall = find_catchall_domains(prepped)
    in_burst = [p for p in prepped
                if p.secs_after_release is not None and p.secs_after_release <= BURST_SECONDS]
    in_burst_ids = {p.id for p in in_burst}
    rows = [(p.buyer_key, p.behavior, p.id in in_burst_ids) for p in prepped]
    burst_hot = burst_concentrated_subnets(rows)
    burst_asn = burst_concentrated_asns(rows)
    hot_dev = burst_concentrated_devices(rows)
    hot_batch = burst_concentrated_batches(rows)
    lifted = lifted_asns(rows, (cfg or DropConfig()).expected_burst_share)
    blocks: dict[tuple, list[str]] = defaultdict(list)
    for p in prepped:
        if p.email:
            blocks[("email", p.email.canonical)].append(p.id)
            if p.email.domain in catchall:
                blocks[("catchall", p.email.domain)].append(p.id)
        # Rings with a fresh identity per order still share a proxy block and fire together.
        # The block must be crowded inside the window and quiet the rest of the drop,
        # so a campus network or VPN exit whose users arrive all day never links.
        if p.id in in_burst_ids and p.behavior.subnet in burst_hot:
            blocks[("proxy-burst", p.behavior.subnet)].append(p.id)
        # Same idea for a bot profile reused on every task, and for a batch of farm
        # accounts: crowded at release, quiet otherwise.
        if p.id in in_burst_ids and p.behavior.device in hot_dev:
            blocks[("device-burst", p.behavior.device)].append(p.id)
        if p.id in in_burst_ids and p.behavior.account_batch in hot_batch:
            blocks[("account-batch", p.behavior.account_batch)].append(p.id)
        if p.phone:
            blocks[("phone", p.phone)].append(p.id)
    for (kind, _), ids in blocks.items():
        if len(ids) > 1:
            link_all(ids, kind)

    # fuzzy address block: same zip + house number, then compare street/unit pairwise
    addr_blocks: dict[tuple, list[Prepared]] = defaultdict(list)
    for p in prepped:
        if p.addr and p.addr.house and p.addr.zip5:
            addr_blocks[p.addr.block_key].append(p)
    for group in addr_blocks.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                if same_address(group[i].addr, group[j].addr):
                    edges.append((group[i].id, group[j].id, "address"))
                    uf.union(group[i].id, group[j].id)

    members: dict[str, list[Prepared]] = defaultdict(list)
    for p in prepped:
        members[uf.find(p.id)].append(p)
    clusters = {root: Cluster(orders=ps) for root, ps in members.items()}
    for a, _, reason in edges:
        c = clusters[uf.find(a)]
        c.reasons[reason] = c.reasons.get(reason, 0) + 1
    for c in clusters.values():
        c.hot_subnets = {p.behavior.subnet for p in c.orders if p.behavior.subnet in burst_hot}
        c.burst_asns = {p.behavior.asn.asn for p in c.orders
                        if p.behavior.asn and p.behavior.asn.asn in burst_asn}
        c.catchall_domains = {p.email.domain for p in c.orders
                              if p.email and p.email.domain in catchall}
        c.hot_devices = {p.behavior.device for p in c.orders if p.behavior.device in hot_dev}
        c.account_batches = {p.behavior.account_batch for p in c.orders
                             if p.behavior.account_batch in hot_batch}
        # only orders that themselves came in the release burst: a real customer on the
        # same VPN hours later isn't part of what made the network look crowded
        c.lifted_asns = {p.behavior.asn.asn for p in c.orders
                         if p.id in in_burst_ids and p.behavior.asn
                         and p.behavior.asn.asn in lifted}
    return list(clusters.values())
