"""Canonicalize the identity fields resellers vary ("jig") to slip past per-customer limits.

Everything here is pure stdlib so the project runs anywhere. For production-grade
address parsing, swap `parse_address` for libpostal (pypostal) and keep the same output shape.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# ---------------------------------------------------------------- email

# Providers that ignore dots in the local part.
DOT_INSENSITIVE = {"gmail.com", "googlemail.com"}
DOMAIN_ALIASES = {"googlemail.com": "gmail.com"}
# Separators providers treat as "sub-address" tags: john+drop1@ / john-drop1@ (yahoo uses '-').
PLUS_TAG = {"gmail.com": "+", "outlook.com": "+", "hotmail.com": "+", "icloud.com": "+",
            "proton.me": "+", "protonmail.com": "+", "fastmail.com": "+", "yahoo.com": "-"}

FREEMAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "aol.com",
            "proton.me", "protonmail.com", "live.com", "msn.com", "me.com", "mail.com",
            "fastmail.com", "gmx.com", "zoho.com"}


@dataclass(frozen=True)
class Email:
    raw: str
    canonical: str
    domain: str
    local: str
    was_altered: bool  # canonical differs from the lowercased raw (dots/tags stripped)


def normalize_email(raw: str | None) -> Email | None:
    if not raw or "@" not in raw:
        return None
    raw_l = raw.strip().lower()
    local, _, domain = raw_l.rpartition("@")
    domain = DOMAIN_ALIASES.get(domain, domain)
    sep = PLUS_TAG.get(domain, "+")
    if sep in local:
        local = local.split(sep, 1)[0]
    if domain in DOT_INSENSITIVE:
        local = local.replace(".", "")
    canonical = f"{local}@{domain}"
    return Email(raw_l, canonical, domain, local, canonical != raw_l)


# ---------------------------------------------------------------- phone

def normalize_phone(raw: str | None) -> str | None:
    """Keep the last 10 digits (NANP). Good enough for matching; use phonenumbers lib for intl."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7:
        return None
    return digits[-10:]


# ---------------------------------------------------------------- name

def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def normalize_name(first: str | None, last: str | None) -> str:
    s = _ascii(f"{first or ''} {last or ''}").lower()
    s = re.sub(r"[^a-z ]", " ", s)
    return " ".join(s.split())


# ---------------------------------------------------------------- address

SUFFIX = {
    "street": "st", "str": "st", "st": "st", "avenue": "ave", "av": "ave", "ave": "ave",
    "road": "rd", "rd": "rd", "drive": "dr", "drv": "dr", "dr": "dr", "boulevard": "blvd",
    "blvd": "blvd", "lane": "ln", "ln": "ln", "court": "ct", "ct": "ct", "place": "pl",
    "pl": "pl", "circle": "cir", "cir": "cir", "parkway": "pkwy", "pkwy": "pkwy",
    "highway": "hwy", "hwy": "hwy", "terrace": "ter", "ter": "ter", "way": "way",
    "trail": "trl", "trl": "trl", "square": "sq", "sq": "sq",
}
DIRECTION = {"north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne",
             "northwest": "nw", "southeast": "se", "southwest": "sw",
             "n": "n", "s": "s", "e": "e", "w": "w", "ne": "ne", "nw": "nw", "se": "se", "sw": "sw"}
UNIT_WORDS = {"apt", "apartment", "unit", "ste", "suite", "#", "no", "rm", "room", "fl",
              "floor", "bldg", "building", "lot", "spc", "space", "dept"}
HOUSE_RE = re.compile(r"^\d+[a-z]?$")


@dataclass
class Address:
    raw: str
    house: str = ""
    street_core: str = ""          # street name without suffix/direction, e.g. "main"
    suffix: str = ""
    unit: str = ""
    zip5: str = ""
    junk_tokens: list[str] = field(default_factory=list)  # tokens before the house number

    @property
    def block_key(self) -> tuple[str, str]:
        return (self.zip5, self.house)

    @property
    def has_junk(self) -> bool:
        return bool(self.junk_tokens)


def _tokens(s: str) -> list[str]:
    s = _ascii(s).lower().replace("#", " # ")
    s = re.sub(r"[^a-z0-9# ]", " ", s)
    return s.split()


def _unit_from(tokens: list[str]) -> tuple[str, list[str]]:
    """Return (unit, tokens_before_unit). '#4', 'apt 4', 'unit 4b', 'ste. 200' -> '4'."""
    for i, t in enumerate(tokens):
        if t in UNIT_WORDS:
            rest = [x for x in tokens[i + 1:] if x not in UNIT_WORDS]
            return (rest[0] if rest else ""), tokens[:i]
    return "", tokens


def parse_address(addr: dict | None) -> Address | None:
    """`addr` uses Shopify's shipping_address field names (address1, address2, zip, ...)."""
    if not addr:
        return None
    line1 = addr.get("address1") or ""
    line2 = addr.get("address2") or ""
    a = Address(raw=f"{line1} | {line2}".strip(" |"))
    a.zip5 = re.sub(r"\D", "", addr.get("zip") or "")[:5]

    toks = _tokens(line1)
    # House number = first token that looks like one. Anything before it is a jig prefix
    # ("XKQ 123 Main St") or a care-of line people rarely put in address1.
    hi = next((i for i, t in enumerate(toks) if HOUSE_RE.match(t)), None)
    if hi is None:
        a.street_core = " ".join(toks)
        return a
    a.junk_tokens = toks[:hi]
    a.house = toks[hi]
    unit, street = _unit_from(toks[hi + 1:])
    if not unit:
        unit, _ = _unit_from(_tokens(line2))
        if not unit:
            # bare line2 like "4B" counts as a unit; words like "attn" do not
            l2 = _tokens(line2)
            if len(l2) == 1 and re.match(r"^\d+[a-z]?$|^[a-z]$", l2[0]):
                unit = l2[0]
    a.unit = unit.lstrip("0") or unit

    core = [t for t in street if t not in DIRECTION]
    # Only the last word is a suffix, so "Court St" keeps "court" as its name.
    if len(core) >= 2 and core[-1] in SUFFIX:
        a.suffix = SUFFIX[core[-1]]
        core = core[:-1]
    a.street_core = " ".join(core)
    return a
