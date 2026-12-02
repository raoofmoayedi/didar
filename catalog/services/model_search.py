"""Search-only model normalization; never changes catalog identity or matching."""

import re
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property, lru_cache

from catalog.macbook import apple_silicon_chip
from catalog.profiles import BRAND_ALIASES, PROFILES, UNKNOWN, normalize_text
from catalog.services.search_aliases import (
    BRAND_GROUPS,
    MODEL_ALIASES,
    normalize_search_brand,
)

_CAPACITY = re.compile(r"(?<![\w.])(\d+(?:[.٫]\d+)?)\s*(gb|گیگابایت|گیگ|tb|ترابایت|ترا)(?!\w)")
_IPHONE_REGION = re.compile(r"(?<!\w)(za|zp|ch|ll|hn|kh|j|b|x)\s*[/]?\s*a(?!\w)")
_IPHONE_HARDWARE = re.compile(r"(?<!\w)a\s*\d{4}(?!\w)")
_MODEL_ALIASES = re.compile(
    r"(?<!\w)(?:"
    + "|".join(map(re.escape, sorted(MODEL_ALIASES, key=len, reverse=True)))
    + r")(?!\w)"
)
_MACBOOK_QUERY = re.compile(r"macbook(?: (air|pro))? (m[1-9][0-9]?)(?: (pro|max))?")
_MACBOOK_SHORT_QUERY = re.compile(r"(?:air|pro) m[1-9][0-9]?(?: (?:pro|max))?")
_MACBOOK_REVERSED_AIR = re.compile(r"(m[1-9][0-9]?) air")
_MACBOOK_FAMILY = re.compile(r"(?<!\w)macbook(?: (air|pro))?(?!\w)")
_MACBOOK_CHIP = re.compile(r"(?<!\w)m[1-9][0-9]?(?: (?:pro|max))?(?!\w)")
_NON_LAPTOP = re.compile(
    r"\b(?:case|cover|charger|skin|protector|replacement)\b|قاب|کاور|شارژر|محافظ|کیف"
)
_BASIC_PHONE = re.compile(r"(?<!\w)(?:دکمه ای|کلیدی|غیر هوشمند|feature phone|keypad)(?!\w)")
_MODEL_MODIFIERS = {"pro", "max", "plus", "mini", "ultra", "fe", "lite", "neo", "prime", "s", "t"}
_TRAILING_SPEC_WORDS = {
    "gb",
    "tb",
    "ram",
    "storage",
    "capacity",
    "dual",
    "single",
    "sim",
    "ch",
    "za",
    "hn",
    "ll",
    "a",
    "new",
    "used",
    "refurbished",
}
_TRAILING_CAPACITIES = {"32", "64", "128", "256", "512", "1024", "2048"}


def smartphone_relevance(product):
    """Rank explicit smartphone searches, excluding clearly basic handsets."""
    if product.category.slug != "phone":
        return 0
    title = normalize_text(product.title)
    if _BASIC_PHONE.search(title):
        return None
    specs = product.attributes
    ram, storage = specs.get("ram_gb"), specs.get("storage_gb")
    screen = specs.get("screen_inches")
    if (
        type(ram) in (int, float)
        and type(storage) in (int, float)
        and 0 < ram <= 0.25
        and 0 < storage <= 0.25
    ):
        return None
    if (
        type(screen) in (int, float)
        and screen >= 4
        and type(storage) in (int, float)
        and storage >= 8
    ):
        return 1
    if type(screen) in (int, float) and 0 < screen <= 3 and specs.get("network") == "2g":
        return -1
    return 0


def model_tokens(text, *, strip_region=False):
    text = normalize_text(text)
    return _model_tokens(text, strip_region)


@lru_cache(maxsize=8192)
def _model_tokens(text, strip_region):
    text = re.sub(r"(?<!\w)[45]\s*g(?!\w)", " ", text)
    if re.search(r"iphone|آیفون|ایفون|آی فون", text):
        text = _IPHONE_REGION.sub(" " if strip_region else r" \1a ", text)
        if strip_region:
            text = _IPHONE_HARDWARE.sub(" ", text)
    text = text.replace("+", " plus ")
    text = re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", text)
    text = _MODEL_ALIASES.sub(lambda match: MODEL_ALIASES[match[0]], text)
    return tuple(re.findall(r"[^\W\d_]+|\d+", text))


def query_storage(text):
    match = _CAPACITY.search(text)
    if not match:
        return None
    amount = Decimal(match[1].replace("٫", "."))
    if match[2] in {"tb", "ترابایت", "ترا"}:
        amount *= 1024
    return int(amount) if 0 < amount <= 1_000_000 and amount == amount.to_integral_value() else None


def without_storage(text):
    return _CAPACITY.sub(" ", text).strip()


def model_fragment_matches(wanted, tokens):
    """Match whole model tokens while preserving a specific variant suffix."""
    for start in range(len(tokens) - len(wanted) + 1):
        end = start + len(wanted)
        if tokens[start:end] != wanted:
            continue
        if end == len(tokens):
            return True
        following = tokens[end]
        if following in _MODEL_MODIFIERS:
            continue
        if following.isdigit() and following not in _TRAILING_CAPACITIES:
            continue
        if following.isascii() and following.isalpha() and following not in _TRAILING_SPEC_WORDS:
            continue
        return True
    return False


@dataclass(frozen=True)
class ModelQuery:
    tokens: tuple
    brand: str = ""
    network: str = ""

    @cached_property
    def region_requested(self):
        model = " ".join(self.tokens)
        return self.tokens[0] == "iphone" and bool(
            _IPHONE_REGION.search(model) or _IPHONE_HARDWARE.search(model)
        )

    @cached_property
    def macbook(self):
        text = re.sub(r"\bm (\d+)\b", r"m\1", " ".join(self.tokens))
        return _MACBOOK_QUERY.fullmatch(text)

    def matches_macbook(self, product):
        family, generation, tier = self.macbook.groups()
        if product.category.slug != "laptop" or normalize_search_brand(product.brand) not in {
            "apple",
            *UNKNOWN,
        }:
            return False
        if {"cpu", "model"}.intersection(product.attributes.get("identity_conflicts") or ()):
            return False
        title = " ".join(model_tokens(product.title))
        model = " ".join(model_tokens(product.model))
        names = [match for text in (title, model) if (match := _MACBOOK_FAMILY.search(text))]
        families = {match[1] for match in names if match[1]}
        if not names or len(families) > 1 or (family and family not in families):
            return False
        if _NON_LAPTOP.search(title):
            return False
        chip = normalize_text(product.attributes.get("cpu"))
        if chip in UNKNOWN:
            observed = {
                value
                for text in (title, model)
                for value in _MACBOOK_CHIP.findall(re.sub(r"\bm (\d+)\b", r"m\1", text))
            }
            if len(observed) != 1:
                return False
            chip = observed.pop()
        return apple_silicon_chip(chip) and (
            chip == f"{generation} {tier}" if tier else chip.split()[0] == generation
        )

    def matches(self, product):
        if self.brand and normalize_search_brand(product.brand) != self.brand:
            return False
        if self.macbook:
            return self.matches_macbook(product)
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
        if exact or (family and tokens[: len(self.tokens)] == self.tokens):
            return True
        if model_fragment_matches(self.tokens, tokens):
            return True
        # A selected manufacturer part can be the canonical model field. Its
        # own title is a search alias, while conflicting model evidence is not.
        part = normalize_text(product.attributes.get("part_number"))
        if (
            part not in UNKNOWN
            and part == normalize_text(product.model)
            and "model" not in product.attributes.get("identity_conflicts", [])
        ):
            return model_fragment_matches(
                self.tokens, model_tokens(product.title, strip_region=not self.region_requested)
            )
        return False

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


def model_query(terms, *, catalog_brands=(), category=""):
    text = without_storage(terms)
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
    # A family name followed by an Apple Silicon generation is a common
    # notebook shorthand. Explicit tablet/other-brand searches keep their scope.
    if category in {"", "laptop"} and brand in {"", "apple"}:
        short_model = re.sub(r"\bm (\d+)\b", r"m\1", " ".join(tokens))
        if _MACBOOK_SHORT_QUERY.fullmatch(short_model):
            tokens = ("macbook", *tokens)
        elif reversed_air := _MACBOOK_REVERSED_AIR.fullmatch(short_model):
            tokens = ("macbook", "air", "m", reversed_air[1][1:])
    if not any(token.isdigit() for token in tokens) or not any(
        re.fullmatch(r"[a-z]+", token) for token in tokens
    ):
        return None
    network = re.search(r"(?<!\w)([45])\s*g(?!\w)", text)
    return ModelQuery(tokens, brand, network.group(1) + "g" if network else "")


def model_expansion_candidates(requested, observed_models):
    """Find bounded, catalog-observed expansions of a partial model name.

    Missing words may fill gaps in the family name. Model digits and an
    explicitly selected edition are preserved, including when a model chooses
    between candidates.
    """
    wanted = requested.tokens
    numbers = tuple(token for token in wanted if token.isdigit())
    candidates = {}
    if not numbers or requested.macbook:
        return []
    for raw_brand, raw_model in observed_models:
        brand = normalize_search_brand(raw_brand)
        if brand in UNKNOWN or (requested.brand and brand != requested.brand):
            continue
        tokens = model_tokens(raw_model, strip_region=not requested.region_requested)
        if not len(wanted) < len(tokens) <= len(wanted) + 3:
            continue
        if tuple(token for token in tokens if token.isdigit()) != numbers:
            continue
        # The last provided token must still select the requested edition.
        # A query such as 'iPhone 13' cannot be expanded to 'iPhone 13 Pro'.
        if wanted[-1] != tokens[-1]:
            continue
        remaining = iter(tokens)
        if not all(any(candidate == token for candidate in remaining) for token in wanted):
            continue
        expansion = ModelQuery(tokens, brand, requested.network)
        candidates.setdefault((brand, tokens), expansion)
    return sorted(
        candidates.values(), key=lambda item: (len(item.tokens), item.brand, item.tokens)
    )[:7]


class SearchResults(list):
    def __init__(self, products=(), *, model_query=False, alternatives=(), source_offers=()):
        super().__init__(products)
        self.model_query = model_query
        self.alternatives = list(alternatives)
        self.source_offers = list(source_offers)
        self.effective_sort = "relevance"
