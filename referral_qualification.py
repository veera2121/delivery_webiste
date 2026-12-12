"""Read-only qualification preview. Does not issue credits or modify orders."""
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta
from models import Order, Restaurant, OrderRefund
from extensions import db
from rewards_models import CustomerReferral, ReferralCampaign, WalletTransaction

def paise(value):
    v = Decimal(str(value or 0))
    if not v.is_finite() or v < 0:
        raise ValueError('Invalid order amount')
    return int((v * 100).quantize(Decimal('1')))

def preview(referral_id):
    # Staging only: deliberately permits disabled campaigns for rollback tests.
    r = db.session.get(CustomerReferral, referral_id)
    if r is None:
        return {'eligible': False, 'reason': 'Referral not found'}
    c = db.session.get(ReferralCampaign, r.campaign_id)
    if c is None:
        return {'eligible': False, 'reason': 'Campaign not found'}
    result = dict(referral_id=r.id, campaign_enabled=c.enabled,
                  referrer_paise=c.referrer_paise, friend_paise=c.friend_paise,
                  validity_days=c.validity_days, minimum_paise=c.minimum_paise)
    def deny(reason):
        return dict(result, eligible=False, reason=reason)
    if r.status != 'registered' or r.referrer_id == r.referred_id:
        return deny('Referral is not pending or is self-referral')
    if not (0 <= c.referrer_paise and 0 <= c.friend_paise and 0 < c.referrer_paise+c.friend_paise <= c.budget_paise and 1 <= c.validity_days <= 365):
        return deny('Invalid campaign settings')
    now = datetime.utcnow()
    if c.starts_at and now < c.starts_at:
        return deny('Campaign has not started')
    if c.ends_at and now >= c.ends_at:
        return deny('Campaign has ended')
    if c.monthly_limit < 1:
        return deny('Monthly referral limit reached')
    # Count successful awards by IST calendar month, not registration date.
    ist_now = now + timedelta(hours=5, minutes=30)
    month_start = ist_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)
    next_month = (ist_now.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)
    prefix = f'referral:{c.id}:'
    # Either reward may be zero. Count distinct referral references via the
    # referral row and either of its two unique ledger references.
    from sqlalchemy import or_, cast, String, literal
    base = literal(prefix) + cast(CustomerReferral.id, String)
    count = db.session.query(CustomerReferral.id).filter(
        CustomerReferral.campaign_id == c.id,
        CustomerReferral.referrer_id == r.referrer_id,
        db.session.query(WalletTransaction.id).filter(
            WalletTransaction.kind == 'credit',
            WalletTransaction.created_at >= month_start,
            WalletTransaction.created_at < next_month,
            or_(WalletTransaction.reference == base + ':referrer',
                WalletTransaction.reference == base + ':friend')
        ).correlate(CustomerReferral).exists()
    ).count()
    result['monthly_successful_referrals'] = count
    if count >= c.monthly_limit:
        return deny('Monthly referral limit reached')
    # First delivered order, not a later order chosen to bypass minimum.
    order = Order.query.filter_by(customer_id=r.referred_id, status='Delivered').order_by(Order.delivered_time.asc().nullslast(), Order.id.asc()).first()
    if not order:
        return deny('Waiting for first delivered order')
    result['order_id'] = order.id
    if not order.delivered_time or not order.created_at or order.created_at < r.created_at:
        return deny('Order predates referral or timestamps missing')
    restaurant = db.session.get(Restaurant, order.restaurant_id)
    category = (restaurant.category_type or '').strip().lower() if restaurant else ''
    allowed = {'restaurant': c.allow_food, 'food': c.allow_food,
               'grocery': c.allow_grocery, 'bakery': c.allow_bakery}
    if not allowed.get(category, False):
        return deny('Service not eligible')
    if order.payment_type == 'COD':
        if not c.allow_cod:
            return deny('COD not eligible')
    elif order.payment_type == 'Online':
        if not c.allow_online:
            return deny('Online payment not eligible')
    else:
        return deny('Unknown payment type')
    if OrderRefund.query.filter(OrderRefund.order_pk == order.id, OrderRefund.status.in_(['pending','processed'])).first():
        return deny('Refund ledger requires review')
    if order.payment_status != 'Paid' or not order.payment_verified or order.payment_review_required:
        return deny('Verified payment required')
    from wallet_cod_refunds import has_cash_refund
    if has_cash_refund(order.id) or order.refund_status or order.refund_amount:
        return deny('Refund state requires review')
    try:
        subtotal = paise(order.items_total) - paise(order.discount) - paise(order.restaurant_offer_discount) - paise(order.coins_discount_amount) - paise(order.manual_discount) - int(order.wallet_discount_paise or 0)
    except (ValueError, InvalidOperation):
        return deny('Invalid order totals')
    result['qualifying_paise'] = subtotal
    if subtotal < c.minimum_paise:
        return deny('Below minimum qualifying order')
    prefix = f'referral:{c.id}:'
    issued = db.session.query(db.func.coalesce(db.func.sum(WalletTransaction.amount_paise),0)).filter(WalletTransaction.kind=='credit', WalletTransaction.reference.startswith(prefix)).scalar()
    result['remaining_budget_paise'] = max(0,c.budget_paise-issued)
    if WalletTransaction.query.filter(WalletTransaction.reference.in_([f'{prefix}{r.id}:referrer',f'{prefix}{r.id}:friend'])).first():
        return deny('Reward reference already exists')
    if issued+c.referrer_paise+c.friend_paise > c.budget_paise:
        return deny('Insufficient campaign budget')
    return dict(result, eligible=True, reason='Preview passed; issuance disabled')
