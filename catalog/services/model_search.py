"""Search-only model normalization; never changes catalog identity or matching."""

import re
from dataclasses import dataclass
from decimal import Decimal

from catalog.profiles import BRAND_ALIASES, PROFILES, normalize_text
from catalog.services.search_aliases import (
    BRAND_GROUPS,
    MODEL_ALIASES,
    normalize_search_brand,
)

_CAPACITY = re.compile(r"(?<![\w.])(\d+(?:[.٫]\d+)?)\s*(gb|گیگابایت|گیگ|tb|ترابایت|ترا)(?!\w)")
_IPHONE_REGION = re.compile(r"(?<!\w)(za|zp|ch|ll|hn|kh|j|b|x)\s*[/]?\s*a(?!\w)")
_IPHONE_HARDWARE = re.compile(r"(?<!\w)a\s*\d{4}(?!\w)")


def model_tokens(text, *, strip_region=False):
    text = normalize_text(text)
    text = re.sub(r"(?<!\w)[45]\s*g(?!\w)", " ", text)
    if re.search(r"iphone|آیفون|ایفون|آی فون", text):
        text = _IPHONE_REGION.sub(" " if strip_region else r" \1a ", text)
        if strip_region:
            text = _IPHONE_HARDWARE.sub(" ", text)
    text = text.replace("+", " plus ")
    text = re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", text)
    for alias, replacement in sorted(MODEL_ALIASES.items(), key=lambda item: -len(item[0])):
        text = re.sub(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", replacement, text)
    return tuple(re.findall(r"[^\W\d_]+|\d+", text))


def query_storage(text):
    match = _CAPACITY.search(text)
    if not match:
        return None
    amount = Decimal(match[1].replace("٫", "."))
    if match[2] in {"tb", "ترابایت", "ترا"}:
        amount *= 1024
    return int(amount) if 0 < amount <= 1_000_000 and amount == amount.to_integral_value() else None


@dataclass(frozen=True)
class ModelQuery:
    tokens: tuple
    brand: str = ""
    network: str = ""

    @property
    def region_requested(self):
        model = " ".join(self.tokens)
        return self.tokens[0] == "iphone" and bool(
            _IPHONE_REGION.search(model) or _IPHONE_HARDWARE.search(model)
        )

    def matches(self, product):
        if self.brand and normalize_search_brand(product.brand) != self.brand:
            return False
        if self.network and self.network not in re.sub(
            r"\s+", "", normalize_text(f"{product.model} {product.attributes.get('network', '')}")
        ):
            return False
        tokens = model_tokens(product.model, strip_region=not self.region_requested)
        # Allow a missing family prefix (A57 -> Galaxy A57), but never an
        # unrequested suffix (iPhone 13 -> iPhone 13 Pro / Pro Max).
        exact = len(tokens) >= len(self.tokens) and tokens[-len(self.tokens) :] == self.tokens
        # A generation query names a family for configurable computers/consoles,
        # whose model fields also carry edition, CPU, case size or regional codes.
        families = {
            "playstation",
            "macbook",
            "ideapad",
            "thinkpad",
            "vivobook",
            "zenbook",
            "victus",
            "legion",
            "nitro",
            "aspire",
            "watch",
            "ipad",
            "airpods",
            "eos",
            "lumix",
            "alpha",
        }
        family = self.tokens[0] in families or self.tokens[:2] in {
            ("galaxy", "buds"),
            ("redmi", "buds"),
            ("galaxy", "tab"),
        }
        return exact or (family and tokens[: len(self.tokens)] == self.tokens)

    def related(self, product):
        if self.brand and normalize_search_brand(product.brand) != self.brand:
            return False
        tokens = model_tokens(product.model)
        first_number = next(i for i, token in enumerate(self.tokens) if token.isdigit())
        family = self.tokens[:first_number]
        return (
            bool(family)
            and any(token.isdigit() for token in tokens)
            and all(token in tokens for token in family)
        )

    def alternative_rank(self, product):
        requested_number = int(next(token for token in self.tokens if token.isdigit()))
        candidate_number = int(
            next(token for token in model_tokens(product.model) if token.isdigit())
        )
        return (abs(requested_number - candidate_number), -product.rank, product.pk)


def model_query(terms, *, catalog_brands=()):
    text = _CAPACITY.sub(" ", terms)
    brands = (
        set(BRAND_GROUPS)
        | set(BRAND_ALIASES.values())
        | {normalize_search_brand(brand) for brand in catalog_brands}
    ) - {"poco"}
    words = text.split()
    brand = next((word for word in words if word in brands), "")
    ignored = brands | {"گوشی", "موبایل", "مدل", "phone", "smartphone", "حافظه", "ظرفیت"}
    for profile in PROFILES.values():
        ignored.update(normalize_text(profile["name"]).split())
    tokens = model_tokens(" ".join(word for word in words if word not in ignored))
    if not any(token.isdigit() for token in tokens) or not any(
        re.fullmatch(r"[a-z]+", token) for token in tokens
    ):
        return None
    network = re.search(r"(?<!\w)([45])\s*g(?!\w)", text)
    return ModelQuery(tokens, brand, network.group(1) + "g" if network else "")


class SearchResults(list):
    def __init__(self, products=(), *, model_query=False, alternatives=(), source_offers=()):
        super().__init__(products)
        self.model_query = model_query
        self.alternatives = list(alternatives)
        self.source_offers = list(source_offers)
