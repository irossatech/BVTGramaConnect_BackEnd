"""Prices and the subscriber discount (BVTGC-250; contract section 16, "Discounts").

Every service, product and bill has a discount_percent (0 to 100) for subscribed citizens (BVTGC-252). A request
saves its price, the discount the citizen got and the amount at the moment it is made, so a later change of price
or discount never changes it. Whole rupees only, rounded the same way everywhere: half a rupee goes up.
The server alone decides: a price, discount or "subscribed" value sent by the app is never used.
"""

from __future__ import annotations

#: The highest discount: 100 makes it free.
MAX_DISCOUNT = 100


def discounted(price: int, percent: int) -> int:
    """The amount after `percent` off `price`, in whole rupees, half a rupee up: 250 at 10% is 225, 25 at 10% is 23
    (22.5 goes up). Integer arithmetic only, so every database and client agrees."""
    return (price * (100 - percent) + 50) // 100


def request_prices(item, subscriber) -> dict:
    """The price, discount and amount a new request saves for `item` (a Service, later a product): the item's
    discount for a subscriber (a CitizenAccount, or None for everyone else), else 0. A service has no price, so its
    price and amount stay null and only the percent is kept."""
    percent = int(item.discount_percent or 0) if subscriber is not None else 0
    price = getattr(item, "price", None)
    return {
        "price": price,
        "discount_percent": percent,
        "amount": discounted(price, percent) if price is not None else None,
    }
