"""Explicit search vocabulary, separate from product identity normalization."""

import re
from difflib import get_close_matches

from catalog.comparison_identity import supplementary_fields
from catalog.profiles import (
    BRAND_ALIASES,
    CLOTHING_ATTRIBUTES,
    EXACT_CONTRACT,
    LABELS,
    normalize_text,
)

MODEL_ALIASES = {
    "آیفون": "iphone",
    "ایفون": "iphone",
    "آی فون": "iphone",
    "ای فون": "iphone",
    "aifon": "iphone",
    "ayfon": "iphone",
    "ayfoon": "iphone",
    "ifon": "iphone",
    "iphon": "iphone",
    "iphone": "iphone",
    "eyfon": "iphone",
    "aيفون": "iphone",
    "گلکسی": "galaxy",
    "گالکسی": "galaxy",
    "galaxi": "galaxy",
    "galaxy": "galaxy",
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
CATEGORY_ALIASES = {
    "موبایل": "گوشی",
    "tv": "تلویزیون",
    "television": "تلویزیون",
    "televizion": "تلویزیون",
    "televizyon": "تلویزیون",
    "تلوزیون": "تلویزیون",
    "تلويزيون": "تلویزیون",
    "laptop": "لپ تاپ",
    "laptap": "لپ تاپ",
    "لب تاب": "لپ تاپ",
    "لپتاپ": "لپ تاپ",
    "gooshi": "گوشی",
    "goshi": "گوشی",
    "gushi": "گوشی",
    "phone": "گوشی",
    "smartphone": "گوشی",
    "smart phone": "گوشی",
    "mobile": "گوشی",
    "mobayl": "گوشی",
    "tablet": "تبلت",
    "monitor": "مانیتور",
    "headphone": "هدفون",
    "headphones": "هدفون",
    "headset": "هدفون",
    "headfon": "هدفون",
    "هندزفری": "هدفون",
    "handsfree": "هدفون",
    "earbuds": "ایرباد",
    "router": "روتر",
    "modem": "مودم",
    "camera": "دوربین",
    "doorbin": "دوربین",
    "console": "کنسول",
    "smartwatch": "ساعت هوشمند",
    "smart watch": "ساعت هوشمند",
    "clothing": "پوشاک",
    "apparel": "پوشاک",
    "لباس": "پوشاک",
    "تی شرت": "تیشرت",
    "t-shirt": "تیشرت",
    "tshirt": "تیشرت",
    "t shirt": "تیشرت",
    "shirt": "پیراهن",
    "trousers": "شلوار",
    "pants": "شلوار",
    "hoodie": "هودی",
    "mouse": "ماوس",
    "موس": "ماوس",
    "keyboard": "کیبورد",
}
CATEGORY_TERMS = {
    "تلویزیون": "television",
    "لپ تاپ": "laptop",
    "گوشی": "phone",
    "موبایل": "phone",
    "تبلت": "tablet",
    "مانیتور": "monitor",
    "هدفون": "audio",
    "ایرباد": "audio",
    "دوربین": "camera",
    "کنسول": "console",
    "ساعت هوشمند": "watch",
    "روتر": "network",
    "مودم": "network",
    "پوشاک": "clothing",
    "تیشرت": "clothing",
    "پیراهن": "clothing",
    "شلوار": "clothing",
    "مانتو": "clothing",
    "بلوز": "clothing",
    "هودی": "clothing",
    "سویشرت": "clothing",
    "شومیز": "clothing",
    "دامن": "clothing",
    "کاپشن": "clothing",
    "پالتو": "clothing",
}
# Groups keep Persian/Latin spellings tied to one searchable name. Unknown
# names pass through unchanged; no transliteration guesses alter identities.
BRAND_GROUPS = {
    "apple": ("اپل", "برند اپل"),
    "samsung": ("سامسونگ", "سامسنگ", "samsong", "samsoong", "برند سامسونگ"),
    "xiaomi": ("شیائومی", "شیایومی", "شائومی", "shaomi", "shiaomi", "برند شیائومی"),
    "sony": ("سونی", "soni"),
    "lg": ("ال جی", "الجی", "el ji"),
    "asus": ("ایسوس", "اسوس", "asous"),
    "acer": ("ایسر", "eyser"),
    "lenovo": ("لنوو", "لنو", "lenow"),
    "hp": ("اچ پی", "اچپی", "اچ‌پی", "hewlett packard"),
    "dell": ("دل", "del"),
    "msi": ("ام اس آی", "ام اس ای", "ام‌اس‌آی"),
    "microsoft": ("مایکروسافت", "ماکروسافت", "maicrosoft"),
    "huawei": ("هواوی", "هوآوی", "huawi"),
    "honor": ("آنر", "انر", "انور"),
    "nokia": ("نوکیا", "nokiya"),
    "motorola": ("موتورولا", "موتورلا"),
    "realme": ("ریلمی", "ریل می", "realmi"),
    "nothing": ("ناتینگ", "nating"),
    "google": ("گوگل", "gogol"),
    "poco": ("پوکو", "poko"),
    "canon": ("کانن", "کنون", "kanon"),
    "nikon": ("نیکون", "nikoon"),
    "fujifilm": ("فوجی فیلم", "فوجی‌فیلم", "fujifilm"),
    "panasonic": ("پاناسونیک",),
    "benq": ("بنکیو", "بن کیو", "ben q"),
    "hkc": ("اچ کی سی",),
    "tcl": ("تی سی ال", "تی‌سی‌ال"),
    "hisense": ("هایسنس", "های سنس"),
    "daewoo": ("دوو", "daewo"),
    "gplus": ("جی پلاس", "جی‌پلاس", "g plus", "g-plus"),
    "xvision": ("ایکس ویژن", "ایکس‌ویژن", "x vision", "x-vision"),
    "snowa": ("اسنوا", "esnava"),
    "meva": ("مِوا", "موا"),
    "anker": ("انکر", "ankar"),
    "baseus": ("بیسوس", "بیساس", "baseos"),
    "jbl": ("جی بی ال", "جی‌بی‌ال"),
    "qcy": ("کیو سی وای", "کیو‌سی‌وای", "q c y"),
    "haylou": ("هایلو", "haylo"),
    "mibro": ("میبرو",),
    "amazfit": ("امیزفیت", "آمازفیت", "amaz fit"),
    "glorimi": ("گلوریمی",),
    "hivami": ("هایوامی", "هیوامی"),
    "nintendo": ("نینتندو", "nintendu"),
    "tp-link": ("تی پی لینک", "تی‌پی‌لینک", "tp link", "tplink"),
    "d-link": ("دی لینک", "دی‌لینک", "d link", "dlink"),
    "mikrotik": ("میکروتیک", "microtik"),
    "tenda": ("تندا",),
    "netwave": ("نت ویو", "نت‌ویو"),
    "ip-com": ("آی پی کام", "ای پی کام", "ipcom", "ip com"),
    "hikvision": ("هایک ویژن", "هایکویژن", "hik vision"),
    "cmf": ("سی ام اف",),
    "jubiter": ("ژوبیتر", "jupiter"),
    "tch": ("تی سی اچ",),
    "hanofer": ("هانوفر",),
    "verna": ("ورنا",),
    "vista": ("ویستا",),
    "nova": ("نوا",),
    "orbit": ("اوربیت",),
    "photon": ("فوتون",),
    "sonic": ("سونیک",),
    "ord": ("ارد",),
    "anbernic": ("انبرنیک",),
    "outel": ("اوتل",),
    "bloom": ("بلوم",),
    "blackview": ("بلک ویو", "black view"),
    "tecno": ("تکنو",),
    "daria": ("داریا",),
    "dax": ("داکس",),
    "sapp": ("ساپ",),
    "mobo": ("موبو",),
    "midsel": ("میدسل",),
    "hainoteko": ("هاینو تکو", "haino teko"),
    "vocal": ("وکال",),
    "kamtel": ("کامتل",),
    "game stick": ("گیم استیک", "gamestick"),
}
SEARCH_BRAND_ALIASES = {
    normalize_text(alias): canonical
    for canonical, aliases in BRAND_GROUPS.items()
    for alias in (canonical, *aliases)
}
MODEL_ALIASES.update(
    {
        "ایپد": "ipad",
        "آیپد": "ipad",
        "آی پد": "ipad",
        "ای پد": "ipad",
        "aipad": "ipad",
        "مک بوک": "macbook",
        "مکبوک": "macbook",
        "mac book": "macbook",
        "makbook": "macbook",
        "سرفیس": "surface",
        "surface": "surface",
        "ایده پد": "ideapad",
        "آیدیاپد": "ideapad",
        "idea pad": "ideapad",
        "تینک پد": "thinkpad",
        "تینکپد": "thinkpad",
        "think pad": "thinkpad",
        "ویووبوک": "vivobook",
        "ویوو بوک": "vivobook",
        "vivo book": "vivobook",
        "ذن بوک": "zenbook",
        "زنبوک": "zenbook",
        "zen book": "zenbook",
        "ویکتوس": "victus",
        "لژیون": "legion",
        "legiun": "legion",
        "تاف": "tuf",
        "اومن": "omen",
        "نیترو": "nitro",
        "پریدیتور": "predator",
        "اسپایر": "aspire",
        "ایرپاد": "airpods",
        "ایرپادز": "airpods",
        "ایر پاد": "airpods",
        "airpod": "airpods",
        "air pods": "airpods",
        "بادز": "buds",
        "بادس": "buds",
        "ساندکور": "soundcore",
        "ساوندکور": "soundcore",
        "sound core": "soundcore",
        "اپل واچ": "apple watch",
        "اپلواچ": "apple watch",
        "گلکسی واچ": "galaxy watch",
        "واچ": "watch",
        "سری": "series",
        "اس ای": "se",
        "ایر": "air",
        "لایت": "lite",
        "اسلیم": "slim",
        "دیجیتال": "digital",
        "استاندارد": "standard",
        "پلی استیشن": "playstation",
        "پلیاستیشن": "playstation",
        "play station": "playstation",
        "pleystation": "playstation",
        "ps": "playstation",
        "پی اس": "playstation",
        "ایکس باکس": "xbox",
        "ایکس‌باکس": "xbox",
        "اکس باکس": "xbox",
        "x box": "xbox",
        "نینتندو سوییچ": "nintendo switch",
        "نینتندو سوئیچ": "nintendo switch",
        "گلکسی تب": "galaxy tab",
        "تب": "tab",
        "پیکسل": "pixel",
        "لومیکس": "lumix",
        "آلفا": "alpha",
        "الفا": "alpha",
        "ای او اس": "eos",
    }
)
CATEGORY_ALIASES.update(
    {
        "mobail": "گوشی",
        "mobayle": "گوشی",
        "cellphone": "گوشی",
        "mobile phone": "گوشی",
        "گوشی هوشمند": "گوشی",
        "گوشی موبایل هوشمند": "گوشی",
        "تلفن همراه": "گوشی",
        "تلفن همراه هوشمند": "گوشی",
        "تلفن هوشمند": "گوشی",
        "تلويزن": "تلویزیون",
        "televizion": "تلویزیون",
        "televizyon": "تلویزیون",
        "تلویزیون هوشمند": "تلویزیون",
        "smart tv": "تلویزیون",
        "notebook": "لپ تاپ",
        "note book": "لپ تاپ",
        "lap top": "لپ تاپ",
        "labtop": "لپ تاپ",
        "لبتاپ": "لپ تاپ",
        "نوت بوک": "لپ تاپ",
        "tablett": "تبلت",
        "tablete": "تبلت",
        "تبلت اندرویدی": "تبلت",
        "مانیتور گیمینگ": "مانیتور",
        "monitur": "مانیتور",
        "monitoor": "مانیتور",
        "هدست": "هدفون",
        "هندز فری": "هدفون",
        "هندزفیری": "هدفون",
        "handzfree": "هدفون",
        "hendsfree": "هدفون",
        "earphone": "هدفون",
        "earphones": "هدفون",
        "head phone": "هدفون",
        "ساعت": "ساعت هوشمند",
        "ساعت مچی هوشمند": "ساعت هوشمند",
        "saat": "ساعت هوشمند",
        "saat hooshmand": "ساعت هوشمند",
        "smart-watch": "ساعت هوشمند",
        "دوربین عکاسی": "دوربین",
        "دوربین دیجیتال": "دوربین",
        "durbin": "دوربین",
        "dorbin": "دوربین",
        "کنسول بازی": "کنسول",
        "game console": "کنسول",
        "konsol": "کنسول",
        "konsul": "کنسول",
        "روتر وای فای": "روتر",
        "مودم روتر": "مودم",
        "ruter": "روتر",
        "مودم وای فای": "مودم",
    }
)
FAMILY_CATEGORIES = {
    "iphone": "phone",
    "pixel": "phone",
    "redmi note": "phone",
    "ipad": "tablet",
    "galaxy tab": "tablet",
    "macbook": "laptop",
    "ideapad": "laptop",
    "thinkpad": "laptop",
    "vivobook": "laptop",
    "zenbook": "laptop",
    "airpods": "audio",
    "galaxy buds": "audio",
    "soundcore": "audio",
    "apple watch": "watch",
    "galaxy watch": "watch",
    "watch series": "watch",
    "watch se": "watch",
    "playstation": "console",
    "xbox": "console",
    "nintendo switch": "console",
    "eos": "camera",
    "lumix": "camera",
}
_ALIASES = {
    **MODEL_ALIASES,
    **CATEGORY_ALIASES,
    **BRAND_ALIASES,
    **SEARCH_BRAND_ALIASES,
    "samsong": "samsung",
    "samsoong": "samsung",
    "shaomi": "xiaomi",
    "shiaomi": "xiaomi",
    "اپل": "apple",
    "ال جی": "lg",
}
_ALIASES = {normalize_text(key): value for key, value in _ALIASES.items()}
for _canonical in CATEGORY_ALIASES.values():
    _ALIASES.setdefault(_canonical, _canonical)
# Match whole words/phrases, including names touching model digits (aifon13).
# A single substitution prevents replacements from being recursively expanded.
_PATTERN = re.compile(
    r"(?<!\w)(?:"
    + "|".join(re.escape(key) for key in sorted(_ALIASES, key=len, reverse=True))
    + r")(?![^\W\d_])"
)
_TECHNICAL_UNITS = re.compile(r"(?<!\w)(?:مگا\s*پیکسل|میلی\s*آمپر\s*ساعت|وات\s*ساعت)(?!\w)")


def normalize_search_text(text):
    text = normalize_text(text)
    units = tuple(match.span() for match in _TECHNICAL_UNITS.finditer(text))
    if not units:
        return normalize_text(_PATTERN.sub(lambda match: " " + _ALIASES[match[0]] + " ", text))

    def replace(match):
        # "Pixel" and "watch" aliases are not product names inside technical units.
        if any(start <= match.start() < end for start, end in units):
            return match[0]
        return " " + _ALIASES[match[0]] + " "

    return normalize_text(_PATTERN.sub(replace, text))


_DISPLAY_NAMES = ("تلویزیون", "مانیتور")
_INCH_NUMBER = r"(?<![\w.٫])(?P<inches>\d{1,3}(?:[.٫]\d{1,2})?)\s*-?\s*"
SCREEN_MEASUREMENT = re.compile(_INCH_NUMBER + r"(?:اینچی?|inch(?:es)?)(?!\w)")
_INCH_TYPO = re.compile(_INCH_NUMBER + r"(?P<unit>این[آ-ی])(?!\w)")
_SIZE_ALTERNATIVE = re.compile(r"(?:\d+(?:[.٫]\d+)?)\s*(?:یا|تا|و|[-–/])\s*$")
_SIZE_ALTERNATIVE_AFTER = re.compile(r"\s*(?:یا|تا|و|[-–/])\s*\d")


def normalize_display_query(query, *, category=""):
    text = normalize_search_text(query)
    if not (SCREEN_MEASUREMENT.search(text) or _INCH_TYPO.search(text)):
        return text
    known = {
        term
        for term in CATEGORY_TERMS.keys() | FAMILY_CATEGORIES.keys()
        if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text)
    }
    if not known:
        corrections = {}
        for word in re.findall(r"[آ-ی]{5,}", text):
            close = get_close_matches(word, _DISPLAY_NAMES, n=2, cutoff=0.79)
            if len(close) == 1:
                corrections[word] = close[0]
        if len(corrections) == 1:
            wrong, right = next(iter(corrections.items()))
            text = re.sub(r"(?<!\w)" + re.escape(wrong) + r"(?!\w)", right, text)
            known = {right}
    if known <= set(_DISPLAY_NAMES) and (known or category in {"television", "monitor"}):
        text = _INCH_TYPO.sub(
            lambda match: (
                match[0]
                if match["unit"] in {"اینچ", "اینه", "اینم", "اینک"}
                else match["inches"] + " اینچ"
            ),
            text,
        )
    return text


def screen_measurement(text):
    matches = list(SCREEN_MEASUREMENT.finditer(text))
    if len(matches) != 1:
        return None
    match = matches[0]
    if _SIZE_ALTERNATIVE.search(text[: match.start()]) or _SIZE_ALTERNATIVE_AFTER.match(
        text, match.end()
    ):
        return None
    inches = float(match["inches"].replace("٫", "."))
    return inches if 1 <= inches <= 300 else None


def normalize_search_brand(value):
    value = normalize_text(value)
    return SEARCH_BRAND_ALIASES.get(value, BRAND_ALIASES.get(value, value))


def filter_search_brand(queryset, field, requested):
    """Match the existing brand aliases before constructing heavy model rows."""
    normalized = normalize_search_brand(requested)
    values = queryset.order_by().values_list(field, flat=True).distinct()
    matching = [value for value in values if normalize_search_brand(value) == normalized]
    return queryset.filter(**{f"{field}__in": matching})


def clothing_search_text(attributes, *, color=""):
    """Include observed clothing specifications and the selected offer color in discovery."""
    parts = [
        f"{LABELS[key]} {attributes[key]}"
        for key in CLOTHING_ATTRIBUTES
        if isinstance(attributes.get(key), (str, int, float))
    ]
    if color:
        parts.append(f"رنگ {color}")
    return " ".join(parts)


def supplementary_search_text(category, attributes):
    """Index recorded supplementary specs, not internal evidence or policy markers."""
    if not isinstance(attributes, dict) or attributes.get("identity_contract") != EXACT_CONTRACT:
        return ""
    return " ".join(
        f"{LABELS[field]} {attributes[field]}"
        for field in sorted(supplementary_fields(category, attributes))
        if field in LABELS and isinstance(attributes.get(field), (str, int, float))
    )
