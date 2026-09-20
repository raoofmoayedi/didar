"""Present source amounts independently from canonical comparison eligibility."""

from catalog.services.observed_pricing import observed_price_summary


def attach_price_display(product, quotes, *, summary=None):
    if summary is not None:
        product.min_price = summary["min_price"]
        product.price_offer_id = summary.get("offer_id")
        product.store_count = summary["store_count"]
        product.registration_unconfirmed = summary.get("registration_unconfirmed", False)
    product.observed_quotes = quotes
    product.observed_summary = observed_price_summary(quotes)
    product.display_offer = next(
        (offer for offer in quotes if offer.pk == getattr(product, "price_offer_id", None)),
        None,
    )
    product.price_is_observed = product.min_price is None
    if product.price_is_observed:
        product.display_offer = product.observed_summary.get("preferred_offer")
    product.display_price = (
        product.display_offer.price_toman if product.display_offer else product.min_price
    )
    product.display_store_count = (
        product.observed_summary["store_count"]
        if product.price_is_observed
        else product.store_count
    )
    return product
