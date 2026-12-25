"""Offline IP -> ASN (network owner) lookup.

Reads the free iptoasn.com table (ip2asn-combined.tsv.gz, or the -v4 / -v6 files):
one line per range, tab-separated

    range_start  range_end  AS_number  country_code  AS_description

Pass a folder made by `python -m devguard.netlists update` instead of a file and the
real VPN, Tor, datacenter and iCloud Private Relay lists in it are used as well.

No network calls at checkout time: the whole table is loaded into sorted arrays and
looked up with bisect. Download it yourself and point the drop config at it
(`"asn_db": "ip2asn-combined.tsv.gz"`); refresh it weekly. Any table in the same
five-column format works, so you can swap in another provider's export.

Two ways an ASN becomes suspicious:
  * kind "hosting": the network belongs to a cloud/datacenter provider. Real shoppers
    almost never check out from one; datacenter proxies and cloud-hosted bots do.
    Detected from the AS name, plus any ASNs you list in `hosting_asns`.
  * kind "proxy": ASNs you list in `proxy_asns` (e.g. ones your own past fraud cases
    keep coming from). ISP proxies are deliberately announced from consumer-looking
    networks, so names alone won't find them -- see `burst_concentrated_asns` instead.
"""
from __future__ import annotations

import bisect
import gzip
import os
import re
import socket
from dataclasses import dataclass

HOSTING_NAME = re.compile(
    r"amazon|\baws\b|google cloud|google-cloud|microsoft|azure|digitalocean|linode|"
    r"vultr|choopa|\bovh|hetzner|leaseweb|contabo|oracle|alibaba|tencent|\bm247|datacamp|"
    r"cdn77|hostinger|hostwinds|scaleway|ionos|colocrossing|psychz|quadranet|servers\.com|"
    r"zenlayer|data ?cent(er|re)|hosting|\bvps\b",
    re.I)
# Consumer VPN providers. Lots of privacy-minded real shoppers use these too, so a VPN
# alone is a small signal; it matters when one provider is crowded at release.
VPN_NAME = re.compile(
    r"\bvpn\b|mullvad|nordvpn|tefincom|surfshark|expressvpn|express vpn|"
    r"private internet access|windscribe|ipvanish|cyberghost|proton ?ag|hide\.?me",
    re.I)
# Never call these hosting: iCloud Private Relay, Cloudflare WARP and similar privacy
# relays send ordinary iPhone/Safari shoppers out through them.
# Hosts that VPN providers rent servers from: a shopper's VPN that isn't on any list
# usually shows up as one of these.
VPN_HOST = re.compile(r"\bm247|datacamp|cdn77|leaseweb|quadranet|packethub|\bxtom|"
                      r"tzulo|31173|hydra communications|\bglesys|clouvider", re.I)
# Linode is a cloud host that now carries Akamai's name.
RELAY_NAME = re.compile(r"^(?!.*linode).*(akamai|cloudflare|fastly|\bapple\b)", re.I)


def _num(ip: str) -> tuple[int, int]:
    """(version, integer value). Much faster than ipaddress for 700k table rows."""
    v = 6 if ":" in ip else 4
    try:
        raw = socket.inet_pton(socket.AF_INET6 if v == 6 else socket.AF_INET, ip)
    except OSError:
        raise ValueError(f"not an IP address: {ip!r}") from None
    n = int.from_bytes(raw, "big")
    if v == 6 and n >> 32 == 0xFFFF:  # ::ffff:1.2.3.4 is an IPv4 shopper
        return 4, n & 0xFFFFFFFF
    return v, n


@dataclass(frozen=True)
class AsnInfo:
    asn: int
    name: str
    country: str
    kind: str | None  # "hosting" | "proxy" | "vpn" | "tor" | "relay" | None
    label: str = ""   # provider, when a list names it ("NordVPN")
    soft: bool = False  # a datacenter, but one that could well be an ordinary shopper's VPN


class RangeSet:
    """Non-overlapping CIDRs, one per line in a file."""
    def __init__(self, path: str):
        rows = {4: [], 6: []}
        with open(path) as f:
            for line in f:
                net = line.strip()
                if net:
                    addr, _, bits = net.partition("/")
                    v, lo = _num(addr)
                    size = 32 if v == 4 else 128
                    rows[v].append((lo, lo + (1 << (size - int(bits or size))) - 1))
        for v in rows:
            rows[v].sort()
        self.lo = {v: [r[0] for r in rows[v]] for v in rows}
        self.hi = {v: [r[1] for r in rows[v]] for v in rows}

    def has(self, v: int, n: int) -> bool:
        i = bisect.bisect_right(self.lo[v], n) - 1
        return i >= 0 and n <= self.hi[v][i]


class AsnDB:
    def __init__(self, path: str, hosting_asns=(), proxy_asns=(), vpn_asns=(), skip=()):
        self.hosting_asns = {int(a) for a in hosting_asns}
        self.proxy_asns = {int(a) for a in proxy_asns}
        self.vpn_asns = {int(a) for a in vpn_asns}
        self.lists: list[tuple] = []  # (Source, RangeSet), most specific first
        if os.path.isdir(path):
            from .netlists import SOURCES, TABLE
            for src in SOURCES:
                p = os.path.join(path, src.name + ".txt")
                if src.name not in skip and os.path.exists(p):
                    self.lists.append((src, RangeSet(p)))
            path = os.path.join(path, TABLE)
        # separate tables per IP version so integer ranges never mix
        self._starts = {4: [], 6: []}
        self._rows = {4: [], 6: []}
        opener = gzip.open if path.endswith(".gz") else open
        rows = {4: [], 6: []}
        with opener(path, "rt", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 5:
                    continue
                try:
                    (v, lo), (_, hi) = _num(parts[0]), _num(parts[1])
                    asn = int(parts[2])
                except ValueError:
                    continue
                if asn == 0:  # "Not routed"
                    continue
                rows[v].append((lo, hi, asn, parts[3], parts[4]))
        for v in (4, 6):
            rows[v].sort()
            self._starts[v] = [r[0] for r in rows[v]]
            self._rows[v] = rows[v]

    def __len__(self):
        return len(self._rows[4]) + len(self._rows[6])

    def lookup(self, ip: str | None) -> AsnInfo | None:
        if not ip:
            return None
        try:
            v, n = _num(ip.strip())
        except ValueError:
            return None
        asn, cc, name = 0, "", ""   # 0: no owner on record; never compared between orders
        i = bisect.bisect_right(self._starts[v], n) - 1
        if i >= 0 and n <= self._rows[v][i][1]:
            _, _, asn, cc, name = self._rows[v][i]
        kind, label, soft = self._kind(asn, name, v, n)
        if not asn and not kind:
            return None
        return AsnInfo(asn, name or label or "unlisted network", cc, kind, label, soft)

    def _kind(self, asn: int, name: str, v: int, n: int) -> tuple[str | None, str, bool]:
        # Your own lists win, then lists that name the provider, then the owner's name,
        # then the broad community lists.
        src = next((s for s, r in self.lists if r.has(v, n)), None)
        label = src.label if src else ""
        if asn in self.proxy_asns:
            return "proxy", label, False
        if asn in self.vpn_asns:
            return "vpn", label, False
        if asn in self.hosting_asns:
            return "hosting", label, False
        if label:
            return src.kind, label, False
        if RELAY_NAME.search(name):
            return "relay", "", False  # shared by many real shoppers: never a signal or link
        if (src and src.kind == "vpn") or VPN_NAME.search(name):
            return "vpn", "", False
        if VPN_HOST.search(name):
            return "hosting", "", True
        if HOSTING_NAME.search(name):
            return "hosting", "", False
        if src:
            return src.kind, "", True
        return None, "", False


_CACHE: dict[tuple, AsnDB] = {}


def load(path: str, hosting_asns=(), proxy_asns=(), vpn_asns=()) -> AsnDB:
    key = (path, tuple(sorted(hosting_asns)), tuple(sorted(proxy_asns)),
           tuple(sorted(vpn_asns)))
    if key not in _CACHE:
        _CACHE[key] = AsnDB(path, hosting_asns, proxy_asns, vpn_asns)
    return _CACHE[key]
