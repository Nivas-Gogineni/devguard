import base64
import hashlib
import hmac
import os
import unittest
from unittest import mock

from devguard.cluster import cluster_orders, streets_match
from devguard.normalize import normalize_email, normalize_phone, parse_address
from devguard.score import score_cluster
from devguard.signals import DropConfig, subnet_of
from devguard.webhook import verify_hmac
from datetime import datetime, timedelta, timezone

GO = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)
CFG = DropConfig(go_live=GO, virtual_card_bins={"999101"})


def ring_order(i, secs, ip, ua="Mozilla/5.0 Chrome/131", bin_="999101"):
    o = order(i, f"buyer{i}@gmail.com", f"{100 + i} Oak St", zip_=f"9{i:04d}", first=f"N{i}")
    o["created_at"] = (GO + timedelta(seconds=secs)).isoformat()
    o["client_details"] = {"browser_ip": ip, "user_agent": ua}
    o["payment_details"] = {"credit_card_bin": bin_, "credit_card_number": f"•••• {1000 + i}"}
    o["line_items"] = [{"variant_id": 44, "quantity": 1}]
    return o


def order(i, email, a1, a2="", zip_="90012", first="A", last="B", phone=None, qty=1):
    return {"id": i, "email": email, "phone": phone,
            "shipping_address": {"first_name": first, "last_name": last, "address1": a1,
                                 "address2": a2, "zip": zip_},
            "line_items": [{"quantity": qty}]}


class Normalize(unittest.TestCase):
    def test_gmail_dots_and_plus(self):
        self.assertEqual(normalize_email("J.Ohn.Doe+drop7@googlemail.com").canonical,
                         "johndoe@gmail.com")

    def test_non_gmail_keeps_dots(self):
        self.assertEqual(normalize_email("j.doe+x@outlook.com").canonical, "j.doe@outlook.com")

    def test_phone(self):
        self.assertEqual(normalize_phone("+1 (213) 555-0199"), "2135550199")

    def test_address_jig_prefix_suffix_unit(self):
        a = parse_address({"address1": "XKQ 123 North Main Street Apt. 4", "zip": "90012-1234"})
        self.assertEqual((a.house, a.street_core, a.suffix, a.unit, a.zip5),
                         ("123", "main", "st", "4", "90012"))
        self.assertTrue(a.has_junk)

    def test_unit_in_line2_and_hash(self):
        self.assertEqual(parse_address({"address1": "123 Main St", "address2": "#04"}).unit, "4")
        self.assertEqual(parse_address({"address1": "123 Main St", "address2": "Attn Bob"}).unit, "")

    def test_court_street_keeps_name(self):
        self.assertEqual(parse_address({"address1": "9 Court St"}).street_core, "court")

    def test_street_typos(self):
        self.assertTrue(streets_match("main", "mian"))
        self.assertTrue(streets_match("washington", "washngton"))
        self.assertFalse(streets_match("oak", "elm"))


class Clustering(unittest.TestCase):
    def test_jigged_orders_link(self):
        orders = [order(1, "joe.smith@gmail.com", "123 Main St Apt 4", first="Joe"),
                  order(2, "joesmith+2@gmail.com", "QZX 123 Mian Street", first="Ann"),
                  order(3, "x@y.com", "123 Main St", "#4", first="Bo")]
        clusters = cluster_orders(orders)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(score_cluster(clusters[0]).decision, "hold")

    def test_neighbours_in_different_units_do_not_link(self):
        orders = [order(1, "a@gmail.com", "50 Oak Ave Apt 101"),
                  order(2, "b@gmail.com", "50 Oak Ave Apt 205")]
        self.assertEqual(len(cluster_orders(orders)), 2)

    def test_household_of_two_is_not_held(self):
        orders = [order(1, "mom@gmail.com", "8 Elm St", first="Ana", last="Ruiz"),
                  order(2, "kid@yahoo.com", "8 Elm Street", first="Leo", last="Ruiz")]
        (c,) = cluster_orders(orders)
        self.assertNotEqual(score_cluster(c).decision, "hold")


def repeat(i, variant=1, qty=1, at="2026-12-20T20:00:00+00:00"):
    o = order(i, "joe.smith@gmail.com", "123 Main St Apt 4", first="Joe", last="Smith", qty=qty)
    o["created_at"] = at
    o["line_items"] = [{"variant_id": variant, "quantity": qty}]
    return o


class RepeatCustomer(unittest.TestCase):
    def verdict(self, orders):
        (c,) = cluster_orders(orders)
        return score_cluster(c)

    def test_two_orders_within_limit_allowed(self):
        v = self.verdict([repeat(1), repeat(2, variant=2, at="2026-12-20T20:03:00+00:00")])
        self.assertEqual(v.decision, "allow")

    def test_over_limit_goes_to_review_not_hold(self):
        v = self.verdict([repeat(i, variant=i, at=f"2026-12-20T20:0{i}:00+00:00")
                          for i in range(1, 4)])
        self.assertEqual(v.decision, "review")
        self.assertTrue(any("cancel 1 extra" in r for r in v.reasons))

    def test_double_checkout_flagged_as_duplicate(self):
        v = self.verdict([repeat(1), repeat(2, at="2026-12-20T20:00:40+00:00")])
        self.assertEqual(v.decision, "review")
        self.assertTrue(any("double checkout" in r for r in v.reasons))

    def test_far_over_limit_is_held(self):
        v = self.verdict([repeat(i, variant=i, qty=2, at=f"2026-12-20T20:0{i}:00+00:00")
                          for i in range(1, 4)])
        self.assertEqual(v.decision, "hold")

    def test_changing_any_detail_is_not_a_plain_repeat(self):
        b = repeat(2, variant=2)
        b["email"] = "joesmith+2@gmail.com"
        v = self.verdict([repeat(1), b])
        self.assertNotEqual(v.decision, "allow")
        self.assertFalse(any("same customer" in r for r in v.reasons))


class Behavior(unittest.TestCase):
    def test_subnet(self):
        self.assertEqual(subnet_of("203.0.113.77"), "203.0.113.0/24")
        self.assertEqual(subnet_of("2001:db8:1:2::5"), "2001:db8:1::/48")
        self.assertIsNone(subnet_of("not-an-ip"))

    def test_fresh_identity_ring_links_by_proxy_burst(self):
        orders = [ring_order(i, 1 + i % 5, f"198.51.100.{10 + i}") for i in range(6)]
        clusters = cluster_orders(orders, CFG)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(score_cluster(clusters[0], CFG).decision, "hold")

    def test_campus_spread_over_time_is_not_linked_or_held(self):
        orders = [ring_order(i, 600 * (i + 1), f"198.51.100.{10 + i}", bin_="414720")
                  for i in range(6)]
        clusters = cluster_orders(orders, CFG)
        self.assertEqual(len(clusters), 6)
        self.assertTrue(all(score_cluster(c, CFG).decision == "allow" for c in clusters))

    def test_automation_user_agent_alone_reviews(self):
        (c,) = cluster_orders([ring_order(1, 3000, "192.0.2.4", ua="python-requests/2.32",
                                          bin_="414720")], CFG)
        self.assertNotEqual(score_cluster(c, CFG).decision, "allow")


TSV = "\n".join([
    "1.0.0.0\t1.0.0.255\t64600\tUS\tNorthStar Cable",
    "5.0.0.0\t5.0.0.255\t65100\tUS\tNimbus Hosting LLC",
    "6.0.0.0\t6.0.0.255\t65200\tUS\tAKAMAI-AS Private Relay",
    "7.0.0.0\t7.0.0.255\t65000\tUS\tLakeview Broadband LLC",
    "8.0.0.0\t8.0.0.255\t0\tNone\tNot routed",
    "2001:db8::\t2001:db8::ffff\t64601\tUS\tPacific Broadband",
])


class Asn(unittest.TestCase):
    def setUp(self):
        import os, tempfile
        from devguard.asn import AsnDB
        fd, self.path = tempfile.mkstemp(suffix=".tsv")
        os.write(fd, TSV.encode()); os.close(fd)
        self.db = AsnDB(self.path, proxy_asns=[65000])

    def test_lookup_and_kinds(self):
        self.assertEqual(self.db.lookup("1.0.0.9").asn, 64600)
        self.assertIsNone(self.db.lookup("1.0.0.9").kind)
        self.assertEqual(self.db.lookup("5.0.0.9").kind, "hosting")
        self.assertEqual(self.db.lookup("6.0.0.9").kind, "relay")
        self.assertEqual(self.db.lookup("7.0.0.9").kind, "proxy")
        self.assertEqual(self.db.lookup("2001:db8::5").asn, 64601)
        self.assertIsNone(self.db.lookup("8.0.0.9"))   # not routed
        self.assertIsNone(self.db.lookup("9.9.9.9"))   # gap
        self.assertIsNone(self.db.lookup("junk"))

    def test_datacenter_alone_is_not_held(self):
        cfg = DropConfig(go_live=GO, asn_db=self.db)
        (c,) = cluster_orders([ring_order(1, 4000, "5.0.0.20", bin_="414720")], cfg)
        v = score_cluster(c, cfg)
        self.assertEqual(v.decision, "allow")
        self.assertTrue(any("datacenter" in r for r in v.reasons))

    def test_proxy_network_burst_vs_consumer_isp_all_day(self):
        from devguard.signals import burst_concentrated_asns, extract
        rows = []
        for i in range(5):  # proxy ASN: all five buyers only at release
            rows.append((f"p{i}", extract(ring_order(i, 2, f"7.0.0.{i + 1}"), None, self.db), True))
        for i in range(12):  # consumer ISP: 4 at release, 8 later
            rows.append((f"c{i}", extract(ring_order(i, 0, f"1.0.0.{i + 1}"), None, self.db), i < 4))
        self.assertEqual(burst_concentrated_asns(rows), {65000})

    def test_private_relay_users_never_link(self):
        cfg = DropConfig(go_live=GO, asn_db=self.db)
        orders = [ring_order(i, 3 + i, f"6.0.0.{i + 1}", bin_="414720") for i in range(6)]
        self.assertEqual(len(cluster_orders(orders, cfg)), 6)


class Webhook(unittest.TestCase):
    def test_hmac(self):
        body, secret = b'{"id":1}', "s3cret"
        sig = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
        self.assertTrue(verify_hmac(body, sig, secret))
        self.assertFalse(verify_hmac(body + b" ", sig, secret))


class Shopify202610(unittest.TestCase):
    """2026-10 order payloads: no payment_details, no customer.orders_count."""

    def payload(self):
        return {"id": 9001, "created_at": "2026-12-21T17:00:03+00:00", "browser_ip": "203.0.113.9",
                "email": "a@example.com", "customer": {"id": 5, "created_at": "2024-01-01T00:00:00+00:00"},
                "line_items": [{"variant_id": 1, "quantity": 1}]}

    def test_payload_without_card_still_extracts(self):
        from devguard.signals import extract
        b = extract(self.payload(), None)
        self.assertEqual(b.ip, "203.0.113.9")       # top-level browser_ip fallback
        self.assertIsNone(b.card)
        self.assertFalse(b.guest)

    def test_needs_enrichment(self):
        from devguard.shopify import needs_enrichment
        self.assertTrue(needs_enrichment(self.payload()))
        old = dict(self.payload(), payment_details={"credit_card_bin": "411111"},
                   customer={"id": 5, "orders_count": 3})
        self.assertFalse(needs_enrichment(old))

    def test_apply_enrichment(self):
        from devguard.shopify import apply_enrichment
        from devguard.signals import extract
        data = {"order": {"clientIp": "198.51.100.4",
                          "customer": {"numberOfOrders": "4", "createdAt": "2024-01-01T00:00:00Z"},
                          "transactions": [
                              {"kind": "SALE", "status": "FAILURE",
                               "paymentDetails": {"bin": "999999", "number": "•••• 0000"}},
                              {"kind": "SALE", "status": "SUCCESS",
                               "paymentDetails": {"bin": "999101", "number": "•••• •••• •••• 4242",
                                                  "company": "Visa"}}]}}
        o = apply_enrichment(self.payload(), data)
        self.assertEqual(o["customer"]["orders_count"], 3)   # excludes this order
        b = extract(o, None)
        self.assertEqual(b.card, ("999101", "4242"))          # failed attempt skipped
        self.assertEqual(b.prior_orders, 3)

    def test_enrich_is_noop_without_credentials(self):
        from devguard import shopify
        with mock.patch.dict(os.environ, {}, clear=True):
            p = self.payload()
            self.assertEqual(shopify.enrich(dict(p)), p)

    def test_default_api_version(self):
        import importlib
        from devguard import shopify
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(importlib.reload(shopify).API_VERSION, "2026-10")
        importlib.reload(shopify)

class Replay(unittest.TestCase):
    def test_shift_keeps_gaps(self):
        from devguard.replay import shift_drop, _dt
        orders = [{"id": 1, "created_at": "2026-11-28T17:00:05+00:00",
                   "customer": {"created_at": "2026-11-28T16:00:05+00:00"}},
                  {"id": 2, "created_at": "2026-11-28T18:00:00+00:00"}]
        drop = {"go_live": "2026-11-28T17:00:00+00:00", "restocks": ["2026-11-28T17:45:00+00:00"]}
        end = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
        o, d = shift_drop(orders, drop, end)
        self.assertEqual(_dt(o[1]["created_at"]), end)
        self.assertEqual((_dt(o[0]["created_at"]) - _dt(d["go_live"])).total_seconds(), 5)
        self.assertEqual((_dt(o[0]["created_at"]) - _dt(o[0]["customer"]["created_at"])).total_seconds(), 3600)

    def test_refuses_remote_url(self):
        from devguard.replay import send
        self.assertEqual(send("https://example.com/", "s", "unused.json"), 2)

    def test_summary_counts(self):
        from devguard.replay import summarize
        orders = [{"id": 1, "_truth": {"actor": "ring-0", "is_bot": True}},
                  {"id": 2, "_truth": {"actor": "legit-5", "is_bot": False}}]
        out = summarize(orders, {"1": "allow", "2": "allow"}, {"1": "hold", "2": "allow"}, [10.0])
        self.assertIn("eventually: hold                   1      1.000   1.000", out)
        self.assertIn("at arrival: hold                   0", out)


class Sweep(unittest.TestCase):
    def order(self, oid, email, name, addr1, addr2=""):
        first, last = name.split()
        return {"id": oid, "created_at": datetime.now(timezone.utc).isoformat(), "email": email,
                "customer": {"id": oid + 100, "created_at": "2024-01-01T00:00:00+00:00"},
                "shipping_address": {"first_name": first, "last_name": last, "address1": addr1,
                                     "address2": addr2, "zip": "90210"},
                "line_items": [{"variant_id": 1, "quantity": 1}]}

    def setUp(self):
        import sqlite3
        from devguard import webhook
        self.wh = webhook
        self.env = mock.patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.con = sqlite3.connect(":memory:")
        with mock.patch.object(webhook, "DB_PATH", ":memory:"), \
             mock.patch.object(webhook.sqlite3, "connect", return_value=self.con):
            webhook.db()

    def tearDown(self):
        self.env.stop()

    def test_earlier_order_gets_hold_when_linked(self):
        r1 = self.wh.handle_order(self.order(1, "jo.smith@gmail.com", "Jo Smith", "123 Main St"),
                                  self.con)
        self.assertEqual(r1["decision"], "allow")
        r2 = self.wh.handle_order(self.order(2, "josmith+2@gmail.com", "Joe Smyth",
                                             "XQ7 123 Main Street", "Apt 4"), self.con)
        self.assertEqual(r2["decision"], "hold")
        self.assertEqual([c["id"] for c in r2["changed"]], ["1"])
        stored = dict(self.con.execute("SELECT id, decision FROM orders"))
        self.assertEqual(stored, {"1": "hold", "2": "hold"})

    def test_retry_keeps_stored_decision(self):
        o1 = self.order(1, "jo.smith@gmail.com", "Jo Smith", "123 Main St")
        self.wh.handle_order(o1, self.con)
        self.wh.handle_order(self.order(2, "josmith+2@gmail.com", "Joe Smyth",
                                        "XQ7 123 Main Street", "Apt 4"), self.con)
        again = self.wh.handle_order(o1, self.con)   # Shopify re-delivers order 1
        self.assertEqual(again["changed"], [])          # no re-tag churn

    def test_tags_for(self):
        self.assertEqual(self.wh.tags_for("allow", 10), [])
        self.assertEqual(self.wh.tags_for(None, None), [])
        self.assertEqual(self.wh.tags_for("hold", 75), ["devguard-hold", "devguard-score-75"])


class EngineMatchesBatch(unittest.TestCase):
    """The incremental engine must give the same groups and verdicts as cluster_orders,
    both at the end and order by order (re-scoring only the groups it reports)."""

    def test_small_drop_with_every_tactic(self):
        import json
        import tempfile
        from devguard import synth
        from devguard.cluster import cluster_orders
        from devguard.engine import Engine
        from devguard.replay import size_args
        orders, drop, asn = synth.generate(seed=4, **size_args("small"))
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, drop["asn_db"]), "w").write("\n".join(asn) + "\n")
            json.dump(drop, open(os.path.join(d, "drop.json"), "w"))
            cfg = DropConfig.load(os.path.join(d, "drop.json"))
            orders.sort(key=lambda o: o["created_at"])
            eng, live = Engine(cfg), {}
            for o in orders:
                for c in eng.clusters_of(eng.add(o)):
                    v = score_cluster(c, cfg)
                    for i in v.order_ids:
                        live[i] = (v.decision, v.score)
            batch = {}
            for c in cluster_orders(orders, cfg):
                v = score_cluster(c, cfg)
                for p in c.orders:
                    batch[p.id] = (v.decision, v.score, frozenset(q.id for q in c.orders))
            groups = {}
            for c in eng.clusters():
                for p in c.orders:
                    groups[p.id] = frozenset(q.id for q in c.orders)
        self.assertEqual({i: b[2] for i, b in batch.items()}, groups)
        self.assertEqual({i: b[:2] for i, b in batch.items()}, live)
        actors = {o["_truth"]["actor"].split("-")[0] for o in orders}
        self.assertTrue(set(synth.TACTICS) <= actors)

    def test_retry_is_noop(self):
        from devguard.engine import Engine
        eng = Engine()
        o = {"id": 1, "email": "a@b.com", "line_items": []}
        eng.add(o)
        self.assertEqual(eng.add(o), {"1"})
        self.assertEqual(len(eng), 1)


class EvasionSignals(unittest.TestCase):
    """VPN masking, one bot profile on rotating IPs, account farms, cart permalinks."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        rows = ["10.0.0.0\t10.255.255.255\t64600\tUS\tPacific Broadband",
                "20.0.0.0\t20.0.255.255\t65400\tNL\tShieldline VPN Ltd"]
        path = os.path.join(self.tmp.name, "asn.tsv")
        open(path, "w").write("\n".join(rows) + "\n")
        drop = {"go_live": GO.isoformat(), "asn_db": "asn.tsv"}
        import json
        json.dump(drop, open(os.path.join(self.tmp.name, "drop.json"), "w"))
        self.cfg = DropConfig.load(os.path.join(self.tmp.name, "drop.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def order(self, i, secs, ip, w=1287, h=733, created=None, landing="/", ship="US"):
        o = {"id": i, "created_at": (GO + timedelta(seconds=secs)).isoformat(),
             "email": f"buyer{i}@gmail.com", "landing_site": landing,
             "client_details": {"browser_ip": ip, "user_agent": "Mozilla/5.0 Chrome/131",
                                "browser_width": w, "browser_height": h,
                                "accept_language": "en-US"},
             "shipping_address": {"first_name": f"N{i}", "last_name": "X",
                                  "address1": f"{100 + i} Oak St", "zip": f"9{i:04d}",
                                  "country_code": ship},
             "line_items": [{"variant_id": 1, "quantity": 1}]}
        if created:
            o["customer"] = {"id": 900 + i, "created_at": created.isoformat()}
        return o

    def verdicts(self, orders):
        return {p.id: score_cluster(c, self.cfg) for c in cluster_orders(orders, self.cfg)
                for p in c.orders}

    def test_vpn_kind(self):
        from devguard.asn import AsnDB
        db = AsnDB(os.path.join(self.tmp.name, "asn.tsv"))
        self.assertEqual(db.lookup("20.0.1.5").kind, "vpn")
        self.assertIsNone(db.lookup("10.1.2.3").kind)

    def test_one_profile_on_rotating_ips_is_linked(self):
        bots = [self.order(i, 2 + i, f"10.{i}.{i}.9") for i in range(5)]   # new /24 each
        humans = [self.order(10 + i, 3 + i, f"10.9{i}.1.1", w=390, h=844) for i in range(3)]
        humans += [self.order(20 + i, 3000 + i, f"10.8{i}.1.1", w=390, h=844) for i in range(30)]
        v = self.verdicts(bots + humans)
        self.assertEqual(len(v["0"].order_ids), 5)
        self.assertTrue(any("browser fingerprint" in r for r in v["0"].reasons))
        self.assertEqual(len(v["10"].order_ids), 1)   # common phone, busy all day

    def test_account_batch_links_farm(self):
        made = GO - timedelta(days=90)
        farm = [self.order(i, 2 + i, f"10.{i}.0.1", w=390 + i, created=made + timedelta(seconds=40 * i))
                for i in range(4)]
        v = self.verdicts(farm)
        self.assertEqual(len(v["0"].order_ids), 4)
        self.assertTrue(any("one batch" in r for r in v["0"].reasons))

    def test_vpn_crowded_at_release_only_hits_release_orders(self):
        bots = [self.order(i, 1 + i, f"20.0.{i}.7", w=1000 + i) for i in range(6)]
        later = [self.order(50 + i, 7200 + i, f"20.0.9{i}.7", w=390, h=844) for i in range(6)]
        v = self.verdicts(bots + later)
        self.assertTrue(any("over-represented" in r for r in v["0"].reasons))
        self.assertFalse(any("over-represented" in r for r in v["50"].reasons))
        # the VPN is already counted; its foreign registration must not count again
        self.assertFalse(any("registered in" in r for r in v["50"].reasons))
        self.assertTrue(any("consumer VPN" in r for r in v["50"].reasons))
        self.assertEqual(v["50"].decision, "allow")   # a real VPN user hours later

    def test_cart_permalink(self):
        from devguard.signals import extract
        b = extract(self.order(1, 5, "10.0.0.1", landing="/cart/44000000000:1"), None)
        self.assertTrue(b.cart_permalink)
        self.assertFalse(extract(self.order(1, 5, "10.0.0.1", landing="/products/x"), None).cart_permalink)


class Learn(unittest.TestCase):
    def test_fit_recovers_known_log_odds(self):
        import math
        from devguard.learn import fit
        # 10% fraud without the signal, 50% with it: weight = log-odds difference
        xs = [(0,)] * 10000 + [(1,)] * 10000
        ys = [1] * 1000 + [0] * 9000 + [1] * 5000 + [0] * 5000
        w = fit(xs, ys, l2=1e-6)
        self.assertAlmostEqual(w[0], math.log(1 / 9), places=3)
        self.assertAlmostEqual(w[1], math.log(9), places=3)

    def test_fit_survives_a_perfect_signal(self):
        from devguard.learn import fit
        w = fit([(1,)] * 50 + [(0,)] * 50, [1] * 50 + [0] * 49 + [1])
        self.assertTrue(0 < w[1] < 20)

    def test_ties_are_not_ranked_by_row_order(self):
        from devguard.learn import ranking
        self.assertEqual(ranking([5, 5, 5, 5], [1, 1, 0, 0]), (0.5, 0.5))
        self.assertEqual(ranking([9, 9, 1, 1], [1, 1, 0, 0]), (1.0, 1.0))

    def test_features_never_look_ahead(self):
        from devguard.learn import add_features, after_sweep, hand_score
        rows = [{"device": "d", "net": 1, "signup": 10.0 * i - 1, "t": 10.0 * i, "y": 1}
                for i in range(6)]
        add_features(rows)
        self.assertEqual([r["x"][2] for r in rows], [0, 0, 0, 1, 1, 1])
        self.assertEqual([hand_score(r["x"]) for r in rows], [25, 25, 25, 100, 100, 100])
        self.assertEqual(len(after_sweep(rows)), 6)


CSV_EXPORT = """Name,Email,Created at,Lineitem quantity,Lineitem name,Lineitem sku,Discount Code,Shipping Name,Shipping Address1,Shipping Address2,Shipping City,Shipping Zip,Shipping Province,Shipping Country,Shipping Phone,Id
#1001,j.smith+1@gmail.com,2026-11-28 12:00:03 -0500,1,Tee - M,TEE-M,,Jo Smith,123 Main St,,Boston,'02134,MA,US,,9001
#1001,j.smith+1@gmail.com,,2,Cap,CAP,,,,,,,,,,
#1002,jsmith@gmail.com,2026-11-28 12:00:04 -0500,1,Tee - M,TEE-M,,Al Jones,XKQ 123 Main Street,,Boston,'02134,MA,US,,9002
#1003,old@example.com,2026-01-02 09:00:00 -0500,1,Tee - M,TEE-M,,Old Order,9 Elm St,,Boston,'02134,MA,US,,9003
"""


class Review(unittest.TestCase):
    def setUp(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.csv = os.path.join(d.name, "orders.csv")
        with open(self.csv, "w") as f:
            f.write(CSV_EXPORT)
        self.cfg = DropConfig(go_live=GO)

    def app(self):
        from devguard.review import App
        a = App(self.csv, self.cfg, os.path.join(self.dir, "r.db"))
        self.addCleanup(a.reviews.con.close)
        return a

    def test_shopify_csv_import(self):
        from devguard.report import load_orders
        os_ = load_orders(self.csv)
        self.assertEqual([o["id"] for o in os_], ["9001", "9002", "9003"])
        self.assertEqual([li["quantity"] for li in os_[0]["line_items"]], [1, 2])
        self.assertEqual(os_[0]["shipping_address"]["zip"], "02134")
        self.assertEqual(os_[0]["created_at"], "2026-11-28T12:00:03-05:00")

    def test_csv_without_the_right_columns_is_refused(self):
        from devguard.report import load_orders
        with open(self.csv, "w") as f:
            f.write("a,b\n1,2\n")
        with self.assertRaises(ValueError):
            load_orders(self.csv)

    def test_report_links_the_drop_and_drops_old_orders(self):
        r = self.app().report
        self.assertEqual((r["orders"], len(r["groups"])), (2, 1))
        g = r["groups"][0]
        self.assertEqual([o["number"] for o in g["orders"]], ["#1001", "#1002"])
        # a CSV can't tell guests from members, so it must not claim "no account history"
        self.assertFalse(any("history" in x["text"] for x in g["reasons"]))
        self.assertTrue(any("within 10s" in x["text"] for x in g["reasons"]))

    def test_decisions_persist_and_can_be_undone(self):
        a = self.app()
        a.decide(["9001", "9002"], "hold")
        a.decide(["9002"], "approve")
        self.assertEqual(self.app().labels(), {"9001": "hold", "9002": "approve"})
        a.decide(["9001"], None)
        self.assertEqual(a.labels(), {"9002": "approve"})
        for ids, label in ((["nope"], "hold"), (["9001"], "cancel"), ([], "hold"), ("9001", "hold")):
            with self.assertRaises(ValueError):
                a.decide(ids, label)

    def test_reused_order_id_does_not_inherit_a_decision(self):
        self.app().decide(["9001"], "hold")
        with open(self.csv, "w") as f:
            f.write(CSV_EXPORT.replace("12:00:03", "12:00:09"))
        self.assertEqual(self.app().labels(), {})

    def test_export_has_no_customer_data(self):
        a = self.app()
        a.decide(["9001"], "hold")
        text = a.labels_csv()
        self.assertIn("9001", text)
        for private in ("smith", "Main", "02134"):
            self.assertNotIn(private, text)

    def test_server_refuses_other_sites(self):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer
        from devguard.review import Handler
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        srv.app = self.app()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]

        def call(method, path, headers=None, body=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request(method, path, body, headers or {})
            r = c.getresponse()
            r.read()
            c.close()
            return r.status
        js = {"Content-Type": "application/json"}
        ok = '{"order_ids": ["9001"], "label": "hold"}'
        self.assertEqual(call("GET", "/api/report"), 200)
        self.assertEqual(call("GET", "/api/report", {"Host": "evil.example"}), 403)
        self.assertEqual(call("POST", "/api/decide", {**js, "Origin": "https://evil.example"}, ok), 403)
        self.assertEqual(call("POST", "/api/decide", {"Content-Type": "text/plain"}, ok), 403)
        self.assertEqual(srv.app.labels(), {})
        self.assertEqual(call("POST", "/api/decide", js, ok), 200)
        self.assertEqual(call("POST", "/api/decide", js, "[1]"), 400)


class Seed(unittest.TestCase):
    """seed.py against a fake Shopify."""
    def setUp(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = os.path.join(d.name, "seed", "state.json")
        self.csv = os.path.join(d.name, "export.csv")
        self.made, self.dev, self.fail = [], True, []
        for target, new in (("devguard.seed.shopify.graphql", self.graphql),
                            ("builtins.print", lambda *a, **k: None)):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)

    def graphql(self, query, variables):
        if "partnerDevelopment" in query:
            return {"shop": {"name": "T", "currencyCode": "USD",
                             "plan": {"partnerDevelopment": self.dev, "publicDisplayName": "Basic"}}}
        if self.fail:
            err = self.fail.pop(0)
            if isinstance(err, BaseException):
                raise err
            return {"orderCreate": {"order": None, "userErrors": [{"message": err}]}}
        self.assertEqual(variables["options"], {"sendReceipt": False, "sendFulfillmentReceipt": False})
        self.made.append(variables["order"])
        n = len(self.made)
        return {"orderCreate": {"order": {"id": f"gid://shopify/Order/{n}", "name": f"#{1000 + n}"},
                                "userErrors": []}}

    def send(self, count=40, waits=None):
        from devguard.seed import send
        return send("t.myshopify.com", count, 7, self.state, sleep=(waits if waits is not None else []).append)

    def test_plan_is_repeatable_and_sized(self):
        from devguard.seed import plan
        for n in (4, 20, 50, 200):
            a = plan(n)
            self.assertEqual([o["id"] for o in a], [o["id"] for o in plan(n)])
            self.assertEqual(len(a), n)
            self.assertTrue(any(o["_truth"]["is_bot"] for o in a))

    def test_refuses_a_live_store(self):
        self.dev = False
        with self.assertRaisesRegex(RuntimeError, "not a development store"):
            self.send()
        self.assertEqual(self.made, [])

    def test_paces_and_waits_out_the_limit(self):
        self.fail = ["You have reached the limit of 5 orders per minute"]
        waits = []
        self.send(10, waits)
        self.assertEqual((len(self.made), waits.count(60), waits.count(12.5)), (10, 1, 9))

    def test_interrupted_run_carries_on_without_duplicates(self):
        self.send(10)
        full = [o["email"] for o in self.made]
        os.remove(self.state)
        self.made = []
        calls = []

        def stop_after_three(_):
            calls.append(1)
            if len(calls) == 3:
                raise KeyboardInterrupt
        from devguard.seed import send
        with self.assertRaises(KeyboardInterrupt):
            send("t.myshopify.com", 10, 7, self.state, sleep=stop_after_three)
        self.send(10)
        self.assertEqual([o["email"] for o in self.made], full)
        with self.assertRaisesRegex(RuntimeError, "another run"):
            self.send(12)

    def test_other_errors_stop_the_run(self):
        self.fail = ["Zip is invalid"]
        with self.assertRaisesRegex(RuntimeError, "Zip is invalid"):
            self.send(10)

    def test_check_grades_an_export(self):
        import csv
        from devguard.seed import check
        self.send(40)
        cols = ("Name,Email,Created at,Lineitem quantity,Lineitem name,Lineitem sku,Shipping Name,"
                "Shipping Address1,Shipping Address2,Shipping City,Shipping Zip,Id").split(",")
        with open(self.csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for i, o in enumerate(self.made):
                a, li = o["shippingAddress"], o["lineItems"][0]
                w.writerow([f"#{1001 + i}", o["email"], f"2026-12-25 12:{i:02d}:00 -0500",
                            li["quantity"], li["title"], li["sku"],
                            f"{a['firstName']} {a['lastName']}", a["address1"], a.get("address2", ""),
                            a["city"], "'" + a["zip"], i + 1])
        out = check(self.csv, self.state)
        self.assertIn("40 of 40 seeded orders found, 10 from resellers", out)
        self.assertRegex(out, r"hold +\d+ flagged +100% were resellers")


class NetLists(unittest.TestCase):
    def setUp(self):
        import contextlib
        import gzip
        import io
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)
        rows = ["20.0.0.0\t20.0.255.255\t100\tUS\tPLAIN-NET Plain Org",
                "21.0.0.0\t21.0.255.255\t101\tUS\tCLOUDFLARENET",
                "22.0.0.0\t22.0.255.255\t102\tSG\tAKAMAI-LINODE-AP Akamai Connected Cloud",
                "23.0.0.0\t23.0.255.255\t103\tGB\tM247 Europe SRL",
                "24.0.0.0\t24.0.255.255\t104\tUS\tHome Broadband Inc"]
        with gzip.open(os.path.join(self.dir, "ip2asn-combined.tsv.gz"), "wt") as f:
            f.write("\n".join(rows) + "\n")

    def put(self, name, *cidrs):
        with open(os.path.join(self.dir, name + ".txt"), "w") as f:
            f.write("\n".join(cidrs) + "\n")

    def kind(self, ip, **kw):
        from devguard.asn import AsnDB
        i = AsnDB(self.dir, **kw).lookup(ip)
        return i and (i.kind, i.label, i.soft)

    def test_lists_and_their_priority(self):
        self.put("nordvpn", "20.0.1.0/24")
        self.put("vpn-v4", "20.0.2.0/24", "21.0.0.0/16", "99.0.0.0/24")
        self.put("vpn-v6", "2a00:1::/32")
        self.put("datacenter-v4", "20.0.0.0/20")
        self.put("apple-relay", "20.0.3.0/31")
        self.put("tor", "24.0.0.9/32")
        self.assertEqual(self.kind("20.0.1.7"), ("vpn", "NordVPN", False))
        self.assertEqual(self.kind("20.0.2.7"), ("vpn", "", False))
        self.assertEqual(self.kind("20.0.3.1"), ("relay", "iCloud Private Relay", False))
        self.assertEqual(self.kind("20.0.3.2"), ("hosting", "", True))
        self.assertEqual(self.kind("21.0.0.1")[0], "relay")    # Cloudflare WARP stays exempt
        self.assertEqual(self.kind("22.0.0.1")[0], "hosting")  # Linode isn't Akamai's relay
        self.assertEqual(self.kind("23.0.0.1"), ("hosting", "", True))
        self.assertEqual(self.kind("24.0.0.9")[0], "tor")
        self.assertIsNone(self.kind("24.0.0.8")[0])
        self.assertEqual(self.kind("2a00:1::5")[0], "vpn")
        self.assertEqual(self.kind("::ffff:20.0.1.7")[1], "NordVPN")
        self.assertEqual(self.kind("99.0.0.1")[0], "vpn")      # listed, but no owner on record
        self.assertIsNone(self.kind("98.0.0.1"))
        self.assertIsNone(self.kind("not an ip"))
        self.assertEqual(self.kind("20.0.1.7", proxy_asns=[100])[0], "proxy")

    def test_addresses_without_an_owner_are_not_one_network(self):
        self.put("vpn-v4", "90.0.0.0/8")
        from devguard.asn import AsnDB
        from devguard.engine import Engine
        cfg = DropConfig(go_live=GO, asn_db=AsnDB(self.dir))
        orders = [ring_order(i, 2 + i, f"90.{i}.1.1") for i in range(6)]
        eng = Engine(cfg)
        for o in orders:
            eng.add(o)
        for cs in (cluster_orders(orders, cfg), eng.clusters()):
            self.assertEqual(len(cs), 6)
            self.assertFalse(any(c.burst_asns or c.lifted_asns for c in cs))

    def test_a_vpn_alone_never_gets_a_shopper_flagged(self):
        from devguard.asn import AsnDB
        self.put("nordvpn", "20.0.1.0/24")
        cfg = DropConfig(go_live=GO, asn_db=AsnDB(self.dir))
        for ip in ("20.0.1.7", "22.0.0.1", "23.0.0.1"):
            o = ring_order(1, 600, ip)
            o["shipping_address"]["country_code"] = "US"
            v = score_cluster(cluster_orders([o], cfg)[0], cfg)
            self.assertEqual(v.decision, "allow", v.reasons)

    def test_update_keeps_good_lists_when_a_source_breaks(self):
        from devguard.netlists import SOURCES, update
        self.put("tor", "24.0.0.9/32")

        def get(url):
            if "torproject" in url:
                return b"<html>down for maintenance</html>"
            if "vpn/ipv4" in url:
                return b"0.0.0.0/0\n" + b"".join(b"20.%d.%d.0/24\n" % (i // 200, i % 200)
                                                 for i in range(3000))
            raise OSError("offline")
        failed = update(self.dir, get)
        self.assertEqual(failed, len(SOURCES))   # all but one list, plus the owner table
        self.assertEqual(self.kind("24.0.0.9")[0], "tor")
        self.assertEqual(self.kind("20.0.5.1")[0], "vpn")
        self.assertIsNone(self.kind("24.0.0.8")[0])   # 0.0.0.0/0 was thrown away
        self.assertFalse([f for f in os.listdir(self.dir) if f.endswith(".tmp")])

    def test_provider_list_is_widened_and_ignores_private_addresses(self):
        from devguard.netlists import parse_servers
        raw = b'[{"station": "89.35.28.131", "lan": "10.8.0.1", "version": "2.1.0"}]'
        self.assertEqual(list(parse_servers(raw)), ["89.35.28.0/24"])
        with self.assertRaises(ValueError):
            list(parse_servers(b"<html>1.2.3.4</html>"))


if __name__ == "__main__":
    unittest.main()
