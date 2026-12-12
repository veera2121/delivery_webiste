"""Order-linked wallet transactions. Internal only; caller owns commit/rollback.
Not registered with live routes until all payment/refund paths are audited.
"""
from datetime import datetime
from extensions import db
from models import Order
from rewards_models import ReferralCampaign, WalletReservation
from wallet_service import _lock, balance, reserve, resolve
from wallet_order_totals import quote_order
from wallet_checkout import paise


def _order(order_id):
    return Order.query.filter_by(id=order_id).populate_existing().with_for_update().one()


def reserve_order(order_id, customer_id, amount):
    if type(amount) is not int or amount <= 0:
        raise ValueError('Positive integer paise required')
    order = _order(order_id)
    if order.customer_id != customer_id:
        raise ValueError('Order ownership mismatch')
    if order.wallet_reservation_id:
        row = _reservation(order)
        if row.amount_paise != amount or row.status not in ('reserved', 'captured'):
            raise ValueError('Existing reservation conflict')
        return row
    if order.payment_order_id or order.payment_id or order.payment_status == 'Paid':
        raise ValueError('Payment already initiated')
    if (order.payment_type, order.status) not in (('Online', 'Pending Payment'), ('COD', 'Pending')):
        raise ValueError('Order not eligible for reservation')
    campaign = ReferralCampaign.query.filter_by(id=1).with_for_update().one()
    if not campaign.enabled or not campaign.redemption_requested:
        raise ValueError('Wallet redemption disabled')
    _lock(customer_id)
    quote = quote_order(campaign, order, balance(customer_id), amount)
    if quote['payable_paise'] <= 0:
        raise ValueError('Zero payable orders not supported')
    if paise(order.final_total) != quote['original_payable_paise']:
        raise ValueError('Order total mismatch')
    row = reserve(customer_id, amount, 'order:'+str(order.id))
    order.wallet_reservation_id = row.id
    order.wallet_discount_paise = amount
    order.final_total = quote['payable_paise']/100
    db.session.flush()
    return row


def _reservation(order):
    row = db.session.get(WalletReservation, order.wallet_reservation_id)
    if not row or row.customer_id != order.customer_id or row.reference != 'order:'+str(order.id) or row.amount_paise != order.wallet_discount_paise:
        raise ValueError('Invalid order reservation')
    return row


def capture_order(order_id):
    order = _order(order_id)
    if not order.wallet_reservation_id:
        return False
    row = _reservation(order)
    if order.payment_type == 'Online':
        if not (order.payment_status == 'Paid' and order.payment_verified and order.payment_id and order.payment_order_id):
            raise ValueError('Verified gateway payment required')
    elif order.payment_type == 'COD':
        if order.status != 'Pending':
            raise ValueError('COD order not placed')
    else:
        raise ValueError('Unsupported payment type')
    if paise(order.final_total) != paise(order.get_final_total()):
        raise ValueError('Payable mismatch')
    return resolve(order.customer_id, row.reference, True)


def release_uninitiated_order(order_id):
    order = _order(order_id)
    if not order.wallet_reservation_id:
        return False
    row = _reservation(order)
    if row.status == 'released':
        return False
    if order.payment_order_id or order.payment_id or order.payment_status == 'Paid' or order.status != 'Cancelled':
        raise ValueError('Gateway reconciliation or cancellation required')
    result = resolve(order.customer_id, row.reference, False)
    order.final_total = order.get_final_total()
    # Preserve reservation and discount snapshot for audit; cancelled order is not payable.
    db.session.flush()
    return result
