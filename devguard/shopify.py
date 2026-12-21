"""Talking to the Shopify Admin GraphQL API (stdlib only).

Webhook payloads follow the API version chosen on the webhook. Since 2023-04 the order
payload has no `payment_details` (card data moved to transactions), and since 2025-01 the
embedded customer has no `orders_count`. `enrich()` fetches both back over GraphQL and
writes them into the order in the shape the rest of devguard already reads, so the card
and account-history signals keep working on 2026-10.

Needs SHOPIFY_SHOP (e.g. my-store.myshopify.com) and SHOPIFY_ADMIN_TOKEN, with the
read_orders scope (enrich) and write_orders scope (tag). Without them every call here
is a no-op, and devguard scores the order on what the webhook carried.
"""

from __future__ import annotations

import json
import os
import urllib.request

API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-10")
TIMEOUT = float(os.environ.get("SHOPIFY_TIMEOUT", "4"))  # Shopify retries webhooks after 5s

ENRICH_QUERY = """
query devguardEnrich($id: ID!) {
  order(id: $id) {
    clientIp
    customer { numberOfOrders createdAt }
    transactions(first: 10) {
      kind
      status
      paymentDetails { ... on CardPaymentDetails { bin number company } }
    }
  }
}
"""

TAG_MUTATION = """
mutation tagsAdd($id: ID!, $tags: [String!]!) {
  tagsAdd(id: $id, tags: $tags) { userErrors { message } }
}
"""

UNTAG_MUTATION = """
mutation tagsRemove($id: ID!, $tags: [String!]!) {
  tagsRemove(id: $id, tags: $tags) { userErrors { message } }
}
"""


def credentials() -> tuple[str, str] | None:
    shop, token = os.environ.get("SHOPIFY_SHOP"), os.environ.get("SHOPIFY_ADMIN_TOKEN")
    return (shop, token) if shop and token else None


def graphql(query: str, variables: dict) -> dict:
    shop, token = credentials()
    req = urllib.request.Request(
        f"https://{shop}/admin/api/{API_VERSION}/graphql.json",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json", "X-Shopify-Access-Token": token},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        out = json.loads(r.read())
    if out.get("errors"):
        raise RuntimeError(f"GraphQL errors: {out['errors']}")
    return out.get("data") or {}


def needs_enrichment(order: dict) -> bool:
    pay = order.get("payment_details") or {}
    cust = order.get("customer") or {}
    no_card = not (pay.get("credit_card_bin") or pay.get("bin"))
    no_count = bool(cust.get("id")) and "orders_count" not in cust
    return no_card or no_count


def apply_enrichment(order: dict, data: dict) -> dict:
    """Write the GraphQL answer into the order in the old webhook shape. Pure: no I/O."""
    o = (data or {}).get("order") or {}
    for t in o.get("transactions") or []:
        pd = t.get("paymentDetails") or {}
        if pd.get("bin") and t.get("status") in (None, "SUCCESS", "PENDING"):
            order["payment_details"] = {
                "credit_card_bin": pd["bin"],
                "credit_card_number": pd.get("number") or "",
                "credit_card_company": pd.get("company") or "",
            }
            break
    cust = order.get("customer")
    oc = o.get("customer") or {}
    if cust and cust.get("id") and oc.get("numberOfOrders") is not None:
        # numberOfOrders already counts the order being scored; orders_count in old
        # payloads meant "orders before this one" for our purposes.
        cust["orders_count"] = max(int(oc["numberOfOrders"]) - 1, 0)
        cust.setdefault("created_at", oc.get("createdAt"))
    cd = order.setdefault("client_details", {})
    if not cd.get("browser_ip") and o.get("clientIp"):
        cd["browser_ip"] = o["clientIp"]
    return order


def enrich(order: dict) -> dict:
    if not credentials() or not needs_enrichment(order):
        return order
    try:
        data = graphql(ENRICH_QUERY, {"id": f"gid://shopify/Order/{order['id']}"})
    except Exception as e:  # never lose the order because the lookup failed
        print(f"  (enrich skipped for {order.get('id')}: {e})")
        return order
    return apply_enrichment(order, data)


def _mutate(query: str, field: str, order_id: str, tags: list[str]) -> None:
    data = graphql(query, {"id": f"gid://shopify/Order/{order_id}", "tags": tags})
    errs = ((data.get(field) or {}).get("userErrors")) or []
    if errs:
        raise RuntimeError(f"{field} {order_id}: {errs}")


def retag(order_id: str, remove: list[str], add: list[str]) -> None:
    """Swap devguard tags on an order: drop the old verdict's tags, add the new ones."""
    if not (remove or add):
        return
    if not credentials():
        print(f"  (dry run) order {order_id}: remove {remove or '-'}, add {add or '-'}")
        return
    if remove:
        _mutate(UNTAG_MUTATION, "tagsRemove", order_id, remove)
    if add:
        _mutate(TAG_MUTATION, "tagsAdd", order_id, add)
    print(f"  retagged {order_id}: -{remove} +{add}")


def tag_order(order_id: str, tags: list[str]) -> None:
    retag(order_id, [], tags)
