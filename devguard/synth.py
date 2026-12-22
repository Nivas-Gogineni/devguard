"""Generate a labeled, Shopify-shaped order dump for one limited drop.

Includes the hard negatives that make this problem real (families at one address,
neighbours in one apartment building) and resellers using the jig tricks seen in the wild.
Each order carries `_truth = {"actor": ..., "is_bot": ...}` for evaluation only.
"""
from __future__ import annotations

import ipaddress
import random
import string
from datetime import datetime, timedelta, timezone

FIRST = ["James", "Maria", "Liam", "Olivia", "Noah", "Emma", "Ethan", "Ava", "Lucas", "Mia",
         "Mason", "Sofia", "Logan", "Isabella", "Elijah", "Amelia", "Aiden", "Harper", "Jayden",
         "Evelyn", "Carlos", "Priya", "Wei", "Fatima", "Diego", "Aaliyah", "Omar", "Chloe",
         "Kai", "Nina", "Andre", "Grace", "Hiro", "Zoe", "Mateo", "Leah", "Ravi", "Ivy"]
LAST = ["Smith", "Johnson", "Garcia", "Brown", "Lee", "Nguyen", "Patel", "Kim", "Lopez",
        "Martinez", "Davis", "Wilson", "Anderson", "Thomas", "Moore", "Jackson", "Clark",
        "Lewis", "Walker", "Young", "Hall", "Allen", "Wright", "Scott", "Torres", "Hill"]
STREETS = ["Main", "Oak", "Maple", "Cedar", "Pine", "Elm", "Washington", "Lake", "Hill",
           "Sunset", "Park", "Highland", "Willow", "Jefferson", "Lincoln", "Madison", "Ridge",
           "Valley", "Spring", "Franklin", "Magnolia", "Broadway", "Harbor", "Meadow"]
SUFFIXES = [("St", "Street", "Str"), ("Ave", "Avenue", "Av"), ("Rd", "Road"),
            ("Dr", "Drive"), ("Blvd", "Boulevard"), ("Ln", "Lane"), ("Ct", "Court")]
CITIES = [("Los Angeles", "CA", "900"), ("Houston", "TX", "770"), ("Phoenix", "AZ", "850"),
          ("Chicago", "IL", "606"), ("Miami", "FL", "331"), ("Seattle", "WA", "981"),
          ("Atlanta", "GA", "303"), ("Denver", "CO", "802"), ("Newark", "NJ", "071")]
FREEMAIL = ["gmail.com", "yahoo.com", "outlook.com", "icloud.com", "hotmail.com"]
SKUS = ["TEE-WHT-M", "TEE-BLK-L", "JOGGER-GRY-M", "HOODIE-BLK-XL", "SHORTS-NVY-L"]
DROP_START = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)
RESTOCK = DROP_START + timedelta(minutes=45)
VARIANT_ID = {sku: 44000000000 + i for i, sku in enumerate(SKUS)}
# Everyday catalog: not part of the drop, bought in the day before it.
REGULAR = {"BASICS-TEE-M": 43000000001, "CAP-BLK": 43000000002, "SOCKS-3PK": 43000000003}
NORMAL_BINS = ["414720", "531993", "440066", "379011", "601100", "426684", "542418", "483313"]
VIRTUAL_BINS = ["999101", "999202"]  # fake BINs standing in for virtual-card issuers
CODES = ["WELCOME10", "CREATOR-ALEX", "CREATOR-JORDAN", "BFCM20"]
UAS = ["Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
       "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
       "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
       "Mozilla/5.0 (Linux; Android 15; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"]
# Common browser windows per user agent above, so real shoppers share a few fingerprints.
WINDOWS = {0: [(390, 844), (393, 852), (430, 932)], 1: [(1920, 1080), (1536, 864)],
           2: [(1440, 900), (1512, 982)], 3: [(412, 915), (384, 832)]}
LANGS = ["en-US"] * 8 + ["en-US,es;q=0.9", "en-GB", "es-US"]
VPN_NAME = "Shieldline VPN Ltd"  # fictional consumer VPN provider
VPN_ASN = 65400
BOT_UAS = ["python-requests/2.32.3", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/131.0.0.0 Safari/537.36"]


# Bot profiles built from the tactics on the vendor pages (see README). Each flag drops or
# changes one trace a checkout leaves. Actor names in reports are the profile names.
TACTICS = {
    # Datacenter proxies, request-mode/headless checkout, instant, virtual cards, guest.
    "naive": {"datacenter", "headless"},
    # ISP proxy blocks + instant tasks: what the default `ring` actors do.
    "ispproxy": set(),
    # Same, but with farm accounts: created in bulk by a script, then aged for months.
    "farm": {"aged_accounts", "batch_accounts"},
    # A fresh residential IP per task, so no /24 or network looks crowded.
    "resi": {"residential"},
    # A consumer VPN to mask the IP; its exits are shared with real shoppers all day.
    "vpn": {"vpn", "browser"},
    # Task delays push checkouts minutes past the release, outside the burst window.
    "stagger": {"staggered"},
    # Distinct normal cards, a real browser, no creator code, sizes spread out.
    "clean": {"real_cards", "browser", "no_codes", "size_spread"},
    # Residential IPs + an antidetect browser that randomizes the fingerprint per task.
    "antidetect": {"residential", "antidetect"},
    # Everything at once: nothing left that devguard can see after checkout.
    "stealth": {"residential", "staggered", "aged_accounts", "real_cards", "browser",
                "no_codes", "size_spread", "antidetect", "product_page"},
    # Stealth, but all orders ship to one jigged address (a reseller's warehouse).
    "stealthjig": {"residential", "staggered", "aged_accounts", "real_cards", "browser",
                   "no_codes", "size_spread", "antidetect", "product_page", "one_address"},
}


class Gen:
    def __init__(self, seed: int, email_space: int = 999):
        self.r = random.Random(seed)
        # Fields added later (fingerprints, landing pages, VPN exits) draw from their own
        # generator so every original field of a given seed stays the same.
        self.rx = random.Random(seed * 7919 + 1)
        self.profiles: dict[str, list] = {}
        self.email_space = email_space
        self.n = 0
        self.orders: list[dict] = []

    # ---------- primitives
    def person(self):
        return self.r.choice(FIRST), self.r.choice(LAST)

    def place(self):
        city, state, zp = self.r.choice(CITIES)
        suf = self.r.choice(SUFFIXES)
        return {"house": str(self.r.randint(10, 9999)), "street": self.r.choice(STREETS),
                "suffix": suf, "city": city, "state": state,
                "zip": zp + f"{self.r.randint(0, 99):02d}"}

    def phone(self):
        return f"{self.r.randint(200, 989)}{self.r.randint(200, 999)}{self.r.randint(0, 9999):04d}"

    def email_for(self, first, last):
        sep = self.r.choice(["", ".", "_"])
        return f"{first}{sep}{last}{self.r.randint(1, self.email_space)}@{self.r.choice(FREEMAIL)}".lower()

    def address1(self, pl, *, suffix_variant=0, unit=None, unit_style="Apt"):
        line = f"{pl['house']} {pl['street']} {pl['suffix'][suffix_variant % len(pl['suffix'])]}"
        if unit:
            line += f" #{unit}" if unit_style == "#" else f" {unit_style} {unit}"
        return line

    # ---------- behavior (how the checkout happened)
    def ip(self, subnet=None):
        if subnet:
            return f"{subnet}.{self.r.randint(2, 254)}"
        return f"{self.r.randint(24, 223)}.{self.r.randint(0, 255)}.{self.r.randint(0, 255)}.{self.r.randint(2, 254)}"

    def card(self, bins):
        return {"credit_card_bin": self.r.choice(bins),
                "credit_card_number": f"•••• •••• •••• {self.r.randint(0, 9999):04d}"}

    # ---------- networks (written out as an iptoasn-format table)
    # Private-use ASNs (64512-65534) so nothing here is mistaken for a real network.
    CONSUMER = ["NorthStar Cable", "Pacific Broadband", "Summit Fiber", "Lone Star Telecom",
                "Great Lakes Internet", "Bayview Wireless", "Prairie Net", "Coastal Cable Co",
                "Metro Fiber Networks", "Evergreen Communications"]
    PROXY_ISPS = ["Lakeview Broadband LLC", "Redwood Telecom Inc", "Harbor Point Networks"]
    HOSTING = ["Nimbus Hosting LLC", "Example Data Center Inc"]

    def setup_networks(self):
        self.asn_rows = []          # (lo_int, hi_int, asn, cc, name) for carved blocks
        self.taken = set()          # first three octets already carved
        self.slash8 = {o: (64600 + i % len(self.CONSUMER), self.CONSUMER[i % len(self.CONSUMER)])
                       for i, o in enumerate(range(24, 224))}
        self.proxy_asn = {name: 65000 + i for i, name in enumerate(self.PROXY_ISPS)}
        self.hosting_asn = {name: 65100 + i for i, name in enumerate(self.HOSTING)}
        self.relay_nets = [self.carve(65200, "SYNTH-AKAMAI Private Relay egress") for _ in range(4)]
        self.vpn_nets = [self.carve(self.hosting_asn[self.HOSTING[0]], self.HOSTING[0])]
        # A consumer VPN with exits at home and abroad. Real shoppers use it all day.
        self.vpn_exits = ([self.carve(VPN_ASN, VPN_NAME, "US", rng=self.rx) for _ in range(4)]
                          + [self.carve(VPN_ASN, VPN_NAME, "NL", rng=self.rx) for _ in range(4)])

    def carve(self, asn, name, country="US", rng=None):
        """Assign a fresh /24 to `asn`; returns its 'a.b.c' prefix."""
        r = rng or self.r
        while True:
            net = f"{r.randint(24, 223)}.{r.randint(0, 255)}.{r.randint(0, 255)}"
            if net not in self.taken:
                self.taken.add(net)
                lo = int(ipaddress.ip_address(f"{net}.0"))
                self.asn_rows.append((lo, lo + 255, asn, country, name))
                return net

    def asn_table(self) -> list[str]:
        """Consumer /8s with the carved /24s cut out, as iptoasn TSV lines."""
        carved = sorted(self.asn_rows)
        rows, i = [], 0
        for o in range(24, 224):
            lo, hi = o << 24, (o << 24) + (1 << 24) - 1
            asn, name = self.slash8[o]
            cur = lo
            while i < len(carved) and carved[i][0] <= hi:
                c = carved[i]
                if c[0] > cur:
                    rows.append((cur, c[0] - 1, asn, "US", name))
                rows.append(c)
                cur = c[1] + 1
                i += 1
            if cur <= hi:
                rows.append((cur, hi, asn, "US", name))
        ip = lambda n: str(ipaddress.ip_address(n))
        return [f"{ip(a)}\t{ip(b)}\t{n}\t{cc}\t{nm}" for a, b, n, cc, nm in rows]

    def legit_behavior(self, t, subnet=None):
        if subnet is None:
            roll = self.r.random()
            if roll < 0.03:     # iCloud Private Relay users: many real buyers, few IPs
                subnet = self.r.choice(self.relay_nets)
            elif roll < 0.04:   # real shopper on a commercial VPN (exits from hosting)
                self.r.choice(self.vpn_nets)  # keep the original draw sequence
                subnet = self.rx.choice(self.vpn_exits)
        has_acct = self.r.random() < 0.55
        cust = {}
        if has_acct:
            self.n_cust = getattr(self, "n_cust", 0) + 1
            cust = {"id": 7000000 + self.n_cust, "orders_count": self.r.randint(1, 20),
                    # any time of day, not the order's own time of day N days back
                    "created_at": (t - timedelta(days=self.r.randint(20, 1200),
                                                 seconds=self.rx.randint(0, 86399))).isoformat()}
        return {"client_details": {"browser_ip": self.ip(subnet), "user_agent": self.r.choice(UAS)},
                "customer": cust,
                "discount_codes": [{"code": self.r.choice(CODES)}] if self.r.random() < 0.2 else [],
                "payment_details": self.card(NORMAL_BINS)}

    def emit(self, *, first, last, email, phone, pl, address1, address2="", t, qty, actor, bot,
             beh=None, sku=None, flags=()):
        self.n += 1
        beh = beh or self.legit_behavior(t)
        sku = sku or self.r.choice(SKUS)
        self.orders.append({
            **{k: v for k, v in beh.items() if k != "customer"},
            "id": 5000000 + self.n,
            "created_at": t.isoformat(),
            "email": email,
            "phone": phone,
            "customer": {"first_name": first, "last_name": last, **beh.get("customer", {})},
            "shipping_address": {"first_name": first, "last_name": last, "address1": address1,
                                 "address2": address2, "city": pl["city"],
                                 "province_code": pl["state"], "zip": pl["zip"],
                                 "country_code": "US", "phone": phone},
            "line_items": [{"sku": sku, "variant_id": VARIANT_ID.get(sku) or REGULAR[sku],
                            "quantity": qty}],
            "_truth": {"actor": actor, "is_bot": bot},
        })
        self.browser_and_landing(self.orders[-1], actor, bot, sku, flags)

    # ---------- fingerprint + landing page (own RNG)
    def legit_device(self, ua):
        i = UAS.index(ua) if ua in UAS else self.rx.randrange(len(UAS))
        w, h = self.rx.choice(WINDOWS[i])
        return UAS[i], w, h, self.rx.choice(LANGS)

    def bot_device(self, actor):
        """60% of bot operators reuse one or two browser profiles on every task; the rest
        run an antidetect browser that randomizes them per task."""
        if actor not in self.profiles:
            if self.rx.random() < 0.6:
                # each operator sets its own window size in the bot's browser settings
                self.profiles[actor] = [(self.rx.choice(UAS), self.rx.randint(1000, 1900),
                                         self.rx.randint(600, 1080), "en-US")
                                        for _ in range(self.rx.randint(1, 2))]
            else:
                self.profiles[actor] = []
        pool = self.profiles[actor]
        return self.rx.choice(pool) if pool else None

    def browser_and_landing(self, o, actor, bot, sku, profile_flags=()):
        cd = o["client_details"]
        if "browser_width" not in cd:
            dev = None
            if bot and "antidetect" not in profile_flags:
                dev = self.bot_device(actor)
            if dev is None:
                dev = self.legit_device(cd.get("user_agent"))
            ua, w, h, lang = dev
            if cd.get("user_agent") not in BOT_UAS:   # keep headless/request-mode UAs
                cd["user_agent"] = ua
            cd.update(browser_width=w, browser_height=h, accept_language=lang)
        vid = o["line_items"][0]["variant_id"]
        if bot and "product_page" not in profile_flags and self.rx.random() < 0.7:
            o["landing_site"] = f"/cart/{vid}:{o['line_items'][0]['quantity']}"
            o["referring_site"] = ""
        elif not bot and self.rx.random() < 0.03:  # a creator's shared cart link
            o["landing_site"] = f"/cart/{vid}:1"
            o["referring_site"] = "https://www.instagram.com/"
        else:
            o["landing_site"] = self.rx.choice(["/", f"/products/{(sku or 'item').lower()}"])
            o["referring_site"] = self.rx.choice(["", "https://www.google.com/",
                                                  "https://www.instagram.com/",
                                                  "https://www.tiktok.com/"])

    def legit_time(self):
        roll = self.r.random()
        if roll < 0.04:   # fast humans sitting on the page, refreshing
            return DROP_START + timedelta(seconds=self.r.randint(4, 30))
        if roll < 0.15:   # restock wave
            return RESTOCK + timedelta(seconds=int(self.r.expovariate(1 / 300)))
        return DROP_START + timedelta(seconds=int(self.r.expovariate(1 / 1800)))

    def bot_time(self, retry_share=0.2):
        start = self.r.choice([DROP_START, DROP_START, RESTOCK])
        if self.r.random() < retry_share:   # retried after errors/timeouts
            return start + timedelta(seconds=self.r.randint(10, 90))
        return start + timedelta(seconds=self.r.uniform(0.4, 8))

    def bot_behavior(self, t, pool, code):
        return {"client_details": {
                    "browser_ip": self.ip(self.r.choice(pool) if self.r.random() < 0.75 else None),
                    "user_agent": self.r.choice(BOT_UAS) if self.r.random() < 0.1 else self.r.choice(UAS)},
                "customer": {},  # guest checkout
                "discount_codes": [{"code": code}] if code and self.r.random() < 0.7 else [],
                "payment_details": self.card(VIRTUAL_BINS if self.r.random() < 0.6 else NORMAL_BINS)}

    def proxy_pool(self):
        """ISP proxies are sold in blocks from a few consumer-looking providers, so a pool
        spans a few /24s of one ASN. Some operators use datacenter proxies instead."""
        if self.r.random() < 0.25:
            name = self.r.choice(self.HOSTING)
            asn = self.hosting_asn[name]
        else:
            name = self.r.choice(self.PROXY_ISPS)
            asn = self.proxy_asn[name]
        return [self.carve(asn, name) for _ in range(self.r.randint(1, 3))]

    def campus(self, count):
        """Hard negative: unrelated real students on one university /24."""
        net = self.carve(65300 + self.r.randint(0, 99), "State University Network")
        for i in range(count):
            f, l = self.person()
            pl = self.place()
            t = self.legit_time()
            self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(), pl=pl,
                      address1=self.address1(pl), t=t, qty=1, actor=f"campus-{i}", bot=False,
                      beh=self.legit_behavior(t, subnet=net))

    def ring(self, idx, n_orders):
        """Hard positive: every order uses a different real-looking identity and address
        (friends', 'drop' addresses), so identity linking finds nothing. Only behavior is left."""
        pool, sku = self.proxy_pool(), self.r.choice(SKUS)
        code = self.r.choice(CODES[1:3])
        for _ in range(n_orders):
            f, l = self.person()
            pl = self.place()
            t = self.bot_time()
            self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(), pl=pl,
                      address1=self.address1(pl), t=t, qty=self.r.choice([1, 2]),
                      actor=f"ring-{idx}", bot=True, beh=self.bot_behavior(t, pool, code),
                      sku=sku if self.r.random() < 0.8 else None)

    # ---------- bot tactics, one evasion at a time
    def tactic_ring(self, profile: str, idx: int, n_orders: int):
        """A ring that runs one of the TACTICS profiles. Every flag removes one signal, so
        the report shows which tactic gets past which check (and that `stealth` gets past
        all of them: post-checkout data alone can't catch a careful operator)."""
        f_ = TACTICS[profile]
        if "datacenter" in f_:
            name = self.r.choice(self.HOSTING)
            pool = [self.carve(self.hosting_asn[name], name) for _ in range(2)]
        else:
            pool = self.proxy_pool()
        sku, code = self.r.choice(SKUS), self.r.choice(CODES[1:3])
        drop_pl = self.place()
        unit = str(self.r.randint(1, 30))
        farm_made = (DROP_START - timedelta(days=self.rx.randint(30, 300))).replace(minute=0)
        for _ in range(n_orders):
            start = self.r.choice([DROP_START, DROP_START, RESTOCK])
            if "staggered" in f_:   # task delays spread checkouts past the release burst
                t = start + timedelta(seconds=self.r.uniform(150, 1500))
            else:
                t = self.bot_time()
            if "residential" in f_:  # rotating residential proxies: a new home IP per task
                ip = self.ip(None)
            elif "vpn" in f_:        # a consumer VPN, exits shared with real users
                ip = self.ip(self.rx.choice(self.vpn_exits))
            else:
                ip = self.ip(self.r.choice(pool))
            if "headless" in f_:
                ua = self.r.choice(BOT_UAS)
            elif "browser" in f_:
                ua = self.r.choice(UAS)
            else:
                ua = self.r.choice(BOT_UAS) if self.r.random() < 0.1 else self.r.choice(UAS)
            cust = {}
            if "aged_accounts" in f_:  # account farm: bought or warmed-up old accounts
                self.n_cust = getattr(self, "n_cust", 0) + 1
                made = t - timedelta(days=self.r.randint(30, 400),
                                     seconds=self.rx.randint(0, 86399))
                if "batch_accounts" in f_:  # created in bulk by a script, then aged
                    made = farm_made + timedelta(seconds=self.rx.randint(0, 540))
                cust = {"id": 7000000 + self.n_cust, "orders_count": self.r.randint(1, 8),
                        "created_at": made.isoformat()}
            if "real_cards" in f_:
                pay = self.card(NORMAL_BINS)
            else:
                pay = self.card(VIRTUAL_BINS if self.r.random() < 0.6 else NORMAL_BINS)
            codes = [] if "no_codes" in f_ else ([{"code": code}] if self.r.random() < 0.7 else [])
            beh = {"client_details": {"browser_ip": ip, "user_agent": ua}, "customer": cust,
                   "discount_codes": codes, "payment_details": pay}
            f, l = self.person()
            if "one_address" in f_:   # everything ships to one warehouse, jigged
                a1 = (("".join(self.r.choices(string.ascii_uppercase, k=3)) + " ")
                      if self.r.random() < 0.5 else "") + self.address1(
                    drop_pl, suffix_variant=self.r.randint(0, 2), unit=unit,
                    unit_style=self.r.choice(["Apt", "#", "Unit"]))
                pl = drop_pl
            else:
                pl = self.place()
                a1 = self.address1(pl)
            self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(), pl=pl,
                      address1=a1, t=t, qty=self.r.choice([1, 2]), actor=f"{profile}-{idx}",
                      bot=True, beh=beh, flags=f_,
                      sku=None if "size_spread" in f_ else (sku if self.r.random() < 0.8 else None))

    def background(self, count):
        """Ordinary orders in the 24h before the drop (everyday catalog). A live store's
        window always holds these, and they show which networks and browser fingerprints
        are everyday traffic before the release burst starts. Drawn from the separate
        generator so the drop itself is unchanged."""
        main, self.r = self.r, self.rx
        try:
            for i in range(count):
                f, l = self.person()
                pl = self.place()
                t = DROP_START - timedelta(seconds=self.r.uniform(60, 24 * 3600))
                self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(),
                          pl=pl, address1=self.address1(pl), t=t, qty=1,
                          actor=f"regular-{i}", bot=False, sku=self.r.choice(list(REGULAR)))
        finally:
            self.r = main

    # ---------- legit shoppers
    def legit(self, count):
        for i in range(count):
            f, l = self.person()
            pl = self.place()
            unit = str(self.r.randint(1, 40)) if self.r.random() < 0.25 else None
            self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(), pl=pl,
                      address1=self.address1(pl, suffix_variant=self.r.randint(0, 1), unit=unit),
                      t=self.legit_time(), qty=self.r.choice([1, 1, 1, 2]),
                      actor=f"legit-{i}", bot=False)

    def households(self, count):
        """2 family members, same address, each buys for themselves. Legit, but linked."""
        for i in range(count):
            _, l = self.person()
            pl = self.place()
            for _ in range(2):
                f = self.r.choice(FIRST)
                self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(), pl=pl,
                          address1=self.address1(pl, suffix_variant=self.r.randint(0, 1)),
                          t=self.legit_time(), qty=1, actor=f"house-{i}", bot=False)

    def buildings(self, count):
        """Neighbours: same house number and street, different units. Must NOT be linked."""
        for i in range(count):
            pl = self.place()
            for k in range(3):
                f, l = self.person()
                self.emit(first=f, last=l, email=self.email_for(f, l), phone=self.phone(), pl=pl,
                          address1=self.address1(pl, unit=str(100 + k * 10 + self.r.randint(1, 9)),
                                                 unit_style=self.r.choice(["Apt", "#", "Unit"])),
                          t=self.legit_time(), qty=1, actor=f"bldg-{i}-{k}", bot=False)

    # ---------- resellers
    def typo(self, s):
        if len(s) < 4:
            return s
        i = self.r.randint(1, len(s) - 2)
        return s[:i] + s[i + 1] + s[i] + s[i + 2:] if self.r.random() < 0.5 else s[:i] + s[i + 1:]

    def reseller(self, idx, n_orders, sophistication):
        actor = f"reseller-{idx}"
        drops = [self.place() for _ in range(1 if sophistication < 2 else 3)]
        base_unit = str(self.r.randint(1, 30)) if self.r.random() < 0.4 else None
        bf, bl = self.person()
        base_local = f"{bf}{bl}{self.r.randint(10, 99)}".lower()
        catchall = f"{''.join(self.r.choices(string.ascii_lowercase, k=7))}.com"
        base_phone = self.phone()
        pool, locked_sku = self.proxy_pool(), self.r.choice(SKUS)
        code = self.r.choice(CODES[1:3]) if self.r.random() < 0.6 else None
        for k in range(n_orders):
            pl = self.r.choice(drops)
            f, l = self.person()
            street = pl["street"] if self.r.random() < 0.6 else self.typo(pl["street"])
            p2 = dict(pl, street=street)
            a1 = self.address1(p2, suffix_variant=self.r.randint(0, 2),
                               unit=base_unit if self.r.random() < 0.7 else None,
                               unit_style=self.r.choice(["Apt", "#", "Unit", "Ste"]))
            if self.r.random() < 0.5:  # classic jig: random letters before the house number
                a1 = "".join(self.r.choices(string.ascii_uppercase, k=3)) + " " + a1
            a2 = self.r.choice(["", "", "Attn Receiving", f"Rm {self.r.randint(1, 9)}"])
            em_mode = self.r.random()
            if em_mode < 0.35:     # gmail dot trick
                loc = list(base_local)
                for _ in range(self.r.randint(1, 3)):
                    loc.insert(self.r.randint(1, len(loc) - 1), ".")
                email = "".join(loc).replace("..", ".") + "@gmail.com"
            elif em_mode < 0.6:    # plus tag
                email = f"{base_local}+{self.r.randint(1, 9999)}@gmail.com"
            elif em_mode < 0.85:   # catch-all domain
                email = f"{f}{l}{self.r.randint(1, 99)}@{catchall}".lower()
            else:                  # fresh throwaway, unlinkable by email
                email = self.email_for(f, l)
            phone = base_phone if self.r.random() < 0.3 else self.phone()
            if phone == base_phone and self.r.random() < 0.5:
                phone = f"+1 ({phone[:3]}) {phone[3:6]}-{phone[6:]}"
            t = self.bot_time()
            self.emit(first=f, last=l, email=email, phone=phone, pl=pl, address1=a1,
                      address2=a2, t=t, qty=self.r.choice([1, 2]), actor=actor, bot=True,
                      beh=self.bot_behavior(t, pool, code),
                      sku=locked_sku if self.r.random() < 0.8 else None)


def generate(seed: int = 7, legit: int = 3000, households: int = 150, buildings: int = 60,
             resellers: int = 15, rings: int = 5, campuses: int = 3,
             tactics: dict[str, int] | None = None, tactic_orders: tuple[int, int] = (8, 40),
             email_space: int = 999, background: int = 0) -> tuple[list[dict], dict, list[str]]:
    """Returns (orders, drop_config_dict, asn_table_lines).
    `tactics` maps a TACTICS profile to how many rings run it."""
    g = Gen(seed, email_space)
    g.setup_networks()
    g.legit(legit)
    g.households(households)
    g.buildings(buildings)
    for _ in range(campuses):
        g.campus(g.r.randint(5, 12))
    for i in range(resellers):
        g.reseller(i, n_orders=g.r.randint(4, 30), sophistication=g.r.randint(0, 2))
    for i in range(rings):
        g.ring(i, n_orders=g.r.randint(8, 40))
    for profile, count in (tactics or {}).items():
        for i in range(count):
            g.tactic_ring(profile, i, n_orders=g.r.randint(*tactic_orders))
    g.background(background)
    g.r.shuffle(g.orders)
    drop = {"go_live": DROP_START.isoformat(), "restocks": [RESTOCK.isoformat()],
            "limited_variants": [str(v) for v in VARIANT_ID.values()],
            "virtual_card_bins": VIRTUAL_BINS, "per_customer_limit": 2,
            "asn_db": "ip2asn-synth.tsv"}
    return g.orders, drop, g.asn_table()
