"""Fill a Shopify *development store* with labeled fake orders, then grade devguard on them.

    python3 -m devguard.seed plan --count 50                                # show, send nothing
    python3 -m devguard.seed send --shop your-store.myshopify.com --count 50
    python3 -m devguard.seed check orders_export_1.csv                      # after Orders > Export

Shopify lets a development store create 5 orders a minute, so 50 orders take about 10
minutes. Stopping is fine: run the same command again and it carries on.

Needs an app from your Dev Dashboard, installed on the store, with the write_orders scope.
It uses SHOPIFY_ADMIN_TOKEN if set, otherwise asks for the app's client ID and secret and
trades them for a 24-hour token. Neither is saved. Refuses stores that aren't development
stores. No emails are sent, and every order is tagged devguard-seed.

Shopify stamps orders with the moment they are created and the API can't set an IP or
browser, so this tests identity linking (addresses and emails), not release timing,
proxies or VPNs. Use replay.py for those.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

from . import shopify, synth
from .evaluate import prf
from .report import build, load_orders
from .signals import DropConfig

STATE = "data/seed/orders.json"   # which Shopify order is which fake buyer
GAP = 12.5                        # seconds between orders: just under 5 a minute
PER_RESELLER = 8
TAG = "devguard-seed"
SHOP = re.compile(r"[a-z0-9][a-z0-9-]*\.myshopify\.com")

PLAN_QUERY = "{ shop { name currencyCode plan { partnerDevelopment publicDisplayName } } }"
CREATE = """
mutation devguardSeed($order: OrderCreateOrderInput!, $options: OrderCreateOptionsInput) {
  orderCreate(order: $order, options: $options) {
    order { id name }
    userErrors { field message }
  }
}
"""


def plan(count: int, seed: int = 7) -> list[dict]:
    """`count` synthetic orders, about a quarter from resellers in disguise. Same seed and
    count, same list, which is what lets an interrupted run carry on."""
    orders, _, _ = synth.generate(seed=seed, legit=count, households=max(1, count // 15),
                                  buildings=max(1, count // 30), campuses=0, rings=0,
                                  resellers=max(2, count // 16))
    by_actor = defaultdict(list)
    for o in orders:
        by_actor[(o["_truth"]["is_bot"], o["_truth"]["actor"])].append(o)
    bots = [o for (bot, _), os_ in by_actor.items() if bot for o in os_[:PER_RESELLER]]
    bots = bots[:round(count * 0.25)]
    keep = {id(o) for o in bots}
    legit = [o for o in orders if not o["_truth"]["is_bot"]][:count - len(bots)]
    keep |= {id(o) for o in legit}
    return [o for o in orders if id(o) in keep]


def to_input(o: dict, currency: str = "USD") -> dict:
    """An order in Shopify's OrderCreateOrderInput shape."""
    s = o["shipping_address"]
    addr = {"firstName": s.get("first_name"), "lastName": s.get("last_name"),
            "address1": s.get("address1"), "address2": s.get("address2"), "city": s.get("city"),
            "provinceCode": s.get("province_code"), "zip": s.get("zip"),
            "countryCode": s.get("country_code") or "US"}
    # No phone: the made-up numbers aren't valid ones, and Shopify checks them.
    out = {"email": o["email"], "currency": currency, "financialStatus": "PAID", "tags": [TAG],
           "shippingAddress": {k: v for k, v in addr.items() if v},
           "lineItems": [{"title": li["sku"], "sku": li["sku"], "quantity": li["quantity"],
                          "requiresShipping": True,
                          "priceSet": {"shopMoney": {"amount": "30.00", "currencyCode": currency}}}
                         for li in o["line_items"]]}
    return out


def fetch_token(shop: str, client_id: str, secret: str) -> str:
    req = urllib.request.Request(
        f"https://{shop}/admin/oauth/access_token",
        data=urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client_id,
                                     "client_secret": secret}).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())["access_token"]
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"Shopify refused the client ID and secret (HTTP {e.code}). Check that the app is "
            "installed on this store and that both belong to the same Dev Dashboard organization"
        ) from None
    except (ValueError, KeyError):
        raise RuntimeError("Shopify's answer held no access token; check the store address") from None


def check_dev_store() -> dict:
    shop = shopify.graphql(PLAN_QUERY, {})["shop"]
    p = shop.get("plan") or {}
    name = p.get("publicDisplayName") or "unknown"
    if not p.get("partnerDevelopment") and name != "Development":
        raise RuntimeError(f"{shop['name']} is not a development store (plan: {name}). "
                           "Refusing to add fake orders to it")
    return shop


def load_state(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(state, f, indent=1)
    os.replace(path + ".tmp", path)


def create(order_input: dict, sleep=time.sleep) -> dict:
    """Create one order, waiting out the rate limit if Shopify says so."""
    for attempt in range(4):
        try:
            data = shopify.graphql(CREATE, {"order": order_input, "options": {
                "sendReceipt": False, "sendFulfillmentReceipt": False}})
            res = data.get("orderCreate") or {}
            errs = "; ".join(e["message"] for e in res.get("userErrors") or [])
            if res.get("order") and not errs:
                return res["order"]
        except RuntimeError as e:  # top-level GraphQL errors
            errs = str(e)
        if attempt < 3 and re.search(r"throttl|too many|limit|per minute", errs, re.I):
            print("  Shopify's limit reached, waiting a minute", flush=True)
            sleep(60)
            continue
        raise RuntimeError(errs or "Shopify returned no order")
    raise AssertionError


def send(shop: str, count: int, seed: int, state_path: str = STATE, sleep=time.sleep) -> int:
    info = check_dev_store()
    state = load_state(state_path)
    run = {"shop": shop, "count": count, "seed": seed}
    if state and {k: state.get(k) for k in run} != run:
        raise RuntimeError(
            f"{state_path} is from another run (--shop {state.get('shop')} --count "
            f"{state.get('count')} --seed {state.get('seed')}). Repeat that one, or pass a "
            "different --state file")
    state = state or {**run, "orders": {}}
    todo = [(i, o) for i, o in enumerate(plan(count, seed)) if str(i) not in state["orders"]]
    print(f"{info['name']}: {len(todo)} orders to create, about "
          f"{max(1, round(len(todo) * GAP / 60))} min. Ctrl+C stops; run again to carry on.", flush=True)
    for k, (i, o) in enumerate(todo):
        if k:
            sleep(GAP)
        made = create(to_input(o, info.get("currencyCode") or "USD"), sleep)
        state["orders"][str(i)] = {"id": made["id"].rsplit("/", 1)[-1], "name": made["name"],
                                   "is_bot": o["_truth"]["is_bot"], "actor": o["_truth"]["actor"]}
        save_state(state_path, state)
        print(f"  {len(state['orders'])}/{count}  {made['name']}", flush=True)
    print("Done. In Shopify: Orders > Export, then: python3 -m devguard.seed check <file.csv>")
    return 0


def check(path: str, state_path: str = STATE) -> str:
    known = {o["name"]: o for o in load_state(state_path).get("orders", {}).values()}
    if not known:
        raise RuntimeError(f"no seeded orders in {state_path}; run `send` first")
    orders = [o for o in load_orders(path) if str(o.get("name")) in known]
    if not orders:
        raise RuntimeError("none of the seeded orders are in that file")
    r = build(orders, DropConfig())
    if not r["orders"]:
        raise RuntimeError("the seeded orders in that file have no readable dates")
    bots = {n for n in (o["name"] for o in orders) if known[n]["is_bot"]}
    lines = [f"{len(orders)} of {len(known)} seeded orders found, {len(bots)} from resellers"]
    if r["orders"] < len(orders):
        lines.append(f"{len(orders) - r['orders']} fell outside the last 48 hours of the file")
    for title, kinds in (("hold", ("hold",)), ("hold or review", ("hold", "review"))):
        hit = {o["number"] for g in r["groups"] if g["decision"] in kinds for o in g["orders"]}
        p, rec, _ = prf(hit, bots)
        lines.append(f"{title:<15} {len(hit):>4} flagged   {p:.0%} were resellers   "
                     f"{rec:.0%} of reseller orders caught")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devguard.seed", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "send"):
        p = sub.add_parser(name)
        p.add_argument("--count", type=int, default=50)
        p.add_argument("--seed", type=int, default=7)
        if name == "send":
            p.add_argument("--shop", default=os.environ.get("SHOPIFY_SHOP"))
            p.add_argument("--state", default=STATE)
    c = sub.add_parser("check")
    c.add_argument("path")
    c.add_argument("--state", default=STATE)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "check":
            print(check(a.path, a.state))
            return 0
        if a.count < 4:
            ap.error("--count must be at least 4")
        if a.cmd == "plan":
            orders = plan(a.count, a.seed)
            for o in orders:
                s = o["shipping_address"]
                who = "RESELLER" if o["_truth"]["is_bot"] else "customer"
                print(f"{who}  {s['first_name']} {s['last_name']}, {o['email']}, "
                      f"{s['address1']} {s['address2']}, {s['city']} {s['zip']}")
            print(f"{len(orders)} orders, {sum(o['_truth']['is_bot'] for o in orders)} from "
                  "resellers. Nothing was sent.")
            return 0
        shop = (a.shop or "").lower().removeprefix("https://").rstrip("/")
        if not SHOP.fullmatch(shop):
            ap.error("--shop must look like your-store.myshopify.com")
        os.environ["SHOPIFY_SHOP"] = shop
        if not os.environ.get("SHOPIFY_ADMIN_TOKEN"):
            cid = input("App client ID: ").strip()
            os.environ["SHOPIFY_ADMIN_TOKEN"] = fetch_token(
                shop, cid, getpass.getpass("App client secret (hidden): ").strip())
        shopify.TIMEOUT = 30
        return send(shop, a.count, a.seed, a.state)
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to carry on.")
        return 130
    except (RuntimeError, ValueError, OSError) as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
