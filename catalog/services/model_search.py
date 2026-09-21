"""Search-only model normalization; never changes catalog identity or matching."""

import re
from dataclasses import dataclass

from catalog.profiles import BRAND_ALIASES, PROFILES, normalize_brand, normalize_text

_ALIASES = {
    "آیفون": "iphone",
    "ایفون": "iphone",
    "آی فون": "iphone",
    "گلکسی": "galaxy",
    "گالکسی": "galaxy",
    "ردمی": "redmi",
    "پوکو": "poco",
    "پرو": "pro",
    "مکس": "max",
    "اولترا": "ultra",
    "پلاس": "plus",
    "نوت": "note",
    "پرومکس": "pro max",
    "promax": "pro max",
}
_CAPACITY = re.compile(r"(?<!\w)(\d+)\s*(?:gb|گیگابایت|گیگ)(?!\w)")


def model_tokens(text, *, strip_region=False):
    text = normalize_text(text)
    text = re.sub(r"(?<!\w)[45]\s*g(?!\w)", " ", text)
    if strip_region and re.search(r"iphone|آیفون|ایفون|آی فون", text):
        text = re.sub(r"(?<!\w)a\d{4}(?!\w)", " ", text)
    text = text.replace("+", " plus ")
    text = re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", text)
    for alias, replacement in sorted(_ALIASES.items(), key=lambda item: -len(item[0])):
        text = re.sub(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", replacement, text)
    return tuple(re.findall(r"[^\W\d_]+|\d+", text))


def query_storage(text):
    match = _CAPACITY.search(text)
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class ModelQuery:
    tokens: tuple
    brand: str = ""
    network: str = ""

    def matches(self, product):
        if self.brand and normalize_brand(product.brand) != self.brand:
            return False
        if self.network and self.network not in re.sub(
            r"\s+", "", normalize_text(f"{product.model} {product.attributes.get('network', '')}")
        ):
            return False
        region_requested = any(
            token == "a"
            and index + 1 < len(self.tokens)
            and self.tokens[index + 1].isdigit()
            and len(self.tokens[index + 1]) == 4
            for index, token in enumerate(self.tokens)
        )
        tokens = model_tokens(product.model, strip_region=not region_requested)
        # Allow a missing family prefix (A57 -> Galaxy A57), but never an
        # unrequested suffix (iPhone 13 -> iPhone 13 Pro / Pro Max).
        return len(tokens) >= len(self.tokens) and tokens[-len(self.tokens) :] == self.tokens

    def related(self, product):
        if self.brand and normalize_brand(product.brand) != self.brand:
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
    brands = set(BRAND_ALIASES.values()) | {normalize_brand(brand) for brand in catalog_brands}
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
