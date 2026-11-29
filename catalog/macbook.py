"""Normalize explicit Apple retail MacBook titles and part numbers."""

import re

from .profiles import normalize_text

_PART = r"m[a-z0-9]{3}[0-9](?:[a-z0-9]{2}/a)?"
_CHIP = r"m[1-9][0-9]?(?:\s+(?:pro|max))?"
_FAMILY = re.compile(r"\bmac\s*book\b|مک[\s‌-]*بوک")
_NON_RETAIL = re.compile(
    r"\b(?:cto|bto|refurbished|used|open[ -]box|bundle|custom|upgraded|"
    r"charger|case|skin|cover|replacement|touch[ -]lcd|touchscreen)\b|"
    r"استوک|کارکرده|دست[\s‌-]*دوم|اپن[\s‌-]*باکس|باندل|سفارشی|ارتقا|"
    r"شارژر|کاور|محافظ|کیف|صفحه[\s‌-]*تاچ"
)
_CAPACITY = re.compile(r"(?<![a-z0-9.])([0-9]+)\s*(gb|tb|گیگ(?:ا\s*بایت)?|ترابایت)(?![a-z])")
_RAM_LABEL = r"(?:ram|رم|unified\s+memory|حافظه\s+یکپارچه)"
_DISK_LABEL = r"(?:ssd|storage|حافظه\s+داخلی|حافظه(?!\s+(?:رم|یکپارچه)))"
_CORE_PAIR = re.compile(
    r"(?<!\w)([0-9]{1,2})\s*c\s*/\s*([0-9]{1,2})\s*c\b|"
    r"(?<!\w)([0-9]{1,2})\s*-\s*([0-9]{1,2})\s*cores?\b"
)
_FINISHES = {
    "space black": r"(?:space[ -]+)?black|مشکی(?: فضایی)?|سیاه",
    "silver": r"silver|نقره[ -]*ای|نقره ای",
    "space gray": r"(?:space[ -]+)?gr[ae]y|خاکستری(?: فضایی)?|طوسی",
    "midnight": r"midnight|میدنایت|مید نایت",
    "starlight": r"starlight|استارلایت|استار لایت",
    "sky blue": r"sky[ -]+blue|آبی آسمانی",
    "gold": r"gold|طلایی",
}


def macbook_finishes(*labels):
    """Collect known finish names from the selected product title or color label."""
    labels = [normalize_text(label) for label in labels if label]
    return {
        name
        for name, aliases in _FINISHES.items()
        if any(re.search(rf"(?<!\w)(?:{aliases})(?!\w)", label) for label in labels)
    }


def apple_retail_part(value):
    value = normalize_text(value)
    return value if re.fullmatch(_PART, value) else ""


def apple_silicon_chip(value):
    return isinstance(value, str) and bool(re.fullmatch(_CHIP, value))


def macbook_title_facts(title, *, repeated_capacities=False):
    """Read one explicit catalog SKU without filling in unobserved specifications."""
    text = normalize_text(title)
    if not _FAMILY.search(text) or _NON_RETAIL.search(text):
        return {}
    parts = set(re.findall(rf"(?<![a-z0-9]){_PART}(?![a-z0-9/])", text))
    chips = set(re.findall(rf"(?<![a-z0-9]){_CHIP}(?![a-z0-9])", text))
    if len(parts) != 1 or len(chips) != 1:
        return {}
    part, chip = parts.pop(), chips.pop()
    facts = {"part_number": part, "cpu": chip}
    ram, storage, unlabelled = set(), set(), set()
    amounts = list(_CAPACITY.finditer(text))
    for index, amount in enumerate(amounts):
        value = int(amount[1]) * (1024 if amount[2] in {"tb", "ترابایت"} else 1)
        before = text[amounts[index - 1].end() if index else 0 : amount.start()]
        following = amounts[index + 1] if index + 1 < len(amounts) else None
        after = text[amount.end() : following.start() if following else len(text)]
        ssd_prefix = re.search(r"(?<!\w)ssd\s*$", before)
        ssd_suffix = re.match(r"\s*ssd\b", after) and (
            not following or not re.fullmatch(r"\s*ssd\s*", after)
        )
        ssd = bool(ssd_prefix or ssd_suffix)
        if value > 128:
            storage.add(value)
            if ssd:
                facts["disk_type"] = "ssd"
        elif re.search(rf"(?<!\w){_RAM_LABEL}\s*[:：-]?\s*$", before):
            ram.add(value)
        elif ssd or re.search(rf"(?<!\w){_DISK_LABEL}\s*[:：-]?\s*$", before):
            storage.add(value)
            if ssd:
                facts["disk_type"] = "ssd"
        elif re.match(rf"\s*{_RAM_LABEL}(?!\w)", after) and (
            not following or not re.fullmatch(rf"\s*{_RAM_LABEL}\s*", after)
        ):
            ram.add(value)
        else:
            unlabelled.add(value)
    # A selected description may repeat the same capacity in two languages.
    # Distinct quantities and conflicting roles still prevent inference.
    quantity_count = len(amounts)
    if repeated_capacities:
        unlabelled -= ram | storage
        quantity_count = len(ram | storage | unlabelled)
    # With exactly two quantities and a clear disk or RAM role, the other
    # quantity can complete a standard RAM / internal-storage title.
    if quantity_count == 2 and len(unlabelled) == 1:
        if len(storage) == 1 and not ram and next(iter(unlabelled)) <= 128:
            ram = unlabelled
        elif len(ram) == 1 and not storage and next(iter(unlabelled)) >= 128:
            storage = unlabelled
    if len(ram) == 1 and 4 <= next(iter(ram)) <= 128:
        facts["ram_gb"] = ram.pop()
    if len(storage) == 1 and 128 <= next(iter(storage)) <= 16384:
        facts["storage_gb"] = storage.pop()
    if len(ram) > 1 or len(storage) > 1 or unlabelled and quantity_count > 2:
        return {}
    core_counts = {int(pair[1] or pair[3]) for pair in _CORE_PAIR.findall(text)}
    if len(core_counts) > 1:
        return {}
    if core_counts:
        facts["gpu"] = f"{chip} {core_counts.pop()}-core"
    return facts
