# devguard: catching reseller order rings after checkout

Bots that get past the storefront still have to ship to real places. Resellers hide one
buyer behind many "jigged" identities: `XKQ 123 Mian Street #4`, `j.o.e.smith+7@gmail.com`,
mailboxes on a private catch-all domain, a new fake name on every order. devguard undoes those
tricks, links the orders that belong to one buyer, and gives each group an explainable risk
score (allow / review / hold) **before the orders ship**. It also reads *how* each checkout
happened (timing, IP block, card type, codes), which catches bot rings that use a fresh,
real-looking identity on every order.

**Motivation.** This started from watching limited drops at YoungLA, a fitness apparel
brand on Shopify, sell out to bots and resellers. devguard isn't affiliated with any brand,
and everything here was built and tested on synthetic data and a development store.

Pure Python standard library, no dependencies (Python 3.10+).

```
devguard/
  signals.py     behavioral signals: go-live timing, proxy subnets, automation UA, card BINs, codes
  asn.py         offline IP -> network (ASN) lookup: datacenter, privacy-relay and proxy networks
  normalize.py   email (gmail dots, +tags), phone, name, address parsing (jig prefix, suffix, unit)
  cluster.py     blocking + fuzzy address match + union-find -> clusters with link reasons
  engine.py      the same clustering, incremental: ~0.06 ms per new order at 100k orders
  score.py       rule-based, explainable cluster risk score -> allow / review / hold
  synth.py       labeled synthetic drop: shoppers, families, neighbours, resellers, bot tactics
  evaluate.py    precision/recall vs. labels, next to a naive exact-match baseline
  webhook.py     Shopify orders/create receiver: HMAC check, engine, sweep, tags (dry run by default)
  shopify.py     Admin GraphQL calls: refill fields 2026-10 payloads dropped, add tags
  replay.py      benchmark: up to ~100k labeled orders, in-process or through the webhook
tests/           unit tests
```

## Quick start

```bash
python3 -m devguard.cli synth                                       # data/orders.json + data/drop.json
python3 -m devguard.cli eval data/orders.json --drop data/drop.json # metrics
python3 -m devguard.cli scan data/orders.json --drop data/drop.json # risky clusters with reasons
python3 -m unittest discover -s tests -t .
```

## What drop bots do, and what devguard checks for

From the public pages of two commercial bots that advertise support for Shopify
athleisure and streetwear drops (read 20 Dec 2026). Neither page describes address or
email jigging, so devguard's identity linking alone would miss operators who use real, distinct
identities. Hence the behavioral signals.

| Bot tactic (from the vendor pages) | What it leaves in the order | devguard signal |
|---|---|---|
| Monitors + "wait-for-monitor" tasks armed before the drop, parked on the password page | Checkouts within seconds of go-live or a restock | `+15` checkout ≤10s after release; `+10` if also guest / brand-new account |
| Hundreds of simultaneous tasks, retried through errors | Many orders in one burst | Proxy-burst linking (below); `+15` 3+ checkouts in 10 min |
| ISP proxies (sold in blocks), residential as backup | Many different buyers from one /24, all at release | **Proxy-burst link**: a /24 with ≥4 buyers within 120s of a release, and ≥80% of its buyers in that window, is treated as one ring; `+20` for it |
| ISP proxies announced from consumer-looking networks | A whole network (ASN) that only buys at release | `+20` burst-concentrated ASN (needs the ASN table) |
| Datacenter proxies / cloud-hosted bots | IP owned by a hosting provider | `+25` datacenter network; `+30` ASN you listed in `proxy_asns` |
| Request-mode / headless checkout | `client_details.user_agent` | `+35` automation user agent |
| 3-D Secure auto-approval for virtual cards (Wise named) | Card BIN from a virtual-card issuer | `+15` BIN in `virtual_card_bins`; `+15` 3+ cards from one BIN in a ring |
| Creator/promo "discount groups" | Same code across linked orders | `+10` shared discount code |
| Per-size monitors, locked size range | Whole ring buys one variant | `+10` one-variant targeting |
| Guest mode; generated accounts | No customer record, or a brand-new one | Part of the instant-checkout signal |

Drop details go in a small JSON file (`--drop` or `DEVGUARD_DROP` for the webhook): go-live
time, restock times, limited variant IDs, virtual-card BINs from your payment processor, and
the per-customer limit. Without it, the timing and BIN signals are off.

Some tactics can only be stopped on the storefront, not after checkout, so they're outside
devguard: hide drop products and their variant IDs until release (defeats pre-armed tasks),
randomize the exact release time, Shopify's bot protection and checkpoint, per-IP rate limits
on checkout, and account-gated early access with account-age rules.

## Same customer, several orders

If every order in a group has the exact same email, name and address, with nothing changed
to hide the link, devguard treats it as one honest customer, not a bot ring:

| Situation | Decision |
|---|---|
| Total limited units within the per-customer limit | allow |
| Identical cart twice within 2 minutes (double-tap, retry) | review: refund the duplicate |
| Over the limit | review: cancel the extra units |
| 3× the limit or more | hold |

Only units of `limited_variants` count toward the limit. Bot-like *behavior* (proxy
networks, instant checkout, headless browser) still adds points as usual. Changing even one
detail, such as a `+tag` on the email or a new spelling of the address, sends the group down
the normal disguise-scoring path instead.

## IP-to-network (ASN) lookup

`asn.py` maps each checkout IP to the network that owns it, from a table loaded into memory
(no API calls at checkout). It uses the five-column format of the free iptoasn.com table
(`ip2asn-combined.tsv.gz`, IPv4 + IPv6; check its license and refresh it weekly). Download
it yourself, then add to the drop config:

```json
"asn_db": "ip2asn-combined.tsv.gz",
"hosting_asns": [],
"proxy_asns": []
```

- **hosting**: names of cloud/datacenter providers, plus anything in `hosting_asns`. Worth
  `+25`, never enough to hold alone, because real shoppers use commercial VPNs that exit
  from datacenters.
- **relay**: Akamai, Cloudflare, Fastly and Apple are never treated as suspicious, and their
  addresses never link orders. iCloud Private Relay and Cloudflare WARP send ordinary
  iPhone/Safari shoppers out through them.
- **proxy**: only ASNs you list in `proxy_asns`. ISP-proxy providers look like normal
  broadband companies, so instead devguard finds them by timing: a network whose buyers show up
  almost only in the burst after release.

`python3 -m devguard.cli synth` writes a synthetic table (`data/ip2asn-synth.tsv`, private-use ASNs
64512–65534) to match the synthetic orders.

## Results on synthetic data (seed 7)

3,824 orders: 3,000 regular shoppers (3% on iCloud Private Relay, 1% on a datacenter VPN),
150 two-person households, 60 apartment buildings, 3 university networks, 15 identity-jigging
resellers, and 5 fresh-identity rings (75% ISP proxies or datacenter proxies, the rest
random residential IPs).

| method | flagged | precision | recall |
|---|---|---|---|
| naive exact-match dedupe | 209 | 0.28 | 0.18 |
| devguard, no drop config | 226 | 1.00 | 0.72 |
| devguard, drop config, no ASN table | 289 | 0.997 | 0.91 |
| devguard, drop config + ASN table: hold | 296 | 0.997 | 0.93 |
| devguard, drop config + ASN table: hold + review | 321 | 0.95 | 0.97 |

By actor (full setup): all 227 reseller orders held; fresh-identity rings 68 held, 11 review,
10 missed (orders sent through random residential proxies). One real shopper held: a
synthetic email collision with a ring order. 14 household orders sent to review. Over seeds
1–5 and 7, hold precision is 0.997–1.00 and recall 0.90–0.95.

The ASN table adds only 0–2 points of recall here. The burst-concentration test (a block or
network that is busy at release and quiet the rest of the drop) does most of the work, and it
is also what stops VPN exits, campus networks and Private Relay from being linked. Before
that test, Private Relay users caused 14 false holds in seed 7. On real traffic the hosting
and `proxy_asns` signals may matter more, since real bots use real datacenter providers.

**Don't oversell this.** The generator and the detector were written by the same person, so
the detector knows every trick the generator uses. These numbers show the pipeline works,
not that it works on real orders. The useful next step is making the data harder (see below).

## Hooking it to a store

Use a **Shopify development store you own**: never test against a live store you don't run.

1. In the store admin, **Settings → Notifications → Webhooks → Create webhook**: event
   **Order creation**, format **JSON**, API version **2026-10**, URL = your tunnel.
   The key shown under the webhook list is `SHOPIFY_WEBHOOK_SECRET`.
2. Run `SHOPIFY_WEBHOOK_SECRET=... python3 -m devguard.webhook` and expose it
   (`cloudflared tunnel --url http://localhost:8080`).
3. Optional, for tagging and full signals: create an app (Dev Dashboard) with
   `read_orders` and `write_orders`, install it on the store, and set `SHOPIFY_SHOP`
   (`your-store.myshopify.com`) and `SHOPIFY_ADMIN_TOKEN`. devguard then adds
   `devguard-hold` / `devguard-review` tags; a Shopify Flow on that tag can hold fulfillment.
   Dev Dashboard tokens expire after 24h.

### API version 2026-10

`SHOPIFY_API_VERSION` defaults to `2026-10`; keep it equal to the webhook's version.
Two fields devguard uses are no longer in the order payload at that version:

| Field | Gone since | What devguard does |
|---|---|---|
| `payment_details.credit_card_bin` / `credit_card_number` | 2023-04 (moved to transactions) | reads `bin` + `number` from `order.transactions.paymentDetails` (successful/pending card transactions) |
| `customer.orders_count` | 2025-01 | reads `customer.numberOfOrders` (minus this order) |

The GraphQL lookup in `shopify.py` only runs when the token is set and the payload is
missing them. Without a token, the card signals (virtual BIN, many cards from one BIN)
score 0 and "no account history" falls back to account age; everything else is unchanged.
Shopify may leave test orders out of `numberOfOrders`, so on a dev store everyone looks
like a first-time buyer.

## Benchmarking at scale (replay)

`eval` scores a finished drop all at once. `replay` feeds labeled orders through the same
incremental engine the webhook uses, one at a time in time order, so you see what was
decided when each order arrived, what it ended up as, and how long each order took.

```bash
python3 -m devguard.replay prepare --size xl     # small ~0.9k, full ~4.5k, large ~22k, xl ~110k
python3 -m devguard.replay run                   # in-process, no server: xl takes ~10 s

# or through the real webhook over HTTP (no SHOPIFY_ADMIN_TOKEN: these orders aren't in Shopify)
DEVGUARD_DROP=data/replay/drop.json DEVGUARD_DB=data/replay/orders.db \
  SHOPIFY_WEBHOOK_SECRET=... python3 -m devguard.webhook --port 8080 --quiet
SHOPIFY_WEBHOOK_SECRET=... python3 -m devguard.replay send --workers 8
```

`--scale 3` picks any size in between (1 = full). `prepare` shifts the drop so it ended a
minute ago (the webhook only clusters the last 48h) and keeps every gap intact. `send`
only talks to localhost, strips the `_truth` labels, signs each order the way Shopify
does, and keeps several requests in flight to mimic the burst after a release.

### Bot tactics in the simulator

Every size includes rings built from the tactics on the bot vendor pages, one evasion
flag at a time (`synth.TACTICS`). These are order records, not a bot: nothing here
loads a storefront or checks out, so it can't be pointed at anyone's store.

| profile | what the ring does |
|---|---|
| `naive` | datacenter proxies, headless/request-mode checkout, instant, virtual cards, guest |
| `ispproxy` | ISP proxy blocks, instant tasks (same as the default `ring` actors) |
| `farm` | as `ispproxy`, but aged / warmed-up accounts instead of guest checkout |
| `resi` | a fresh residential IP per task, so no /24 or network looks crowded |
| `stagger` | task delays spread checkouts 2.5–25 min past the release |
| `clean` | distinct normal cards, a real browser, no creator code, sizes spread out |
| `stealth` | all of the above at once |
| `stealthjig` | `stealth`, but every order ships to one jigged warehouse address |

### Results, xl (seed 7: 106,616 orders, 18,987 bot)

| | flagged | precision | recall |
|---|---|---|---|
| at arrival: hold | 14,844 | 0.991 | 0.774 |
| at arrival: hold + review | 18,804 | 0.902 | 0.893 |
| eventually: hold | 14,928 | 0.998 | 0.785 |
| eventually: hold + review | 16,921 | 0.973 | 0.867 |

32 honest orders held out of 87,629. In-process: 11,500 orders/s, median 0.06 ms per
order, worst 426 ms (when a busy network flips in or out of "proxy burst" and every
group on it is re-scored). Over HTTP at `large` (21,158 orders, 8 in flight): 1,700
orders/s, median 3.8 ms round trip, and the final verdicts equal the in-process run.

| actor | orders | held | review | allowed |
|---|---|---|---|---|
| naive | 1,205 | 1,205 | 0 | 0 |
| ispproxy | 1,295 | 1,290 | 4 | 1 |
| farm | 1,178 | 1,163 | 12 | 3 |
| clean | 1,228 | 1,210 | 14 | 4 |
| reseller | 6,271 | 6,269 | 2 | 0 |
| stealthjig | 1,287 | 1,287 | 0 | 0 |
| ring | 3,014 | 2,242 | 401 | 371 |
| stagger | 1,123 | 122 | 618 | 383 |
| resi | 1,171 | 107 | 524 | 540 |
| stealth | 1,215 | 1 | 0 | 1,214 |
| legit | 75,000 | 8 | 32 | 74,960 |
| house | 7,500 | 20 | 382 | 7,098 |

What this says:

- **One evasion isn't enough** against stacked signals: aged accounts, clean cards and
  real browsers each remove one signal, and the rest still add up to a hold.
- **Timing and proxy shape are the load-bearing signals for identity-less rings.**
  Staggered tasks or rotating residential IPs drop most of them to review or allow.
- **A careful operator with distinct real identities is invisible after checkout**
  (`stealth`). Only storefront measures reach them: hidden drop products and variant
  IDs, randomized release, Shopify's bot protection, account-gated early access, and
  per-customer limits on real account history. Shipping to one place still gives them
  away (`stealthjig`), which is the case devguard was built for.
- At scale the generator needed a wider space of fake email addresses; with the
  original one, unrelated fake people started sharing an inbox and got linked.

## The sweep: verdicts that change after the fact

A verdict depends on the other orders, so it can change after an order was tagged:

- **A reseller's first order looks clean** until a second one links to it. Without a
  sweep only the arriving order got tagged (at-arrival recall 0.82).
- **A network can look like a proxy burst early in a drop** and stop looking like one as
  ordinary buyers from it arrive later. Without a sweep, 2 household orders stayed held.

So on every new order the webhook asks the engine which groups that order touched
(its own, plus every group on a network that just turned hot or cold, or on a domain
that just became catch-all), re-scores them, and compares the result with what each
order is tagged with (`decision`/`score` columns in the SQLite
store). Only orders whose decision changed are touched: old `devguard-*` tags removed
(`tagsRemove`), new ones added (`tagsAdd`). A failed tag call leaves the stored decision
alone, so the next sweep retries. Re-delivered webhooks don't reset anything.

The engine lives in memory; it is rebuilt from SQLite at startup and about once an hour
as orders age out of the 48h window. `python3 -m devguard.webhook --sweep` re-scores
every group once without a new order, e.g. after you edit
the drop config or before you start fulfilling.

Clearing a tag doesn't undo anything a person or Flow already did because of it (a
cancelled order stays cancelled). Have the Flow *hold* fulfillment, not cancel.

## Next steps, roughly in order of value

- **Harder synthetic data**: resellers that change house numbers (`123` vs `123-A`), use
  several real drop addresses, use forwarding services (many unrelated buyers share one
  warehouse address: needs an allow-list), and international addresses.
- **More signals**: billing vs. shipping mismatch, Apple's published Private Relay egress
  list (more exact than matching ASN names), a real card fingerprint from the payment processor (BIN + last 4 alone collides
  between unrelated buyers, so devguard doesn't link on it).
- **Real parsing**: swap `parse_address` for libpostal and `normalize_phone` for `phonenumbers`.
- **Learned scoring**: once there are labeled outcomes (chargebacks, confirmed resellers),
  train a model on the same features and compare it to the rules.
- **Review UI**: a small page listing held clusters with their reasons and approve/cancel buttons.
