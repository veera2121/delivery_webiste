"""Pure staging calculation; not wired to payment routes."""
from wallet_checkout import paise, calculate


def quote_order(campaign, order, available, requested):
    if type(requested) is not int or requested < 0:
        raise ValueError('Invalid requested paise')
    if type(available) is not int or available < 0:
        raise ValueError('Invalid balance')
    merchandise = max(0, paise(order.items_total or 0) - sum(paise(getattr(order, field, 0) or 0) for field in ('discount','restaurant_offer_discount','coins_discount_amount','manual_discount')))
    base = paise(order.get_pre_wallet_total())
    category = str(order.restaurant.category_type or '').strip().lower()
    payment = str(order.payment_type or '').strip().lower()
    quote = calculate(campaign, available, merchandise, category, payment, bool(order.coupon_used or order.discount), bool(order.coins_discount_amount or order.coins_redeemed))
    allowed = min(base, quote['max_preview_paise'])
    if requested > allowed:
        raise ValueError('Requested wallet amount exceeds allowed amount')
    return dict(quote, max_preview_paise=allowed, requested_paise=requested, original_payable_paise=base, payable_paise=base-requested)
