"""Reusable parsers for explicit digital identity observations from a selected SKU.

The rules describe labels and units, never manufacturer configurations. All
returned claims retain the original field or text that supplied the fact.
"""

import re

from bs4 import BeautifulSoup

from catalog.profiles import EXACT_FIELDS, UNKNOWN, normalize_attributes, normalize_text

_SIM_COUNTS = {
    "single_sim": 1,
    "dual_sim": 2,
    "single_physical": 1,
    "dual_physical": 2,
    "physical_esim": 2,
    "dual_esim": 2,
}
_SIM_CONFIGS = set(_SIM_COUNTS) | {"esim_only"}
_LABELS = {
    "network": (
        "شبکه اینترنت",
        "شبکه های ارتباطی",
        "شبکه ارتباطی",
        "شبکه های مخابراتی قابل پشتیبانی",
        "mobile network",
    ),
    "connection": (
        "نوع اتصال",
        "نوع ارتباط",
        "نوع رابط",
        "اتصال",
        "connection type",
        "بلوتوث",
        "نسخه بلوتوث",
        "bluetooth",
        "bluetooth version",
    ),
    "connectivity": (
        "پشتیبانی از سیم کارت",
        "قابلیت نصب سیم کارت",
        "سیم کارت",
        "قابلیت پشتیبانی از سیم کارت",
        "اتصال شبکه",
        "نوع اتصال شبکه",
        "connectivity type",
    ),
    "registration": ("وضعیت رجیستری", "رجیستری", "registration status", "registry status"),
    "activation": ("وضعیت فعال سازی", "وضعیت اکتیو", "activation status"),
    "sim_configuration": (
        "نوع سیم کارت",
        "تعداد سیم کارت",
        "توضیحات سیم کارت",
        "sim configuration",
        "sim type",
        "sim card",
    ),
    "sim_count": ("sim count", "تعداد اسلات سیم کارت"),
    "region": ("ریجن", "ریجن دستگاه", "نسخه منطقه ای", "region code", "market region"),
    "disk_type": (
        "نوع حافظه داخلی",
        "نوع حافظه ذخیره سازی",
        "نوع دیسک",
        "storage type",
        "disk type",
        "مشخصات حافظه داخلی",
        "storage details",
    ),
    "ssd_gb": ("ظرفیت ssd", "ظرفیت حافظه ssd", "ssd capacity"),
    "hdd_gb": ("ظرفیت hdd", "ظرفیت حافظه hdd", "ظرفیت هارد دیسک", "hdd capacity"),
    "vram_gb": (
        "حافظه اختصاصی گرافیک",
        "حافظه اختصاصی پردازنده گرافیکی",
        "حافظه کارت گرافیک",
        "vram",
        "video memory",
        "dedicated graphics memory",
    ),
    "gpu_memory_type": (
        "نوع حافظه گرافیکی",
        "نوع حافظه گرافیک",
        "نوع پردازنده گرافیکی",
        "gpu memory type",
    ),
    "case_material": (
        "جنس بدنه",
        "جنس قاب",
        "جنس فریم",
        "ساختار بدنه",
        "توضیحات جنس بدنه",
        "case material",
    ),
    "anc": (
        "نویز کنسلینگ فعال یا anc",
        "حذف نویز فعال",
        "قابلیت حذف نویز (anc)",
        "active noise cancellation",
        "active noise cancelling",
    ),
    "storage_gb": (
        "ظرفیت هارد دیسک",
        "حافظه ذخیره سازی",
        "ظرفیت حافظه داخلی",
        "حافظه داخلی",
        "storage capacity",
    ),
    "edition": (
        "نسخه کنسول",
        "نسخه محصول",
        "console edition",
        "نوع درایو بازی",
        "نوع درایو نوری",
        "درایو نوری",
        "optical drive",
        "disc drive",
    ),
}
_CATEGORY_TYPED = {
    "phone": {"registration", "activation", "sim_configuration", "sim_count", "network"},
    "tablet": {
        "registration",
        "activation",
        "sim_configuration",
        "sim_count",
        "network",
        "connectivity",
    },
    "laptop": {"disk_type", "ssd_gb", "hdd_gb", "vram_gb", "gpu_memory_type"},
    "watch": {"case_material", "connectivity"},
    "audio": {"anc", "connection"},
    "console": {"storage_gb", "edition"},
}


def _console_editions(text):
    """Read explicit edition/drive claims, not a guessed edition from a model."""
    digital = r"فاقد درایو نوری|بدون درایو نوری|بدون دیسک درایو|without (?:an? )?(?:optical|disc) drive|no (?:optical|disc) drive|disc[ -]?less|digital(?: edition)?|دیجیتال"
    disc = r"دارای درایو نوری|دارای دیسک درایو|درایو\s*دار|with (?:an? )?(?:optical|disc) drive|disc edition|دیسک\s*خور|بلوری|blu[ -]?ray"
    values = []
    if re.search(rf"(?<!\w)(?:{digital})(?!\w)", text):
        values.append("digital")
    positive = re.sub(rf"(?<!\w)(?:{digital})(?!\w)", " ", text)
    if re.search(rf"(?<!\w)(?:{disc})(?!\w)", positive):
        values.append("disc")
    return values


_REGISTRATION = {
    "registered": "registered",
    "رجیستر شده": "registered",
    "رجیسترشده": "registered",
    "با رجیستری": "registered",
    "unregistered": "unregistered",
    "not registered": "unregistered",
    "رجیستر نشده": "unregistered",
    "رجیسترنشده": "unregistered",
    "بدون رجیستری": "unregistered",
}
_ACTIVATION = {
    "active": "active",
    "activated": "active",
    "اکتیو": "active",
    "اکتیو شده": "active",
    "فعال شده": "active",
    "not_active": "not_active",
    "not active": "not_active",
    "not-active": "not_active",
    "not activated": "not_active",
    "unactivated": "not_active",
    "non activated": "not_active",
    "inactive": "not_active",
    "نات اکتیو": "not_active",
    "نات اکتیو شده": "not_active",
    "اکتیو نشده": "not_active",
    "فعال نشده": "not_active",
    "غیر فعال شده": "not_active",
    "not_applicable": "not_applicable",
    "not applicable": "not_applicable",
}
_REGIONS = {
    "global": "global",
    "گلوبال": "global",
    "جهانی": "global",
    "china": "china",
    "چین": "china",
    "india": "india",
    "هند": "india",
    "europe": "europe",
    "eu": "europe",
    "اروپا": "europe",
    "european": "europe",
    "آمریکا": "usa",
    "امریکا": "usa",
    "us": "usa",
    "usa": "usa",
    "united states": "usa",
    "japan": "japan",
    "ژاپن": "japan",
    "hong kong": "hong kong",
    "هنگ کنگ": "hong kong",
    "uae": "uae",
    "امارات": "uae",
    "امارات متحده عربی": "uae",
    "middle east": "middle east",
    "خاورمیانه": "middle east",
    "uk": "uk",
    "انگلستان": "uk",
}
_CAPACITY = r"\d+(?:\.\d+)?\s*(?:ترابایت|گیگابایت|گیگ|tb|gb|mb)(?!\w)"
_NUMBER_WORDS = {"یک": "1", "دو": "2", "تک": "1", "سه": "3", "چهار": "4"}


def digital_typed_fields(category):
    fields = _CATEGORY_TYPED.get(category, set())
    return fields | ({"region"} if category != "clothing" and category in EXACT_FIELDS else set())


def _plain(value):
    return normalize_text(
        BeautifulSoup(str(value) if value is not None else "", "html.parser").get_text(
            " ", strip=True
        )
    )


def _claim(field, value, raw, source):
    return {"field": field, "raw": raw, "value": value, "source": source}


def _number_words(text):
    return re.sub(r"(?<!\w)(?:یک|دو|تک|سه|چهار)(?!\w)", lambda m: _NUMBER_WORDS[m[0]], text)


def _status(text, options):
    return options.get(text)


def _region(text):
    # A region property can contain a separate explicitly labelled model code.
    # The code is not used to determine a region or copied into a model field.
    text = re.sub(r"\s+(?:cfi|cuh|cfh)-?\d+[a-z]?$", "", text)
    return _REGIONS.get(text)


def _sim(text):
    if text in _SIM_CONFIGS:
        config = text
    else:
        value = _number_words(text)
        # Mixed country options in specification sheets do not describe the
        # selected SKU (e.g. single SIM for one market, dual for another).
        if re.search(r"\bor\b|(?<!\w)یا(?!\w)", value) or (
            re.search(r"\b(?:single|1)\s*(?:[- ]?sim|سیم)", value)
            and re.search(r"\b(?:dual|2)\s*(?:[- ]?sim|سیم)", value)
        ):
            return []
        if value in {"esim only", "esim-only", "فقط esim", "فقط سیم کارت الکترونیکی"}:
            config = "esim_only"
        elif value in {
            "physical + esim",
            "physical+esim",
            "nano sim + esim",
            "نانو سیم و esim",
            "یک نانو سیم و یک esim",
            "1 نانو سیم و 1 esim",
        }:
            config = "physical_esim"
        elif value in {"dual esim", "dual-esim", "2 esim"}:
            config = "dual_esim"
        elif value in {"dual physical", "dual physical sim", "2 nano sim", "2 نانو سیم"}:
            config = "dual_physical"
        elif value in {"single physical", "1 nano sim", "1 نانو سیم"}:
            config = "single_physical"
        else:
            simple = re.match(
                r"^(single|dual|1|2)(?:[- ]?(?:sim(?: cards?)?|سیم\s*کارت|عدد))?(?=\s|$|[(/])",
                value,
            )
            if not simple:
                return []
            count = 1 if simple[1] in {"single", "1"} else 2
            # Physical SIM is established only by explicit format evidence.
            if "esim" in value or "الکترونیکی" in value:
                return []
            physical = bool(re.search(r"\bnano(?:[ -]?sim)?\b|نانو|فیزیکی", value))
            suffix = value[simple.end() :].strip()
            if (
                suffix
                and not physical
                and not re.fullmatch(r"(?:dual stand-by|همزمان فعال)", suffix)
            ):
                return []
            config = ("single_" if count == 1 else "dual_") + ("physical" if physical else "sim")
    result = [("sim_configuration", config)]
    if config in _SIM_COUNTS:
        result.append(("sim_count", _SIM_COUNTS[config]))
    return result


def _disk(text):
    aliases = {
        "هارد دیسک": "hdd",
        "هارددیسک": "hdd",
        "ssd nvme": "ssd",
        "m2 nvme pcie": "ssd",
        "pcie nvme": "ssd",
        "ssd+hdd": "ssd+hdd",
        "hdd+ssd": "ssd+hdd",
        "hdd + ssd": "ssd+hdd",
        "ssd + hdd": "ssd+hdd",
    }
    canonical = aliases.get(text, text)
    if canonical in {"ssd", "hdd", "ssd+hdd", "sshd"}:
        return [("disk_type", canonical)]
    component = re.compile(rf"({_CAPACITY})\s*(?:از نوع\s*)?(ssd|hdd)(?!\w)")
    matches = list(component.finditer(text))
    if not matches:
        return []
    remainder = component.sub("", text).strip()
    if not re.fullmatch(r"(?:و|and|\+|،|,)?", remainder):
        return []
    kinds = {m[2] for m in matches}
    return [
        ("disk_type", "ssd+hdd" if len(kinds) == 2 else next(iter(kinds))),
        *((m[2] + "_gb", m[1]) for m in matches),
    ]


def _vram(text):
    text = _number_words(text)
    if text in {
        "ندارد",
        "بدون حافظه ی گرافیکی مجزا",
        "بدون حافظه گرافیکی مجزا",
        "پردازنده گرافیکی یکپارچه",
        "shared",
        "integrated",
        "no dedicated graphics memory",
        "فاقد حافظه اختصاصی",
    }:
        return [("gpu_memory_type", "shared"), ("vram_gb", 0)]
    match = re.fullmatch(rf"({_CAPACITY})(?:\s+(?:gddr\d+x?|ddr\d+))?", text)
    return [("vram_gb", match[1]), ("gpu_memory_type", "dedicated")] if match else []


def _material(text):
    text = re.sub(r"^(?:بدنه|قاب|فریم)\s+از جنس\s+", "", text)
    aliases = {
        "آلومینیوم": "aluminum",
        "aluminium": "aluminum",
        "آلومینیومی": "aluminum",
        "آلومینیوم (aluminium)": "aluminum",
        "آلومینیوم (aluminum)": "aluminum",
        "فولاد ضدزنگ": "stainless steel",
        "استیل ضد زنگ": "stainless steel",
        "استیل ضدزنگ": "stainless steel",
        "فولاد ضد زنگ": "stainless steel",
        "تیتانیوم": "titanium",
        "تیتانیوم گرید 5": "titanium grade 5",
        "پلاستیک": "plastic",
        "پلاستیکی": "plastic",
        "سرامیک": "ceramic",
        "سرامیکی": "ceramic",
        "تیتانیومی": "titanium",
        "آلیاژ روی": "zinc alloy",
        "فلز": "metal",
    }
    value = aliases.get(text, text)
    return value if value in set(aliases.values()) else None


def _watch_material(text):
    direct = _material(text)
    if direct is not None:
        return direct
    # A body/frame observation may be followed by a strap or glass description.
    # All body/frame observations must agree; never pick one of several materials.
    if re.search(r"(?:\sیا\s|\sor\s|ورژن|نسخه|بسته به|optional)", text):
        return None
    values = set()
    for part in re.split(r"[,،;/|]|\s+و\s+", text):
        match = re.fullmatch(
            r"(?:جنس\s+)?(?:بدنه|قاب|فریم)\s*(?:از جنس\s+|:\s*)?(.+)", part.strip()
        )
        if match:
            value = _material(match[1])
            if not value:
                return None
            values.add(value)
    return next(iter(values)) if len(values) == 1 else None


def network_standard(text):
    """Highest generation from an explicit list of supported mobile standards."""
    aliases = {
        "2g": "2g",
        "gsm": "2g",
        "gprs": "2g",
        "edge": "2g",
        "3g": "3g",
        "hspa": "3g",
        "hspa+": "3g",
        "umts": "3g",
        "wcdma": "3g",
        "4g": "4g",
        "4.5g": "4g",
        "lte": "4g",
        "lte-a": "4g",
        "lte advanced": "4g",
        "5g": "5g",
    }
    parts = [part.strip() for part in re.split(r"\s*[,،/;؛|]+\s*", normalize_text(text))]
    if not parts or any(part not in aliases for part in parts):
        return None
    return max(aliases[part] for part in parts)


def network_is_negated(text):
    text = normalize_text(text)
    generation = r"(?:[2345]g|4\.5g|lte)"
    return bool(
        re.search(
            rf"(?<!\w)(?:بدون(?:\s+پشتیبانی(?:\s+از)?)?|عدم\s+پشتیبانی(?:\s+از)?|فاقد|unsupported|without(?:\s+support(?:\s+for)?)?|(?:not|no)(?:\s+support(?:\s+for)?)?)\s+{generation}(?!\w)|(?<!\w){generation}\s+(?:ندارد|پشتیبانی\s+نمی\s*شود)(?!\w)",
            text,
        )
    )


def _audio_connection(text, label):
    aliases = {
        "با سیم": "wired",
        "باسیم": "wired",
        "سیمی": "wired",
        "wired": "wired",
        "بی سیم": "wireless",
        "بی سیم و با سیم": "wired+wireless",
        "با سیم و بی سیم": "wired+wireless",
        "wireless": "wireless",
        "wireless and wired": "wired+wireless",
        "wired and wireless": "wired+wireless",
        "wired+wireless": "wired+wireless",
        "bluetooth": "bluetooth",
        "بلوتوث": "bluetooth",
        "wired+bluetooth": "wired+bluetooth",
        "با سیم و بلوتوث": "wired+bluetooth",
        "بلوتوث و با سیم": "wired+bluetooth",
    }
    if label in {"بلوتوث", "bluetooth", "نسخه بلوتوث", "bluetooth version"}:
        if text in {"دارد", "بله", "true", "yes"} or re.fullmatch(
            r"(?:(?:نسخه|bluetooth|بلوتوث)\s*)?\d+(?:\.\d+)?(?:\s*[,،/]\s*(?:a2dp|avrcp|hfp|hsp|le))*",
            text,
        ):
            return "bluetooth"
        if text in {"ندارد", "خیر", "false", "no"}:
            return None
    return aliases.get(text)


def _connectivity(category, text, label):
    if text in {"wifi", "wi-fi", "wi fi", "wifi only", "وای فای", "وایفای"}:
        if (
            category != "watch"
            or label in {"connectivity", "connectivity type", "نوع اتصال شبکه"}
            or text == "wifi only"
        ):
            return "wifi"
        return None
    if text in {"gps", "جی پی اس"} and category == "watch":
        return "gps" if label in {"connectivity", "connectivity type", "نوع اتصال شبکه"} else None
    if category == "watch" and text in {
        "bluetooth only",
        "فقط بلوتوث",
        "non-cellular",
        "non cellular",
        "فاقد اتصال سلولار",
        "بدون اتصال سلولار",
    }:
        return "non_cellular"
    if category == "watch":
        # Only a cellular-network field can prove a negative. The absence of
        # LTE from a Bluetooth/Wi-Fi capability list is not evidence of no LTE.
        if label in _LABELS["network"] and text in {
            "ندارد",
            "no",
            "none",
            "فاقد ارتباطات سلولار",
            "فاقد اتصال سلولار",
            "بدون ارتباطات سلولار",
        }:
            return "non_cellular"
        if label in {
            *_LABELS["network"],
            "اتصالات",
            "نوع اتصال شبکه",
            "connectivity",
            "connectivity type",
        }:
            if not re.search(
                r"(?:بدون|فاقد|عدم|ندارد|\bno\b|\bwithout\b|\bnot\b|\boptional\b|(?:^|\s)(?:یا|or)(?:\s|$)|مدل های دیگر)",
                text,
            ) and re.search(
                r"(?<![a-z0-9])(?:esim|cellular|lte|[2345]g|gsm|hspa)(?![a-z0-9])|سلولار", text
            ):
                return "cellular"
    if text in {"cellular", "سلولار", "esim", "esim (مدل سلولار)"} or network_standard(text):
        return "cellular"
    if label in _LABELS["connectivity"][:4]:
        if text == "ندارد" and category == "tablet":
            return "wifi"
        if re.match(r"^دارد(?:$|[\s،,/-])", text) or _sim(text):
            return "cellular"
    return None


def _property_values(category, field, text, raw, label):
    if field == "network":
        value = network_standard(text)
    elif field == "connection":
        value = _audio_connection(text, label)
    elif field == "connectivity":
        value = _connectivity(category, text, label)
    elif field == "registration":
        value = _status(text, _REGISTRATION)
    elif field == "activation":
        value = _status(text, _ACTIVATION)
    elif field in {"sim_configuration", "sim_count"}:
        return _sim(text)
    elif field == "edition" and category == "console":
        editions = _console_editions(text)
        if not editions:
            value = {
                "disc": "disc",
                "standard": "standard",
                "standard edition": "standard",
                "استاندارد": "standard",
                "نسخه استاندارد": "standard",
                "oled": "oled",
                "lite": "lite",
            }.get(text)
            editions = [value] if value else []
        return [(field, edition) for edition in editions]
    elif field == "region":
        value = _region(text)
    elif field == "disk_type":
        return _disk(text)
    elif field == "vram_gb":
        if label == field and re.fullmatch(r"\d+(?:\.\d+)?", text):
            return [("vram_gb", text)]
        return _vram(text)
    elif field == "gpu_memory_type":
        value = {
            "shared": "shared",
            "dedicated": "dedicated",
            "اشتراکی": "shared",
            "اختصاصی": "dedicated",
            "مجزا": "dedicated",
            "پردازنده گرافیکی یکپارچه": "shared",
            "پردازنده گرافیکی مجزا": "dedicated",
        }.get(text)
    elif field == "case_material":
        value = _watch_material(text) if category == "watch" else _material(text)
    elif field == "anc":
        if isinstance(raw, bool):
            value = raw
        else:
            boolean_values = {
                "دارد": True,
                "بله": True,
                "yes": True,
                "true": True,
                "ندارد": False,
                "خیر": False,
                "no": False,
                "false": False,
            }
            parts = [part.strip() for part in text.split("+")]
            if all(part in boolean_values for part in parts):
                return [
                    (field, value)
                    for value in dict.fromkeys(boolean_values[part] for part in parts)
                ]
            value = None
    elif field in {"ssd_gb", "hdd_gb", "storage_gb"}:
        if label == field and re.fullmatch(r"\d+(?:\.\d+)?", text):
            value = text
        else:
            match = re.fullmatch(
                rf"({_CAPACITY})(?:\s*(?:از نوع\s*)?(?:ssd|hdd)(?:\s+storage)?)?", text
            )
            value = match[1] if match else None
    else:
        value = None
    if value is None:
        return []
    try:
        value = normalize_attributes(category, {field: value, "identity_contract": "exact-v2"})[
            field
        ]
    except (KeyError, TypeError, ValueError):
        return []
    result = [(field, value)]
    if category == "laptop" and field == "storage_gb":
        disk = re.search(r"\b(ssd|hdd)(?:\s+storage)?$", text)
        if disk:
            result.extend([("disk_type", disk[1]), (f"{disk[1]}_gb", value)])
    if category == "tablet" and field == "network":
        result.append(("connectivity", "cellular"))
    elif (
        category == "tablet"
        and field == "connectivity"
        and label == "قابلیت پشتیبانی از سیم کارت"
        and value == "cellular"
    ):
        # Some stores put the explicit count/type in their SIM-support row.
        # The positive capability itself proves no precise SIM configuration.
        stated_sim = re.sub(r"^دارد\s*[-–—:]\s*", "", text)
        result.extend(_sim(stated_sim))
    return result


def digital_property_claims(category, properties, source):
    """Extract typed claims from selected, explicitly labelled specification rows."""
    fields = digital_typed_fields(category)
    if isinstance(properties, dict):
        properties = [{"label": label, "value": value} for label, value in properties.items()]
    claims = []
    for row in properties or []:
        if not isinstance(row, dict) or "label" not in row:
            continue
        label = _plain(row["label"]).rstrip(":：").strip()
        field = next((key for key in sorted(fields) if label in {key, *_LABELS.get(key, ())}), None)
        if category == "laptop" and label == "هارد":
            field = "storage_gb"
        if category == "watch" and label in {*_LABELS["network"], "اتصالات"}:
            field = "connectivity"
        suffix = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", label)
        if not field and suffix:
            field = next(
                (
                    key
                    for key in ("ssd_gb", "hdd_gb", "vram_gb", "storage_gb")
                    if key in fields and suffix[1] in {key, *_LABELS.get(key, ())}
                ),
                None,
            )
        raw = row.get("value")
        text = _plain(raw)
        if field and suffix and re.fullmatch(r"\d+(?:\.\d+)?", text):
            text = f"{text} {suffix[2]}"
        if (
            field is None
            or (text in UNKNOWN and not isinstance(raw, bool))
            or isinstance(raw, (dict, list, tuple))
        ):
            continue
        path = row.get("source") or f"{source}.{label}"
        for name, value in _property_values(category, field, text, raw, label):
            try:
                normalized = normalize_attributes(
                    category, {name: value, "identity_contract": "exact-v2"}
                )[name]
            except (KeyError, TypeError, ValueError):
                continue
            claims.append(_claim(name, normalized, raw, path))
    return reconcile_digital_claims(claims)


def digital_text_claims(category, text, source):
    """Read explicit selected-SKU title phrases, withholding option ranges."""
    raw = _plain(text)
    claims = []
    if category == "console":
        claims.extend(
            _claim("edition", edition, text, source) for edition in _console_editions(raw)
        )
        # A selected console title with a single stated capacity is useful
        # evidence. Never infer storage from a RAM/VRAM/USB capacity or a range.
        capacities = list(re.finditer(rf"(?<![\d.])({_CAPACITY})", raw))
        if len(capacities) == 1 and not re.search(
            r"(?<!\w)(?:ram|vram|رم|usb|flash|فلش)(?!\w)", raw
        ):
            try:
                amount = normalize_attributes(
                    "console", {"storage_gb": capacities[0][1]}
                )["storage_gb"]
                claims.append(_claim("storage_gb", amount, text, source))
            except (KeyError, TypeError, ValueError):
                pass
    # Model/title values describe one generation. Unlike a support-table list,
    # multiple generations in a title can denote different selected options.
    if category in {"phone", "tablet"}:
        networks = set(re.findall(r"(?<![\w.])(?:[2345]g|4\.5g|lte)(?!\w)", raw))
        values = {network_standard(value) for value in networks}
        if len(values) == 1 and not network_is_negated(raw):
            generation = next(iter(values))
            if generation:
                claims.append(_claim("network", generation, text, source))
    if category in {"tablet", "watch"}:
        cellular = bool(re.search(r"(?<![\w.])(?:cellular|سلولار|lte|[2345]g)(?!\w)", raw))
        wifi = bool(re.search(r"(?<!\w)(?:wi[ -]?fi|وای\s*فای)(?!\w)", raw))
        choice = re.search(
            r"(?<!\w)(?:wi[ -]?fi|وای\s*فای|gps|cellular|سلولار|lte)\s*(?:/|or|یا)\s*(?:wi[ -]?fi|وای\s*فای|gps|cellular|سلولار|lte)(?!\w)",
            raw,
        )
        if choice:
            claims = [claim for claim in claims if claim["field"] != "network"]
        elif cellular and not network_is_negated(raw):
            claims.append(_claim("connectivity", "cellular", text, source))
        elif wifi and category == "tablet":
            claims.append(_claim("connectivity", "wifi", text, source))
        elif category == "watch" and re.search(r"\bgps\b", raw):
            claims.append(_claim("connectivity", "gps", text, source))
    if category == "audio" and not re.search(
        r"بدون|عدم|without|not\s+support|(?<!\w)(?:wired|wireless|bluetooth|با\s*سیم|بی\s*سیم|بلوتوث)\s*(?:/|or|یا)\s*(?:wired|wireless|bluetooth|با\s*سیم|بی\s*سیم|بلوتوث)(?!\w)",
        raw,
    ):
        bluetooth = bool(re.search(r"(?<!\w)(?:bluetooth|بلوتوث)(?!\w)", raw))
        wireless = bool(re.search(r"(?<!\w)(?:wireless|بی\s*سیم)(?!\w)", raw))
        wired = bool(re.search(r"(?<!\w)(?:wired|با\s*سیم|سیمی)(?!\w)", raw))
        if bluetooth or wireless or wired:
            connection = "bluetooth" if bluetooth else "wireless" if wireless else "wired"
            if wired and connection != "wired":
                connection = "wired+" + connection
            claims.append(_claim("connection", connection, text, source))
    if category in {"phone", "tablet"}:
        for field, negative, positive in (
            (
                "registration",
                r"unregistered|not\s+registered|بدون\s+رجیستری|رجیستر\s*نشده|غیر\s*رجیستر\s*شده|رجیستری\s*ندارد",
                r"registered|رجیستر\s*شده|با\s+رجیستری",
            ),
            (
                "activation",
                r"not[ -]+activ(?:e|ated)|unactivated|non[ -]+activated|نات\s*اکتیو|اکتیو\s*نشده|فعال\s*نشده|غیر\s*فعال\s*شده",
                r"activated|اکتیو\s*شده|فعال\s*شده|active\s+(?:registered|رجیستر\s*شده)",
            ),
        ):
            alternatives = {
                "registration": r"(?:با|with)\s*(?:و|یا|/|or|and)\s*(?:بدون|without)\s*(?:رجیستری|registration)|رجیستر\s*شده\s*(?:/|یا|و)\s*(?:رجیستر\s*)?نشده",
                "activation": r"(?:اکتیو|active)\s*(?:/|یا|و|or)\s*(?:نات\s*اکتیو|not\s*active)",
            }
            if re.search(alternatives[field], raw):
                continue
            for polarity, pattern, haystack in (
                (False, negative, raw),
                (True, positive, re.sub(rf"(?<!\w)(?:{negative})(?!\w)", " ", raw)),
            ):
                for match in re.finditer(rf"(?<!\w)(?:{pattern})(?!\w)", haystack):
                    value = (
                        ("registered" if polarity else "unregistered")
                        if field == "registration"
                        else ("active" if polarity else "not_active")
                    )
                    claims.append(_claim(field, value, text, source))
        if not re.search(
            r"(?<!\w)(?:تک|یک|single|1)\s*(?:یا|و|/|or)\s*(?:دو|dual|2)\s*(?:سیم\s*کارت|sim)(?!\w)",
            raw,
        ):
            for sim in re.finditer(
                r"(?<!\w)(?:single[ -]+sim|dual[ -]+sim|single[ -]+physical(?:[ -]+sim)?|dual[ -]+physical(?:[ -]+sim)?|dual[ -]+esim|esim[ -]+only|(?:تک|یک|دو|1|2)\s*سیم\s*کارت(?:\s*\(نانو\))?)(?!\w)",
                raw,
            ):
                for field, value in _sim(sim[0]):
                    claims.append(_claim(field, value, text, source))
    if "region" in digital_typed_fields(category):
        aliases = "|".join(sorted(map(re.escape, _REGIONS), key=len, reverse=True))
        for match in re.finditer(
            rf"(?<!\w)(?:ریجن(?: دستگاه)?|region)\s*[:：]?\s*({aliases})(?!\w)", raw
        ):
            if re.match(rf"\s*(?:/|یا|و|or)\s*(?:{aliases})(?!\w)", raw[match.end() :]):
                continue
            claims.append(_claim("region", _REGIONS[match[1]], text, source))
    return reconcile_digital_claims(claims)


def reconcile_digital_claims(claims):
    """Reconcile compatible broad and precise connection/SIM observations."""
    precise = {
        claim.get("value", claim.get("raw"))
        for claim in claims
        if isinstance(claim, dict)
        and claim.get("field") == "sim_configuration"
        and isinstance(claim.get("value", claim.get("raw")), str)
        and claim.get("value", claim.get("raw"))
        in {"single_physical", "dual_physical", "physical_esim", "dual_esim"}
    }
    counts = {_SIM_COUNTS[value] for value in precise}
    result = [
        claim
        for claim in claims
        if not (
            isinstance(claim, dict)
            and claim.get("field") == "sim_configuration"
            and isinstance(claim.get("value", claim.get("raw")), str)
            and claim.get("value", claim.get("raw")) in {"single_sim", "dual_sim"}
            and _SIM_COUNTS[claim.get("value", claim.get("raw"))] in counts
        )
    ]
    connection_claims = [
        claim
        for claim in result
        if isinstance(claim, dict)
        and claim.get("field") == "connection"
        and isinstance(claim.get("value", claim.get("raw")), str)
    ]
    values = {claim.get("value", claim.get("raw")) for claim in connection_claims}
    precise_connection = values & {"bluetooth", "wired+bluetooth"}
    if precise_connection and "wireless" in values:
        result = [
            claim
            for claim in result
            if not (
                claim in connection_claims and claim.get("value", claim.get("raw")) == "wireless"
            )
        ]
    # An explicitly hybrid connection plus explicit Bluetooth is a precise
    # hybrid connection. Keep both independent observations in the derived proof.
    if (
        values <= {"wireless", "bluetooth", "wired+wireless", "wired+bluetooth"}
        and "wired+wireless" in values
        and precise_connection
    ):
        combined = {
            "field": "connection",
            "value": "wired+bluetooth",
            "source": "selected.connection.observations",
            "raw": [
                {"source": claim.get("source"), "raw": claim.get("raw")}
                for claim in connection_claims
            ],
        }
        result = [claim for claim in result if claim not in connection_claims] + [combined]
    elif "wired+bluetooth" in values and "bluetooth" in values:
        result = [
            claim
            for claim in result
            if not (
                claim in connection_claims and claim.get("value", claim.get("raw")) == "bluetooth"
            )
        ]
    return result
