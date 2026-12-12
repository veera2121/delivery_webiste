"""Read-only checkout preview. No wallet reservation or payment mutation."""
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime


def paise(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or not 0 <= amount <= 1000000:
        raise ValueError('Invalid subtotal')
    return int((amount * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def calculate(c, available, subtotal, category, payment, coupon=False, coins=False, now=None):
    now = now or datetime.utcnow()
    result = dict(available_paise=available, merchandise_paise=subtotal,
                  preview_only=True, redemption_enabled=False, max_preview_paise=0)
    def deny(reason):
        return dict(result, reason=reason)
    if not c:
        return deny('Campaign unavailable')
    if (c.starts_at and now < c.starts_at) or (c.ends_at and now >= c.ends_at):
        return deny('Outside campaign schedule')
    if not {'restaurant': c.allow_food, 'food': c.allow_food, 'grocery': c.allow_grocery, 'bakery': c.allow_bakery}.get(category, False):
        return deny('Service not eligible')
    if not {'cod': c.allow_cod, 'online': c.allow_online}.get(payment, False):
        return deny('Payment type not eligible')
    if coupon and not c.allow_coupons:
        return deny('Cannot combine with coupon')
    if coins and not c.allow_coins:
        return deny('Cannot combine with coins')
    if subtotal < c.redemption_min_paise:
        return deny('Below minimum order')
    if not 0 <= c.redemption_percent <= 100 or c.redemption_max_paise < 0:
        return deny('Invalid campaign settings')
    maximum = max(0, min(available, subtotal, subtotal*c.redemption_percent//100, c.redemption_max_paise))
    return dict(result, max_preview_paise=maximum, reason='Preview only; final discounts not included')


def cart_preview(customer_id, restaurant, server_subtotal, data):
    from extensions import db
    from rewards_models import ReferralCampaign
    from wallet_service import balance
    return calculate(db.session.get(ReferralCampaign, 1), balance(customer_id),
                     paise(server_subtotal), (restaurant.category_type or '').lower().strip(),
                     str(data.get('payment_type') or '').lower().strip(),
                     bool(data.get('coupon_code')), bool(data.get('coins_redeemed') or data.get('use_coins')))
