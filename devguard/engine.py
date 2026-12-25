"""Incremental clustering: add one order at a time without redoing the whole window.

`cluster_orders` (cluster.py) rebuilds everything from scratch, which costs ~1 s per order
at 20k orders and would blow Shopify's 5 s webhook timeout well before a big drop ends.
`Engine` keeps the same answer up to date as orders arrive:

* Identity links (email, phone, address, catch-all domain) only ever grow as orders are
  added. They go into union-find `ident`, and each new order is compared only with the
  orders that share one of its keys.
* Final groups live in a second union-find, `full` = identity links + burst links
  (proxy subnet, browser fingerprint, account-creation batch). Burst links are not
  monotonic: a /24 that looked like a bot burst early can stop looking like one once
  ordinary buyers from it arrive. When a key turns hot its burst orders are linked in
  `full`; when one cools off (rare), `full` is rebuilt from `ident` plus the keys that
  are still hot.

`add()` returns ids whose group or group facts may have changed, so the caller re-scores
only those groups. `clusters()` returns every group and equals `cluster_orders()` on the
same orders (the tests check this on synthetic drops).

Orders never leave an Engine; the webhook rebuilds it when orders age out of the window.
"""
from __future__ import annotations

from collections import defaultdict

from .cluster import (BURST_SECONDS, CATCHALL_MIN_LOCALS, Cluster, Prepared, prepare,
                      same_address)
from .normalize import FREEMAIL
from .signals import BURST_ASN_SHARE, HOT_SUBNET_MIN, DropConfig, release_lift

# Keys whose "crowded at release, quiet otherwise" status links orders, and the reason
# each link is reported under. ("a", asn) is counted too but only scored, never linked.
LINK_KINDS = {"s": "proxy-burst", "d": "device-burst", "b": "account-batch"}


class _UF:
    """Union-find that also keeps each group's members and link-reason counts."""

    def __init__(self):
        self.parent: dict[str, str] = {}
        self.members: dict[str, list[str]] = {}
        self.edges: dict[str, dict[str, int]] = {}

    def add(self, x: str) -> None:
        self.parent[x] = x
        self.members[x] = [x]
        self.edges[x] = {}

    def find(self, x: str) -> str:
        parent = self.parent
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(self, a: str, b: str, reason: str) -> None:
        """Link a and b, counting one `reason` edge even if they were already together
        (that is how cluster_orders counts edges)."""
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if len(self.members[ra]) < len(self.members[rb]):
                ra, rb = rb, ra
            self.parent[rb] = ra
            self.members[ra].extend(self.members.pop(rb))
            for k, v in self.edges.pop(rb).items():
                self.edges[ra][k] = self.edges[ra].get(k, 0) + v
        e = self.edges[ra]
        e[reason] = e.get(reason, 0) + 1

    def copy(self) -> "_UF":
        u = _UF()
        u.parent = dict(self.parent)
        u.members = {r: list(m) for r, m in self.members.items()}
        u.edges = {r: dict(e) for r, e in self.edges.items()}
        return u


class Engine:
    def __init__(self, cfg: DropConfig | None = None):
        self.cfg = cfg or DropConfig()
        self.p: dict[str, Prepared] = {}
        self.ident = _UF()
        self.full = _UF()
        self.key_first: dict[tuple, str] = {}              # exact key -> first order id
        self.addr_blocks: dict[tuple, list[str]] = defaultdict(list)
        self.domain_orders: dict[str, list[str]] = defaultdict(list)
        self.domain_locals: dict[str, set[str]] = defaultdict(set)
        self.catchall: set[str] = set()
        # burst concentration (same test as signals._concentrated), per ("s", subnet) and
        # ("a", asn): distinct buyers overall and inside a release burst
        self.net_total: dict[tuple, set[str]] = defaultdict(set)
        self.net_burst: dict[tuple, set[str]] = defaultdict(set)
        self.net_orders: dict[tuple, list[str]] = defaultdict(list)
        self.hot: set[tuple] = set()
        self.lifted: set[int] = set()                                # ASNs over-represented
        self.key_burst: dict[tuple, list[str]] = defaultdict(list)   # link key -> in-burst ids
        self.burst_ids: set[str] = set()
        self.rebuilds = 0

    def __len__(self) -> int:
        return len(self.p)

    # ---------- links ----------
    def _link(self, a: str, b: str, reason: str) -> None:
        self.ident.union(a, b, reason)
        self.full.union(a, b, reason)

    def _key(self, key: tuple, oid: str, reason: str) -> None:
        first = self.key_first.setdefault(key, oid)
        if first != oid:
            self._link(first, oid, reason)

    def _is_hot(self, net: tuple) -> bool:
        burst = self.net_burst.get(net)
        if not burst or len(burst) < HOT_SUBNET_MIN:
            return False
        return len(burst) / len(self.net_total[net]) >= BURST_ASN_SHARE

    def _link_key(self, uf: _UF, key: tuple) -> None:
        ids = self.key_burst[key]
        for i in ids[1:]:
            uf.union(ids[0], i, LINK_KINDS[key[0]])

    def _rebuild_full(self) -> None:
        self.full = self.ident.copy()
        for key in self.hot:
            if key[0] in LINK_KINDS:
                self._link_key(self.full, key)
        self.rebuilds += 1

    # ---------- public API ----------
    def add(self, order: dict) -> set[str]:
        """Add an order; return ids of orders whose group or group facts may have changed
        (one id per affected group is enough to find it)."""
        p = prepare(order, self.cfg)
        oid = p.id
        if oid in self.p:  # webhook retry: same order again
            return {oid}
        self.p[oid] = p
        self.ident.add(oid)
        self.full.add(oid)
        touched = {oid}

        if p.email:
            self._key(("email", p.email.canonical), oid, "email")
            d = p.email.domain
            if d not in FREEMAIL:
                self.domain_orders[d].append(oid)
                self.domain_locals[d].add(p.email.local)
                if d in self.catchall:
                    self._key(("catchall", d), oid, "catchall")
                elif len(self.domain_locals[d]) >= CATCHALL_MIN_LOCALS:
                    self.catchall.add(d)  # domain just became catch-all: link all of it
                    for other in self.domain_orders[d]:
                        self._key(("catchall", d), other, "catchall")
                    touched.update(self.domain_orders[d])
        if p.phone:
            self._key(("phone", p.phone), oid, "phone")
        a = p.addr
        if a and a.house and a.zip5:
            block = self.addr_blocks[a.block_key]
            for other in block:
                if same_address(self.p[other].addr, a):
                    self._link(other, oid, "address")
            block.append(oid)

        b = p.behavior
        in_burst = p.secs_after_release is not None and p.secs_after_release <= BURST_SECONDS
        relay = bool(b.asn and b.asn.kind == "relay")
        # keys that can link (a relay order is linked too if its subnet is hot, as in
        # cluster_orders) and keys whose buyer counts decide hot / lifted
        link_keys, count_keys = [], []
        if b.subnet is not None:
            link_keys.append(("s", b.subnet))
            if not relay:
                count_keys.append(("s", b.subnet))
        if b.asn and b.asn.asn and not relay:
            count_keys.append(("a", b.asn.asn))
        for k, v in (("d", b.device), ("b", b.account_batch)):
            if v is not None:
                link_keys.append((k, v))
                count_keys.append((k, v))
        if in_burst:
            self.burst_ids.add(oid)
            for key in link_keys:
                self.key_burst[key].append(oid)
        cooled, flipped_on = False, set()
        for net in count_keys:
            was = net in self.hot
            self.net_total[net].add(p.buyer_key)
            if in_burst:
                self.net_burst[net].add(p.buyer_key)
            self.net_orders[net].append(oid)
            now = self._is_hot(net)
            if now != was:  # every group with an order on this key changes
                touched.update(self.net_orders[net])
                if now:
                    self.hot.add(net)
                    if net[0] in LINK_KINDS:
                        self._link_key(self.full, net)
                        flipped_on.add(net)
                else:
                    self.hot.discard(net)
                    cooled = cooled or net[0] in LINK_KINDS
            if net[0] == "a":
                lifted = release_lift(len(self.net_burst.get(net, ())),
                                      len(self.net_total[net]), self.cfg.expected_burst_share)
                if lifted != (net[1] in self.lifted):
                    touched.update(self.net_orders[net])
                    (self.lifted.add if lifted else self.lifted.discard)(net[1])
        if in_burst:  # one more order on a key that was already hot
            for key in link_keys:
                if key in self.hot and key not in flipped_on:
                    first = self.key_burst[key][0]
                    if first != oid:
                        self.full.union(first, oid, LINK_KINDS[key[0]])
        if cooled:
            self._rebuild_full()
        return touched

    def _cluster(self, root: str) -> Cluster:
        ps = [self.p[i] for i in self.full.members[root]]
        c = Cluster(orders=ps, reasons=dict(self.full.edges[root]))
        hot = self.hot
        c.hot_subnets = {p.behavior.subnet for p in ps if ("s", p.behavior.subnet) in hot}
        c.burst_asns = {p.behavior.asn.asn for p in ps
                        if p.behavior.asn and ("a", p.behavior.asn.asn) in hot}
        c.catchall_domains = {p.email.domain for p in ps
                              if p.email and p.email.domain in self.catchall}
        c.hot_devices = {p.behavior.device for p in ps if ("d", p.behavior.device) in hot}
        c.account_batches = {p.behavior.account_batch for p in ps
                             if ("b", p.behavior.account_batch) in hot}
        c.lifted_asns = {p.behavior.asn.asn for p in ps
                         if p.id in self.burst_ids and p.behavior.asn
                         and p.behavior.asn.asn in self.lifted}
        return c

    def clusters_of(self, ids) -> list[Cluster]:
        """The current groups containing any of these order ids."""
        return [self._cluster(r) for r in {self.full.find(i) for i in ids if i in self.p}]

    def clusters(self) -> list[Cluster]:
        return [self._cluster(r) for r in list(self.full.members)]
