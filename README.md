# devguard: catching reseller order rings after checkout

Bots that get past the storefront still have to ship to real places. Resellers hide one
buyer behind many "jigged" identities: `XKQ 123 Mian Street #4`, `j.o.e.smith+7@gmail.com`,
mailboxes on a private catch-all domain, a new fake name on every order. devguard undoes those
tricks, links the orders that belong to one buyer, and gives each group an explainable risk
score (allow / review / hold) **before the orders ship**. It also reads *how* each checkout
happened (timing, IP block, card type, codes), which catches bot rings that use a fresh,
real-looking identity on every order.

**Motivation.** This started from watching limited drops at YoungLA sell out to bots and resellers. devguard isn't affiliated with any brand,
and everything here was built and tested on synthetic data and a development store.

Pure Python standard library, no dependencies (Python 3.10+).

```
devguard/
  signals.py     behavioral signals: go-live timing, proxy subnets, automation UA, card BINs, codes
  asn.py         offline IP -> network (ASN) lookup: datacenter, privacy-relay and proxy networks
  netlists.py    downloads real VPN, Tor, datacenter and Private Relay address lists
  normalize.py   email (gmail dots, +tags), phone, name, address parsing (jig prefix, suffix, unit)
  cluster.py     blocking + fuzzy address match + union-find -> clusters with link reasons
  engine.py      the same clustering, incremental: ~0.07 ms per new order at 146k orders
  score.py       rule-based, explainable cluster risk score -> allow / review / hold
  synth.py       labeled synthetic drop: shoppers, families, neighbours, resellers, bot tactics
  evaluate.py    precision/recall vs. labels, next to a naive exact-match baseline
  webhook.py     Shopify orders/create receiver: HMAC check, engine, sweep, tags (dry run by default)
  shopify.py     Admin GraphQL calls: refill fields 2026-10 payloads dropped, add tags
  replay.py      benchmark: up to ~100k labeled orders, in-process or through the webhook
  learn.py       hand-set points vs. weights learned from a public fraud dataset
  seed.py        fill a development store with labeled fake orders, then grade devguard on them
  report.py      load a past drop (JSON, Shopify CSV export, webhook database) into a report
  review.py      local review page: groups, reasons, Hold / Approve, decisions export
tests/           unit tests
```

## Quick start

```bash
python3 -m devguard.cli synth                                       # data/orders.json + data/drop.json
python3 -m devguard.cli eval data/orders.json --drop data/drop.json # metrics
python3 -m devguard.cli scan data/orders.json --drop data/drop.json # risky clusters with reasons
python3 -m unittest discover -s tests -t .
```

## Review a drop

```bash
python3 -m devguard.review data/orders.json --drop data/drop.json   # the synthetic drop
python3 -m devguard.review orders_export.csv --go-live 2026-11-28T12:00:00-05:00
```

Then open http://127.0.0.1:8090. Each suspicious group shows why it was flagged and its
orders; Hold or Approve the whole group or single orders. It is **report only**: decisions are
saved next to the orders file (`*.reviews.db`) and nothing is sent to Shopify.

- **Spot check** lists 20 random groups devguard would allow. Labelling some of them is the only
  way to learn what it misses.
- **Export decisions** gives a CSV of devguard's suggestion next to yours: labels for tuning the
  points. It leaves out names, full emails and street addresses, but reasons can quote a private
  email domain or an IP range.
- **Orders within 48 hours of the drop** are compared (`--hours` changes it).
- **Shopify's CSV export** (Orders > Export) works, but has no IP, browser, card or account data. On the
  synthetic drop, holds from a CSV in Shopify's column layout keep precision 1.000 but recall
  falls from 0.978 to 0.585. Resellers who reuse an identity are found; bot rings that don't are not.
- The page only answers on your own computer and refuses requests from other websites.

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
| Datacenter proxies / cloud-hosted bots | IP owned by a hosting provider | `+25` cloud/datacenter network (`+15` if VPNs commonly rent from it); `+30` ASN you listed in `proxy_asns` |
| Request-mode / headless checkout | `client_details.user_agent` | `+35` automation user agent |
| 3-D Secure auto-approval for virtual cards (Wise named) | Card BIN from a virtual-card issuer | `+15` BIN in `virtual_card_bins`; `+15` 3+ cards from one BIN in a ring |
| Creator/promo "discount groups" | Same code across linked orders | `+10` shared discount code |
| Per-size monitors, locked size range | Whole ring buys one variant | `+10` one-variant targeting |
| Guest mode; generated accounts | No customer record, or a brand-new one | Part of the instant-checkout signal |
| Consumer VPN to mask the IP | IP on a VPN provider's network, often registered abroad | `+15` address on a VPN list, a VPN company's network, or your `vpn_asns`; `+20` Tor |
| VPN / proxy provider shared with real users | A network with normal traffic all day whose buyers still crowd the release | `+15` **over-represented at release**: ≥4 release buyers and ≥4× the normal release share (`expected_burst_share`, default 10%). Only counted against orders that came in the release burst themselves |
| Rotating residential proxies, one bot profile | A new home IP per task, same user agent + window size + language | **Device-burst link**: a browser fingerprint shared by ≥4 buyers at release and ≥80% of its buyers there links them; `+20` |
| Account farms (accounts made by script, then aged) | Old accounts created minutes apart | **Account-batch link**: ≥4 release buyers whose accounts were made in the same 10-minute slot (accounts older than 72h); `+20` |
| Direct cart links (skip the product page, ATC by variant ID) | `landing_site` is `/cart/<variant>:<qty>` | `+10` when at least half of a group's checkouts started there |
| Antidetect browsers, CAPTCHA solvers, queue bypass | Nothing in the order (fingerprints are randomized, the CAPTCHA was solved) | Storefront only (below) |

Drop details go in a small JSON file (`--drop` or `DEVGUARD_DROP` for the webhook): go-live
time, restock times, limited variant IDs, virtual-card BINs from your payment processor, the
per-customer limit, and optionally `vpn_asns` / `proxy_asns` / `hosting_asns` and
`expected_burst_share`. Without it, the timing and BIN signals are off.

The fingerprint and landing-page signals read `client_details.browser_width`,
`browser_height` and `accept_language` and the order's `landing_site`. If your API version's
payload doesn't carry them, those signals simply stay off.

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

## VPN, proxy and network lookup

```bash
python3 -m devguard.netlists update          # about 50 MB of public lists into data/net; repeat weekly
python3 -m devguard.netlists lookup 1.2.3.4  # what devguard thinks of an address
python3 -m devguard.netlists coverage        # how many known VPN servers it recognizes
```

The webhook uses `data/net` by itself when the drop config names no table; otherwise set
`"asn_db": "net"` (relative to the config file). Lookups happen in memory: no checkout IP
leaves your computer. Restart the webhook after updating.

| Source | Used for |
|---|---|
| [iptoasn.com](https://iptoasn.com/) | who owns each address, IPv4 and IPv6 |
| [X4BNet lists_vpn](https://github.com/X4BNet/lists_vpn) | networks of VPN companies and datacenters |
| NordVPN, Mullvad, Private Internet Access server lists | exact servers, shown by name |
| Tor Project exit list | Tor |
| Apple's Private Relay list | iPhone/Safari shoppers to leave alone |

**How many VPNs it recognizes** (25 Dec 2026). Each provider's own list was taken away first, to
stand in for VPNs that publish none:

| Provider | /24 blocks | seen as VPN | seen as datacenter | missed |
|---|---|---|---|---|
| NordVPN | 735 | 73.5% | 25.2% | 1.4% |
| Mullvad | 269 | 41.3% | 39.8% | 19.0% |
| Private Internet Access | 195 | 36.4% | 60.0% | 3.6% |

These are the servers people connect to; where traffic leaves can differ. Of 4,000 random
IPv4 addresses from each of 18 big home and mobile providers, none was called a VPN; the only ones
called datacenter were 1.6% at one Charter network and 0.05% at CenturyLink.

**A VPN alone never flags anyone.** Many real shoppers use one. With 5-30% of simulated honest
shoppers moved to real VPN addresses, 0.04-1.0% of them were held and about 6-8% sent to review.

**What it can't see:** residential VPNs and proxies, which borrow real home connections; a
brand-new VPN server; a private VPN on an ordinary business line. No list solves these.
devguard relies on behavior there: crowding at release, a reused browser, linked identities.

- **vpn**: `+15`. The IP's country is ignored for VPNs, Tor and datacenters, since those are
  often registered abroad whoever uses them. On other networks a mismatch is `+10`.
- **hosting**: `+25` for cloud and datacenter owners (or `hosting_asns`), `+15` when it is a host
  VPNs commonly rent from or is known only from the datacenter list.
- **relay**: Akamai, Cloudflare, Fastly and Apple are never treated as suspicious, and their
  addresses never link orders. iCloud Private Relay and Cloudflare WARP send ordinary
  iPhone/Safari shoppers out through them.
- **proxy**: only ASNs you list in `proxy_asns`. ISP-proxy providers look like normal
  broadband companies, so instead devguard finds them by timing: a network whose buyers show up
  almost only in the burst after release.

`python3 -m devguard.cli synth` writes a synthetic table (`data/ip2asn-synth.tsv`, private-use ASNs
64512–65534) to match the synthetic orders.

## Results on synthetic data (seed 7)

3,824 orders: 3,000 regular shoppers (3% on iCloud Private Relay, 1% on a consumer VPN),
150 two-person households, 60 apartment buildings, 3 university networks, 15 identity-jigging
resellers, and 5 fresh-identity rings (75% ISP proxies or datacenter proxies, the rest
random residential IPs; 60% of bot operators reuse one or two browser profiles, the rest
randomize them).

| method | flagged | precision | recall |
|---|---|---|---|
| naive exact-match dedupe | 209 | 0.28 | 0.18 |
| devguard, no drop config | 226 | 1.00 | 0.72 |
| devguard, drop config, no ASN table | 306 | 0.997 | 0.97 |
| devguard, drop config + ASN table: hold | 310 | 0.997 | 0.98 |
| devguard, drop config + ASN table: hold + review | 335 | 0.94 | 0.99 |

By actor (full setup): all 227 reseller orders held; fresh-identity rings 82 held, 5 review,
2 missed. One real shopper held: a synthetic email collision with a ring order. 18 household
orders sent to review. Over seeds 1–5 and 7, hold precision is 0.997–1.00 and recall
0.95–0.997. (Before the browser-fingerprint link, ring recall was 0.93: rings on random
residential IPs had nothing linking their orders.)

The burst-concentration test (a block, network, browser profile or account batch that is
busy at release and quiet the rest of the drop) does most of the work, and it is also what
stops VPN exits, campus networks, Private Relay and popular phones from being linked.

**Don't oversell this.** The generator and the detector were written by the same person, so
the detector knows every trick the generator uses. These numbers show the pipeline works,
not that it works on real orders. The useful next step is making the data harder (see below).

## Hand-set points vs. learned weights (public data)

`python3 -m devguard.learn` fits a logistic regression on the
[Fraud E-commerce](https://www.kaggle.com/datasets/vbinh002/fraud-ecommerce) dataset
(151,112 purchases, 9.4% fraud) and compares it with devguard's points on the same signals.
Put `Fraud_Data.csv` in `data/external/` (ignored by git). It compares a mapping of a few
signals, not devguard itself: the data has no release time, address, email, card, user agent
or network owner, and its label is payment fraud, not "bot at a drop".

| test | devguard points (ROC AUC / avg precision) | learned weights | random |
|---|---|---|---|
| A. unseen device/IP groups | 0.771 / 0.584 | 0.809 / 0.638 | 0.5 / 0.096 |
| B. train Jan-May, test Jun-Dec | 0.500 / 0.045 | 0.614 / 0.096 | 0.5 / 0.045 |
| C. as A, minus purchases within 10 s of signup | 0.500 / 0.046 | 0.583 / 0.080 | 0.5 / 0.046 |

- **Test A looks good because of one pattern.** 7,600 frauds (54%) were bought exactly one
  second after signup, all in January 2015, nearly all in device rings. After the sweep
  devguard's points hold 99.8% of them, at 99.7% precision.
- **On the other 46% of the fraud, devguard's points do no better than guessing**, and the
  learned model does only a little better.
- **The data can't say whether +20 or +15 is right.** The four ring signals fire together on
  the same rows, so their separate weights aren't identifiable. No points were changed.
- The one clue that held up over time is a device id seen before (about 23% fraud from
  May on, against 3-4%). It doesn't carry over: this data has a true device id, while
  devguard's fingerprint (user agent, window size, language) is shared by thousands of real phones.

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

### Fill the store with test orders

```bash
python3 -m devguard.seed plan --count 50                                 # preview, sends nothing
python3 -m devguard.seed send --shop your-store.myshopify.com --count 50 # asks for the app's client ID and secret
python3 -m devguard.seed check orders_export_1.csv                       # after Orders > Export
```

Shopify allows 5 new orders a minute on a development store, so 50 take about 10 minutes; an
interrupted run carries on where it stopped. About a quarter come from resellers in disguise.
It refuses stores that aren't development stores and sends no emails. Orders are tagged
`devguard-seed`; don't fulfill them, since that can email the made-up addresses. Shopify's API
can't set an IP, browser or creation time, so this tests identity linking only.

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
python3 -m devguard.replay prepare --size xl     # small ~1.4k, full ~5.8k, large ~29k, xl ~146k
python3 -m devguard.replay run                   # in-process, no server: xl takes ~40 s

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
loads a storefront or checks out, so it can't be pointed at anyone's store. Every size
also includes a day of ordinary orders before the drop, as a live store's 48h window would.
Without them every common phone looks "busy only at release" in the first seconds.

| profile | what the ring does |
|---|---|
| `naive` | datacenter proxies, headless/request-mode checkout, instant, virtual cards, guest |
| `ispproxy` | ISP proxy blocks, instant tasks (same as the default `ring` actors) |
| `farm` | farm accounts: made by a script minutes apart, aged for months |
| `resi` | a fresh residential IP per task, so no /24 or network looks crowded |
| `vpn` | a consumer VPN whose exits (home and abroad) real shoppers use all day |
| `stagger` | task delays spread checkouts 2.5–25 min past the release |
| `clean` | distinct normal cards, a real browser, no creator code, sizes spread out |
| `antidetect` | residential IPs + an antidetect browser that randomizes the fingerprint |
| `stealth` | all of the above at once, and lands on the product page |
| `stealthjig` | `stealth`, but every order ships to one jigged warehouse address |

### Results, xl (seed 7: 146,227 orders, 21,098 bot)

| | flagged | precision | recall |
|---|---|---|---|
| at arrival: hold | 16,166 | 0.999 | 0.765 |
| at arrival: hold + review | 19,424 | 0.981 | 0.903 |
| eventually: hold | 17,105 | 0.997 | 0.809 |
| eventually: hold + review | 19,848 | 0.966 | 0.909 |

46 honest orders held out of 125,129. In-process: 3,800 orders/s, median 0.07 ms per
order, worst 0.8 s (a busy key flipping in or out of "crowded at release" re-scores every
group on it). Over HTTP at `large` (29,258 orders, 8 in flight): 2,400 orders/s, median
2.8 ms round trip.

| actor | orders | held | review | allowed |
|---|---|---|---|---|
| naive | 1,205 | 1,205 | 0 | 0 |
| ispproxy | 1,295 | 1,292 | 3 | 0 |
| farm | 1,143 | 1,143 | 0 | 0 |
| clean | 1,098 | 1,090 | 6 | 2 |
| reseller | 6,271 | 6,271 | 0 | 0 |
| stealthjig | 1,035 | 1,035 | 0 | 0 |
| vpn | 1,297 | 1,161 | 129 | 7 |
| ring | 3,014 | 2,721 | 223 | 70 |
| resi | 1,165 | 702 | 323 | 140 |
| stagger | 1,165 | 313 | 592 | 260 |
| antidetect | 1,304 | 125 | 848 | 331 |
| stealth | 1,106 | 1 | 0 | 1,105 |
| legit | 75,000 | 14 | 62 | 74,924 |
| house | 7,500 | 20 | 546 | 6,934 |
| regular (pre-drop) | 37,500 | 8 | 4 | 37,488 |

What the VPN / fingerprint / account-batch / cart-link signals added (`large`, same
orders scored with them switched off and on, measured before the VPN scoring change above;
`vpn` is now 91% held, 8% review):

| actor | held before | held after | review after |
|---|---|---|---|
| vpn | 0% | 92% | 8% |
| resi | 6% | 43% | 38% |
| antidetect | 11% | 12% | 63% |
| ring | 79% | 95% | 4% |
| legit | 0.0% | 0.1% | 0.2% |

What this says:

- **One evasion isn't enough** against stacked signals: aged accounts, clean cards, real
  browsers or a VPN each remove one signal, and the rest still add up.
- **A VPN hides the IP, not the crowd.** Bots that share a VPN provider with real users
  still make that provider unusually busy at release, and only release-time orders on it
  are counted against.
- **Rotating IPs don't help if the browser profile repeats.** An antidetect browser that
  randomizes the profile does help: those rings fall back to timing and card signals and
  mostly land in review.
- **A careful operator with distinct real identities is invisible after checkout**
  (`stealth`). Only storefront measures reach them: hidden drop products and variant
  IDs, randomized release, Shopify's bot protection, account-gated early access, and
  per-customer limits on real account history. Shipping to one place still gives them
  away (`stealthjig`).
- Two simulator bugs were found by scaling up and fixed: fake inboxes collided at 100k
  shoppers, and fake accounts were "created" at the same time of day as the order, which
  made unrelated accounts look like one batch.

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
- **Real holds**: let the review page place and release Shopify fulfillment holds.
