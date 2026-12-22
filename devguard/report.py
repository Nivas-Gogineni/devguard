"""Load a past drop, score it, and describe each suspicious group for a store owner.

Orders can come from:
  * a JSON file: a list of orders, or Shopify's {"orders": [...]}
  * a CSV from Shopify admin (Orders > Export). It has no IP, browser, card or account
    data, so only identity, timing, discount-code and item checks can run on it.
  * the webhook's SQLite database (.db)
"""
from __future__ import annotations

import csv
import json
import random
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from .cluster import Cluster, cluster_orders
from .score import HOLD_AT, REVIEW_AT, is_undisguised_repeat, limited_units, score_cluster
from .signals import DropConfig

WINDOW_HOURS = 48  # same span the webhook compares orders over
SPOT_CHECK = 20    # allowed groups offered for a second look


def _csv_time(s: str) -> str | None:
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s.strip(), fmt).isoformat()
        except ValueError:
            pass
    return None


def load_csv(path: str) -> list[dict]:
    """Shopify's order export: one row per line item, order details on the first row only."""
    orders: dict[str, dict] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = {"Name", "Created at", "Lineitem quantity"} - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path} doesn't look like a Shopify order export: "
                             f"missing column(s) {', '.join(sorted(missing))}")
        for r in reader:
            # Shopify writes zips and phones as '02134 so spreadsheets keep the zero
            g = lambda k: (r.get(k) or "").strip().lstrip("'")
            name = g("Name")
            if not name:
                continue
            o = orders.get(name)
            if o is None:
                first, _, last = g("Shipping Name").partition(" ")
                o = orders[name] = {
                    "id": g("Id") or name, "name": name, "email": g("Email"),
                    "phone": g("Phone") or g("Shipping Phone") or None,
                    "created_at": _csv_time(g("Created at")),
                    "shipping_address": {
                        "first_name": first, "last_name": last,
                        "address1": g("Shipping Address1"), "address2": g("Shipping Address2"),
                        "city": g("Shipping City"), "province_code": g("Shipping Province"),
                        "zip": g("Shipping Zip"), "country_code": g("Shipping Country") or None},
                    "discount_codes": [{"code": g("Discount Code")}] if g("Discount Code") else [],
                    "line_items": [], "_no_history": True}
            if g("Lineitem name") or g("Lineitem sku"):
                o["line_items"].append({"sku": g("Lineitem sku") or g("Lineitem name"),
                                        "name": g("Lineitem name"),
                                        "quantity": int(float(g("Lineitem quantity") or 1))})
    return list(orders.values())


def load_orders(path: str) -> list[dict]:
    if path.endswith(".db"):
        con = sqlite3.connect(f"file:{quote(path)}?mode=ro", uri=True)
        try:
            return [json.loads(b) for (b,) in con.execute("SELECT body FROM orders")]
        finally:
            con.close()
    if path.lower().endswith(".csv"):
        return load_csv(path)
    with open(path) as f:
        data = json.load(f)
    return data["orders"] if isinstance(data, dict) else data


def _when(o: dict) -> datetime | None:
    try:
        t = datetime.fromisoformat((o.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def in_window(orders: list[dict], cfg: DropConfig, hours: int = WINDOW_HOURS) -> list[dict]:
    """Orders around the drop. A year of history would link every loyal customer to
    themselves and push them past the per-customer limit."""
    times = [t for t in map(_when, orders) if t]
    if not times:
        return []
    span = timedelta(hours=hours)
    if cfg.go_live:
        lo, hi = cfg.go_live - span, max([cfg.go_live, *cfg.restocks]) + span
    else:
        lo, hi = max(times) - span, max(times)
    return [o for o in orders if (t := _when(o)) and lo <= t <= hi]


def headline(c: Cluster) -> str:
    """What ties the group together, in a few words."""
    n = len(c.orders)
    if n == 1:
        return c.orders[0].name.title() or c.orders[0].id
    if is_undisguised_repeat(c):
        return f"{c.orders[0].name.title() or 'One customer'}, {n} orders"
    if c.catchall_domains:
        return "Emails at " + ", ".join(sorted(c.catchall_domains))
    addrs = Counter((p.addr.house, p.addr.zip5) for p in c.orders if p.addr and p.addr.house)
    if addrs:
        (house, zip5), k = addrs.most_common(1)[0]
        if k >= 2 and k * 2 >= n:
            # The most used spelling, so a jigged one rarely becomes the title.
            seen = Counter(p.order["shipping_address"].get("address1") or "" for p in c.orders
                           if p.addr and (p.addr.house, p.addr.zip5) == (house, zip5))
            raw = min(seen, key=lambda a: (-seen[a], len(a), a))
            return f"{raw}, {zip5}"
    if "proxy-burst" in c.reasons and c.hot_subnets:
        return "Network " + sorted(c.hot_subnets)[0]
    if "device-burst" in c.reasons:
        return "One browser profile"
    if "account-batch" in c.reasons:
        return "Accounts made together"
    return f"Linked by {_links(c.reasons)}" if c.reasons else f"{n} orders"


LINK_WORDS = {"address": "address", "email": "email", "phone": "phone",
              "catchall": "email domain", "proxy-burst": "network at release",
              "device-burst": "browser profile", "account-batch": "account creation time"}


def _links(kinds) -> str:
    words = [w for k, w in LINK_WORDS.items() if k in kinds]
    return " and ".join([", ".join(words[:-1]), words[-1]] if len(words) > 1 else words)


def _order_row(p, cfg: DropConfig) -> dict:
    s, b = p.order.get("shipping_address") or {}, p.behavior
    place = " ".join(x for x in (s.get("city"), s.get("province_code"), s.get("zip")) if x)
    street = " ".join(x for x in (s.get("address1"), s.get("address2")) if x)
    return {
        "id": p.id, "number": str(p.order.get("name") or p.id),
        "created_at": p.order.get("created_at"), "after": p.secs_after_release,
        "name": " ".join(x for x in (s.get("first_name"), s.get("last_name")) if x),
        "email": p.order.get("email") or (p.order.get("customer") or {}).get("email") or "",
        "address": ", ".join(x for x in (street, place) if x),
        "ip": b.ip or "", "network": b.asn.name if b.asn else "",
        "items": ", ".join(f"{li.get('quantity', 1)} × "
                           f"{li.get('sku') or li.get('name') or li.get('variant_id') or 'item'}"
                           for li in p.order.get("line_items", [])),
        "units": limited_units(p, cfg)}


def build(orders: list[dict], cfg: DropConfig, hours: int = WINDOW_HOURS) -> dict:
    """The whole report as plain data. Decisions the owner made are added by review.py."""
    kept = in_window(orders, cfg, hours)
    scored = [(c, score_cluster(c, cfg)) for c in cluster_orders(kept, cfg)]
    flagged = [x for x in scored if x[1].decision != "allow"]
    allowed = sorted((x for x in scored if x[1].decision == "allow"),
                     key=lambda x: min(x[1].order_ids))
    # Labels only on flagged orders can't reveal what devguard misses. Seeded, so the
    # same orders come up each time the report is opened.
    spot = random.Random(0).sample(allowed, min(SPOT_CHECK, len(allowed)))

    def group(c, v):
        rows = sorted((_order_row(p, cfg) for p in c.orders),
                      key=lambda r: (_when(r) or datetime.max.replace(tzinfo=timezone.utc), r["id"]))
        reasons = []
        for r in v.reasons:
            pts, _, text = r.partition(" ")
            if " orders linked (" in text:  # pair counts are for debugging, not for owners
                text = f"{len(rows)} orders linked by {_links(c.reasons)}"
            reasons.append({"points": int(pts), "text": text})
        return {"id": min(v.order_ids), "decision": v.decision, "score": v.score,
                "title": headline(c), "reasons": reasons, "orders": rows,
                "units": sum(r["units"] for r in rows)}

    groups = [group(*x) for x in flagged]
    groups.sort(key=lambda g: (g["decision"] != "hold", -g["score"], -len(g["orders"]), g["id"]))
    total_units = sum(limited_units(p, cfg) for c, _ in scored for p in c.orders)

    def total(d):
        gs = [g for g in groups if g["decision"] == d]
        return {"groups": len(gs), "orders": sum(len(g["orders"]) for g in gs),
                "units": sum(g["units"] for g in gs)}

    notes = []
    if not cfg.go_live:
        notes.append("No drop time was given, so the checks for instant checkouts and "
                     "release bursts are off. Add --go-live to turn them on.")
    if kept and not any((o.get("client_details") or {}).get("browser_ip") or o.get("browser_ip")
                        for o in kept):
        notes.append("These orders have no IP addresses, so the network, VPN and browser "
                     "checks could not run.")
    if cfg.limited_variants and not total_units:
        notes.append("No order contains the limited items listed in the drop settings, so "
                     "the per-customer limit is not being checked.")
    if len(kept) < len(orders):
        notes.append(f"{len(orders) - len(kept):,} orders outside {hours} hours of the drop "
                     "(or without a date) were left out.")
    return {"go_live": cfg.go_live.isoformat() if cfg.go_live else None,
            "limit": cfg.per_customer_limit, "hold_at": HOLD_AT, "review_at": REVIEW_AT,
            "orders": len(kept), "units": total_units,
            "hold": total("hold"), "review": total("review"),
            "groups": groups, "spot": [group(*x) for x in spot], "notes": notes}
