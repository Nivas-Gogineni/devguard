"""Offline IP -> ASN (network owner) lookup.

Reads the free iptoasn.com table (ip2asn-combined.tsv.gz, or the -v4 / -v6 files):
one line per range, tab-separated

    range_start  range_end  AS_number  country_code  AS_description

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
import ipaddress
import re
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
RELAY_NAME = re.compile(r"akamai|cloudflare|fastly|apple", re.I)


@dataclass(frozen=True)
class AsnInfo:
    asn: int
    name: str
    country: str
    kind: str | None  # "hosting" | "proxy" | "vpn" | "relay" | None


class AsnDB:
    def __init__(self, path: str, hosting_asns=(), proxy_asns=(), vpn_asns=()):
        self.hosting_asns = {int(a) for a in hosting_asns}
        self.proxy_asns = {int(a) for a in proxy_asns}
        self.vpn_asns = {int(a) for a in vpn_asns}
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
                    lo, hi = ipaddress.ip_address(parts[0]), ipaddress.ip_address(parts[1])
                    asn = int(parts[2])
                except ValueError:
                    continue
                if asn == 0:  # "Not routed"
                    continue
                rows[lo.version].append((int(lo), int(hi), asn, parts[3], parts[4]))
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
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        n, v = int(addr), addr.version
        i = bisect.bisect_right(self._starts[v], n) - 1
        if i < 0:
            return None
        lo, hi, asn, cc, name = self._rows[v][i]
        if n > hi:
            return None
        return AsnInfo(asn, name, cc, self._kind(asn, name))

    def _kind(self, asn: int, name: str) -> str | None:
        if asn in self.proxy_asns:
            return "proxy"
        if asn in self.vpn_asns:
            return "vpn"
        if asn in self.hosting_asns:
            return "hosting"
        if RELAY_NAME.search(name):
            return "relay"  # shared by many real shoppers: never a signal, never linked
        if VPN_NAME.search(name):
            return "vpn"
        if HOSTING_NAME.search(name):
            return "hosting"
        return None


_CACHE: dict[tuple, AsnDB] = {}


def load(path: str, hosting_asns=(), proxy_asns=(), vpn_asns=()) -> AsnDB:
    key = (path, tuple(sorted(hosting_asns)), tuple(sorted(proxy_asns)),
           tuple(sorted(vpn_asns)))
    if key not in _CACHE:
        _CACHE[key] = AsnDB(path, hosting_asns, proxy_asns, vpn_asns)
    return _CACHE[key]
