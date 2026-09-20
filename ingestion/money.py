"""Conservative, exact conversion to the catalog's integer toman amounts."""

import re
from decimal import Decimal, InvalidOperation

DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
CURRENCIES = {
    "irt": "IRT",
    "toman": "IRT",
    "tomans": "IRT",
    "تومان": "IRT",
    "تومن": "IRT",
    "irr": "IRR",
    "rial": "IRR",
    "rials": "IRR",
    "ریال": "IRR",
    "﷼": "IRR",
}


class RecordError(ValueError):
    pass


def normalize_currency(value):
    currency = CURRENCIES.get(str(value or "").strip().lower())
    if not currency:
        raise RecordError(f"Unsupported or missing currency: {value!r}")
    return currency


def parse_money(value, currency):
    """Reject ambiguous, negative, fractional-toman and overflowing prices.

    No rounding is performed: 125 IRR cannot be represented by an integer toman.
    A missing amount is different from zero, which is not a valid sale price.
    """
    if value is None or str(value).strip() == "":
        return None
    currency = normalize_currency(currency)
    if isinstance(value, bool):
        raise RecordError("Boolean values are not prices")
    text = str(value).translate(DIGITS).strip().replace("\u200c", "")
    for suffix in sorted(CURRENCIES, key=len, reverse=True):
        if text.lower().endswith(suffix):
            if CURRENCIES[suffix] != currency:
                raise RecordError("Price suffix and declared currency disagree")
            text = text[: -len(suffix)].strip()
            break
    text = text.replace("٫", ".").replace("٬", ",")
    # Grouping must be consistent; never turn arbitrary text into a number.
    if not re.fullmatch(r"(?:\d+|\d{1,3}(?:[,\s]\d{3})+)(?:\.\d+)?", text):
        raise RecordError(f"Invalid numeric price: {value!r}")
    try:
        amount = Decimal(re.sub(r"[,\s]", "", text))
        if currency == "IRR":
            amount /= Decimal(10)
    except InvalidOperation as exc:
        raise RecordError("Invalid price") from exc
    if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
        raise RecordError("Price must be a nonnegative whole number of toman")
    if amount > 9223372036854775807:
        raise RecordError("Price is too large")
    return int(amount)


def _quoted_amount(value, currency):
    """Keep only an explicit numeric quote; never infer a cash total from text."""
    try:
        amount = parse_money(value, currency)
    except RecordError:
        # Noncash text (e.g. "monthly installments") may describe terms rather
        # than an amount. It must not prevent retaining the rest of the record.
        return None
    return amount if amount and amount > 0 else None


def price_terms(value, currency, price_kind="cash"):
    """Preserve source quotes without promoting unknown/noncash terms to cash.

    An installment amount is the quoted amount, not an inferred full purchase
    price. Consumers must retain ``price_kind`` when displaying or comparing it.
    """
    text = str(value or "").strip().lower()
    kind = str(price_kind or "unknown").strip().lower()
    if kind in {"نقد", "نقدی"}:
        kind = "cash"
    if kind in {"installment", "instalment", "قسطی", "اقساطی"} or any(
        word in text for word in ("installment", "instalment", "قسط", "اقساط")
    ):
        return _quoted_amount(value, currency), "installment"
    if kind in {"negotiable", "توافقی", "call"} or any(
        word in text for word in ("تماس", "توافق", "negotiable", "call")
    ):
        return None, "negotiable"
    if kind != "cash":
        return _quoted_amount(value, currency), "unknown"
    amount = parse_money(value, currency)
    if not amount:
        return None, "unknown"
    return amount, "cash"
