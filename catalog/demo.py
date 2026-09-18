"""Fictional, deterministic catalog. Prices do not describe real market offers."""

CATALOG = [
    (
        "phone",
        "NOVA",
        "N1",
        "گوشی NOVA N1 ظرفیت ۱۲۸ گیگابایت",
        24_800_000,
        {"storage_gb": 128, "ram_gb": 8, "network": "5g", "package": "standard"},
    ),
    (
        "phone",
        "NOVA",
        "N1",
        "گوشی NOVA N1 ظرفیت ۲۵۶ گیگابایت",
        28_400_000,
        {"storage_gb": 256, "ram_gb": 8, "network": "5g", "package": "standard"},
    ),
    (
        "television",
        "VISTA",
        "Vision 8",
        "تلویزیون VISTA Vision 8 سایز ۵۵ اینچ",
        37_500_000,
        {"screen_inches": 55, "panel": "qled", "package": "standard"},
    ),
    (
        "television",
        "VISTA",
        "Vision 8",
        "تلویزیون VISTA Vision 8 سایز ۶۵ اینچ",
        48_200_000,
        {"screen_inches": 65, "panel": "qled", "package": "standard"},
    ),
    (
        "laptop",
        "NOVA",
        "Air 14",
        "لپ‌تاپ NOVA Air 14 رم ۱۶ گیگابایت",
        46_900_000,
        {
            "cpu": "i5-13420h",
            "gpu": "intel uhd",
            "ram_gb": 16,
            "storage_gb": 512,
            "screen_inches": 14,
            "package": "standard",
        },
    ),
    (
        "laptop",
        "NOVA",
        "Air 14",
        "لپ‌تاپ NOVA Air 14 رم ۳۲ گیگابایت",
        51_300_000,
        {
            "cpu": "i5-13420h",
            "gpu": "intel uhd",
            "ram_gb": 32,
            "storage_gb": 512,
            "screen_inches": 14,
            "package": "standard",
        },
    ),
    (
        "tablet",
        "NOVA",
        "Tab 10",
        "تبلت NOVA Tab 10 وای‌فای ۱۲۸ گیگابایت",
        16_200_000,
        {
            "storage_gb": 128,
            "ram_gb": 6,
            "connectivity": "wifi",
            "screen_inches": 10,
            "package": "standard",
        },
    ),
    (
        "tablet",
        "NOVA",
        "Tab 10",
        "تبلت NOVA Tab 10 سیم‌کارت‌خور ۱۲۸ گیگابایت",
        19_600_000,
        {
            "storage_gb": 128,
            "ram_gb": 6,
            "connectivity": "cellular",
            "screen_inches": 10,
            "package": "standard",
        },
    ),
    (
        "monitor",
        "VISTA",
        "View 27",
        "مانیتور VISTA View 27 نرخ ۱۴۴ هرتز",
        15_800_000,
        {
            "screen_inches": 27,
            "resolution": "2560x1440",
            "refresh_hz": 144,
            "panel": "ips",
            "package": "standard",
        },
    ),
    (
        "monitor",
        "VISTA",
        "View 27",
        "مانیتور VISTA View 27 نرخ ۱۶۵ هرتز",
        17_100_000,
        {
            "screen_inches": 27,
            "resolution": "2560x1440",
            "refresh_hz": 165,
            "panel": "ips",
            "package": "standard",
        },
    ),
    (
        "audio",
        "SONIC",
        "Pulse 3",
        "هدفون SONIC Pulse 3 نسخه معمولی",
        3_600_000,
        {"connection": "bluetooth", "anc": False, "package": "full set"},
    ),
    (
        "audio",
        "SONIC",
        "Pulse 3",
        "هدفون SONIC Pulse 3 با حذف نویز",
        5_200_000,
        {"connection": "bluetooth", "anc": True, "package": "full set"},
    ),
    (
        "watch",
        "SONIC",
        "Pulse Watch 4",
        "ساعت SONIC Pulse Watch 4 نسخه GPS",
        7_300_000,
        {"case_mm": 45, "connectivity": "gps", "case_material": "aluminum", "package": "standard"},
    ),
    (
        "watch",
        "SONIC",
        "Pulse Watch 4",
        "ساعت SONIC Pulse Watch 4 نسخه Cellular",
        9_800_000,
        {
            "case_mm": 45,
            "connectivity": "cellular",
            "case_material": "aluminum",
            "package": "standard",
        },
    ),
    (
        "console",
        "ORBIT",
        "X",
        "کنسول بازی ORBIT X نسخه دیجیتال",
        23_700_000,
        {"storage_gb": 512, "edition": "digital", "package": "standard"},
    ),
    (
        "console",
        "ORBIT",
        "X",
        "کنسول بازی ORBIT X نسخه دیسک‌خور",
        28_200_000,
        {"storage_gb": 512, "edition": "disc", "package": "standard"},
    ),
    (
        "camera",
        "PHOTON",
        "Mark 4",
        "دوربین PHOTON Mark 4 فقط بدنه",
        41_000_000,
        {"package": "body"},
    ),
    (
        "camera",
        "PHOTON",
        "Mark 4",
        "دوربین PHOTON Mark 4 کیت لنز ۱۸–۵۵",
        49_400_000,
        {"package": "kit", "lens": "18-55"},
    ),
    (
        "network",
        "NETWAVE",
        "Mesh 6",
        "روتر NETWAVE Mesh 6 بسته یک‌عددی",
        4_900_000,
        {"network_standard": "wifi6", "pack_count": 1, "package": "mesh 1"},
    ),
    (
        "network",
        "NETWAVE",
        "Mesh 6",
        "روتر NETWAVE Mesh 6 بسته سه‌عددی",
        12_600_000,
        {"network_standard": "wifi6", "pack_count": 3, "package": "mesh 3"},
    ),
]

STORES = [
    ("aria", "فروشگاه نمونه آریا"),
    ("madar", "فروشگاه نمونه مدار"),
    ("avan", "فروشگاه نمونه آوان"),
]


def demo_record(index, store_slug, store_index=0, days_ago=0):
    category, brand, model, title, base_price, attributes = CATALOG[index]
    price = round(base_price * (1 + store_index * 0.018 + days_ago * 0.007) / 1000) * 1000
    # An explicit synthetic outlier illustrates anomaly detection in the demo.
    if index == 0 and store_index == 2 and days_ago == 0:
        price = round(base_price * 0.52 / 1000) * 1000
    return {
        "external_id": f"demo-{index + 1}",
        "url": f"https://{store_slug}.example/products/{index + 1}",
        "title": title if store_index == 0 else f"{title} | {STORES[store_index][1]}",
        "category": category,
        "brand": brand,
        "model": model,
        "attributes": dict(attributes),
        "variants": [
            {
                "external_id": "standard",
                "price": price,
                "currency": "IRT",
                "availability": "in_stock",
                "price_kind": "cash",
                "condition": "new",
                "color": "مشکی",
                "warranty": "ضمانت نمونه ۱۸ ماهه",
                "shipping": 0,
                "registration": "registered"
                if category == "phone"
                or (category == "tablet" and attributes.get("connectivity") == "cellular")
                else "not_applicable",
            }
        ],
        "_demo": True,
    }
