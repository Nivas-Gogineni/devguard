"""Real-world network lists for VPN, proxy and datacenter detection.

    python3 -m devguard.netlists update            # download to data/net (about 50 MB, weekly)
    python3 -m devguard.netlists lookup 1.2.3.4    # what devguard thinks of an address
    python3 -m devguard.netlists coverage          # how many known VPN servers it recognizes

Then put  "asn_db": "net"  in data/drop.json (the path is relative to that file). The
webhook also uses data/net by itself when the drop config names no table.

Only public lists of addresses are downloaded; checkout IPs are never sent anywhere.
If one source fails or comes back suspiciously small, its previous copy is kept.

No list has every VPN. New servers take days to appear, someone's own VPN on a rented
server looks like any datacenter, and "residential" VPNs and proxies borrow home
connections that no list can tell from a real shopper's. For those devguard relies on
behavior: crowding at release, reused browsers, linked identities.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterable

DIR = "data/net"
TABLE = "ip2asn-combined.tsv.gz"
MAX_BYTES = 200_000_000
STALE_DAYS = 14
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")


def parse_lines(raw: bytes) -> Iterable[str]:
    """One address or CIDR per line; anything after a comma or # is ignored."""
    for line in raw.decode("utf-8", "replace").splitlines():
        s = re.split(r"[,#\s]", line.strip(), maxsplit=1)[0]
        if s:
            yield s


def parse_servers(raw: bytes) -> Iterable[str]:
    """Every public IPv4 address in a provider's server list, widened to its /24: people
    leave a VPN from a neighbour of the address they connected to."""
    json.loads(raw.decode("utf-8", "replace").split("\n\n", 1)[0])  # refuse error pages
    for ip in set(_IPV4.findall(raw.decode("utf-8", "replace"))):
        try:
            if ipaddress.ip_address(ip).is_global:
                yield ip.rsplit(".", 1)[0] + ".0/24"
        except ValueError:
            pass


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    kind: str            # what an address on it is: vpn | tor | relay | hosting
    label: str           # shown to the person reviewing; "" when the list names no provider
    least: int           # fewer ranges than this means a broken download
    parse: Callable[[bytes], Iterable[str]] = parse_lines


_X4B = "https://raw.githubusercontent.com/X4BNet/lists_vpn/main/output"
SOURCES = [
    Source("apple-relay", "https://mask-api.icloud.com/egress-ip-ranges.csv",
           "relay", "iCloud Private Relay", 1000),
    Source("tor", "https://check.torproject.org/torbulkexitlist", "tor", "Tor", 200),
    Source("nordvpn", "https://api.nordvpn.com/v1/servers?limit=10000", "vpn", "NordVPN", 200,
           parse_servers),
    Source("mullvad", "https://api.mullvad.net/www/relays/all/", "vpn", "Mullvad", 50, parse_servers),
    Source("pia", "https://serverlist.piaservers.net/vpninfo/servers/v6", "vpn",
           "Private Internet Access", 50, parse_servers),
    Source("vpn-v4", f"{_X4B}/vpn/ipv4.txt", "vpn", "", 2000),
    Source("vpn-v6", f"{_X4B}/vpn/ipv6.txt", "vpn", "", 100),
    Source("datacenter-v4", f"{_X4B}/datacenter/ipv4.txt", "hosting", "", 5000),
    Source("datacenter-v6", f"{_X4B}/datacenter/ipv6.txt", "hosting", "", 500),
]


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "devguard"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("file is far larger than expected")
    return data


def to_ranges(items: Iterable[str]) -> list:
    nets = {4: [], 6: []}
    for s in items:
        try:
            n = ipaddress.ip_network(s, strict=False)
        except ValueError:
            continue
        # One bad line such as 0.0.0.0/0 must not turn every shopper into a VPN user.
        if n.prefixlen >= (8 if n.version == 4 else 16):
            nets[n.version].append(n)
    return [n for v in (4, 6) for n in ipaddress.collapse_addresses(nets[v])]


def _write(path: str, data: bytes) -> None:
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)


def update(folder: str = DIR, get: Callable[[str], bytes] = fetch) -> int:
    """Refresh every list. Returns how many failed (their old copies stay in use)."""
    os.makedirs(folder, exist_ok=True)
    failed = 0
    try:
        raw = get("https://iptoasn.com/data/" + TABLE)
        if len(raw) < 1_000_000 or raw[:2] != b"\x1f\x8b":
            raise ValueError("not the expected table")
        _write(os.path.join(folder, TABLE), raw)
        print(f"  {'network owners':<16} {len(raw) / 1e6:.1f} MB")
    except Exception as e:
        failed += 1
        print(f"  {'network owners':<16} FAILED, keeping the old copy: {e}")
    for s in SOURCES:
        try:
            seen = list(s.parse(get(s.url)))
            if len(seen) < s.least:
                raise ValueError(f"only {len(seen)} entries, expected at least {s.least}")
            nets = to_ranges(seen)
            _write(os.path.join(folder, s.name + ".txt"),
                   "".join(f"{n}\n" for n in nets).encode())
            print(f"  {s.name:<16} {len(nets):,} ranges")
        except Exception as e:
            failed += 1
            print(f"  {s.name:<16} FAILED, keeping the old copy: {e}")
    return failed


def stale_days(folder: str) -> int | None:
    """Age in days of the oldest list, or None if there are none."""
    names = [TABLE] + [s.name + ".txt" for s in SOURCES]
    times = [os.path.getmtime(p) for n in names if os.path.exists(p := os.path.join(folder, n))]
    return int((time.time() - min(times)) / 86400) if times else None


def attach(cfg, folder: str = DIR) -> str | None:
    """Use the downloaded lists when the drop config names no table. Returns a line to
    print, or None. Lists are read once, so restart a running server after updating."""
    if cfg.asn_db is None and os.path.exists(os.path.join(folder, TABLE)):
        from .asn import load
        cfg.asn_db = load(folder)
    elif cfg.asn_db is None:
        return ("no network lists: VPN and datacenter checks are off. "
                "Run  python3 -m devguard.netlists update")
    age = stale_days(folder)
    if age is not None and age > STALE_DAYS:
        return f"network lists are {age} days old. Run  python3 -m devguard.netlists update"
    return None


def coverage(folder: str = DIR) -> str:
    """Recognize each provider's servers with that provider's own list taken away. This is
    the best stand-in for VPNs that don't publish a list at all."""
    from .asn import AsnDB
    providers = [s for s in SOURCES if s.parse is parse_servers]
    lines = [f"{'provider':<26}{'/24s':>7}{'VPN':>8}{'datacenter':>12}{'missed':>9}"]
    for s in providers:
        path = os.path.join(folder, s.name + ".txt")
        if not os.path.exists(path):
            continue
        db = AsnDB(folder, skip={p.name for p in providers})
        nets = [n for line in open(path) for n in
                ipaddress.ip_network(line.strip()).subnets(new_prefix=24)]
        kinds = [getattr(db.lookup(str(n[1])), "kind", None) for n in nets]
        v, h = (sum(k == x for k in kinds) / len(kinds) for x in ("vpn", "hosting"))
        lines.append(f"{s.label:<26}{len(nets):>7,}{v:>8.1%}{h:>12.1%}{1 - v - h:>9.1%}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devguard.netlists", description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("update", "lookup", "coverage"))
    ap.add_argument("ips", nargs="*")
    ap.add_argument("--dir", default=DIR)
    a = ap.parse_args(argv)
    if a.cmd == "update":
        print(f"downloading to {a.dir}")
        return 1 if update(a.dir) else 0
    if stale_days(a.dir) is None:
        print(f"no lists in {a.dir}: run  python3 -m devguard.netlists update", file=sys.stderr)
        return 2
    if a.cmd == "coverage":
        print(coverage(a.dir))
        return 0
    from .asn import AsnDB
    db = AsnDB(a.dir)
    for ip in a.ips:
        i = db.lookup(ip)
        print(f"{ip}  " + (f"{i.kind or 'ordinary'}{f' ({i.label})' if i.label else ''}, "
                           f"AS{i.asn} {i.name}, {i.country or '??'}" if i else "unknown"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
