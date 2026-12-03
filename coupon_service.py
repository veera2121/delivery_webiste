import re
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from flask import current_app
from sqlalchemy import select, func
from models import db, RuchigoCoupon, RuchigoCouponRedemption


class CouponError(ValueError):
    pass


def money(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0 or n > Decimal('9999999999.99'):
            raise ValueError()
        return n.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        raise CouponError('Invalid amount.') from None


def normalize_code(value):
    if not isinstance(value, str):
        raise CouponError('Invalid coupon code.')
    code = value.strip().upper()
    if not re.fullmatch(r'[A-Z0-9_-]{3,50}', code):
        raise CouponError('Invalid coupon code.')
    if code == 'FIRST30':
        raise CouponError('This code is reserved.')
    return code


def calculate_discount(kind, value, cap, subtotal):
    subtotal, value, cap = money(subtotal), money(value), money(cap)
    if kind not in ('flat', 'percent') or value <= 0 or cap <= 0:
        raise CouponError('Invalid coupon configuration.')
    if kind == 'percent' and value > 100:
        raise CouponError('Invalid coupon percentage.')
    raw = value if kind == 'flat' else subtotal * value / Decimal(100)
    # Keep at least Rs 1 payable on the food subtotal.
    result = money(min(raw, cap, max(Decimal(0), subtotal - Decimal(1))))
    if result <= 0:
        raise CouponError('No discount available for this cart.')
    return result


def usage(coupon_id, customer_id=None):
    q = select(func.count(RuchigoCouponRedemption.id)).where(
        RuchigoCouponRedemption.coupon_id == coupon_id)
    if customer_id is not None:
        q = q.where(RuchigoCouponRedemption.customer_id == customer_id)
    return db.session.execute(q).scalar_one()


def validate_payment_eligibility(coupon, payment_type):
    """Checkout eligibility only; actual UPI method is verified after capture."""
    payment = str(payment_type or '').strip().lower()
    required = str(coupon.payment_method or '').strip().lower()
    if payment not in ('cod', 'online'):
        raise CouponError('Choose a valid payment method.')
    if required not in ('cod', 'online', 'all', 'upi'):
        raise CouponError('Invalid coupon payment configuration.')
    if required == 'cod' and payment != 'cod':
        raise CouponError('This coupon is exclusive to Cash on Delivery orders.')
    if required == 'online' and payment != 'online':
        raise CouponError('Select Online payment to use this coupon.')
    if required == 'upi' and payment != 'online':
        raise CouponError('Select Online payment to use this UPI coupon.')
    if payment == 'online' and not current_app.config.get('RUCHIGO_ONLINE_COUPONS_ENABLED', False):
        raise CouponError('Online payment coupons are currently unavailable.')
    if required == 'upi' and not current_app.config.get('RUCHIGO_UPI_COUPONS_ENABLED', False):
        raise CouponError('UPI-exclusive coupons are currently unavailable.')


def check_coupon(code, customer_id, subtotal, location_id, payment_type, *, lock=False):
    """lock=True only in order transaction; keep lock through final commit."""
    code = normalize_code(code)
    if not customer_id:
        raise CouponError('Sign in to apply a coupon.')
    q = select(RuchigoCoupon).where(RuchigoCoupon.code == code)
    if lock:
        if db.session.get_bind().dialect.name != 'postgresql':
            raise CouponError('Coupon redemption requires PostgreSQL.')
        q = q.with_for_update().execution_options(populate_existing=True)
    coupon = db.session.execute(q).scalar_one_or_none()
    now = datetime.utcnow()
    if not coupon or not coupon.is_active or not coupon.starts_at <= now < coupon.expires_at:
        raise CouponError('Invalid, inactive or expired coupon.')
    if coupon.location_id is not None and coupon.location_id != location_id:
        raise CouponError('Coupon is not available in this location.')
    validate_payment_eligibility(coupon, payment_type)
    subtotal = money(subtotal)
    if subtotal < coupon.min_order_amount:
        raise CouponError(f'Minimum food order is ₹{coupon.min_order_amount:.2f}.')
    if usage(coupon.id) >= coupon.max_usage:
        raise CouponError('This coupon has reached its usage limit.')
    if usage(coupon.id, customer_id) >= coupon.per_customer_limit:
        raise CouponError('You have already used this coupon.')
    discount = calculate_discount(coupon.discount_type, coupon.discount_value,
                                  coupon.max_discount, subtotal)
    return coupon, discount


def record_redemption(coupon, order, discount):
    # The coupon row must already be locked by check_coupon(lock=True).
    # The order and redemption are saved by the SAME outer transaction.
    if not order.id or not order.customer_id:
        raise CouponError('Order must have a verified customer and database ID.')
    db.session.add(RuchigoCouponRedemption(coupon_id=coupon.id,
        customer_id=order.customer_id, order_id=order.id, discount_amount=discount))
