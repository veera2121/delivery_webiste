"""Opt-in local checkout expiry. Gateway orders are NOT cancelled by this module.
Late captures are quarantined for manual refund review, not fulfilled.
"""
import os
from datetime import datetime, timedelta
from wallet_order_payment import _reservation
from wallet_service import resolve
from wallet_checkout import paise

REASON = 'Wallet checkout expired after 15 minutes'

def classify(gateway, attempts, gateway_id, amount):
    if (gateway.get('id') != gateway_id or gateway.get('currency') != 'INR'
            or gateway.get('amount') != amount):
        return 'hold', None
    items = attempts.get('items')
    if not isinstance(items, list) or attempts.get('count') != len(items) or gateway.get('attempts') != len(items):
        return 'hold', None
    if any(p.get('order_id') != gateway_id or not p.get('id') for p in items):
        return 'hold', None
    captured = [p for p in items if p.get('status') == 'captured']
    if captured:
        return ('capture' if len(captured)==1 else 'multiple'), captured[0]
    if (gateway.get('status') in ('created','attempted') and gateway.get('amount_paid') == 0
            and gateway.get('amount_due') == amount and all(p.get('status') == 'failed' for p in items)):
        return 'unpaid', None
    return 'hold', None

def recover(order, commit=False):
    if os.environ.get('RUCHIGO_PAYMENT_RECOVERY_ENABLED') != '1':
        return 'recovery_disabled'
    if order.payment_type != 'Online' or not order.wallet_reservation_id:
        return 'not_applicable'
    row = _reservation(order)
    late = order.status == 'Cancelled' and row.status == 'released' and order.cancel_reason == REASON
    if order.payment_review_required or order.payment_verified or order.payment_id or order.payment_status == 'Paid':
        return 'hold_or_review'
    if not late and (order.status != 'Pending Payment' or row.status != 'reserved' or order.payment_status not in ('Pending','Failed') or order.created_at > datetime.utcnow()-timedelta(minutes=15)):
        return 'not_expired'
    if order.payment_link_id or order.payment_link_url:
        return 'hold_payment_link'
    from app import razorpay_client, _save_captured_payment, _hold_captured_payment
    if order.payment_order_id:
        gateway = razorpay_client.order.fetch(order.payment_order_id)
        attempts = razorpay_client.order.payments(order.payment_order_id)
        action, payment = classify(gateway, attempts, order.payment_order_id, paise(order.final_total))
        if action in ('capture','multiple'):
            if not commit:
                return 'preview_'+action
            if late or action == 'multiple':
                _hold_captured_payment(order, payment, 'Late capture after wallet checkout expiry' if late else 'Multiple captured payments')
                return 'payment_review_required'
            _save_captured_payment(order, payment, 'WalletRecovery')
            return 'capture_reconciled' if order.payment_verified else 'capture_review'
        if action != 'unpaid':
            return 'hold_gateway'
        if late:
            return 'expired_unpaid_monitor'
        if os.environ.get('RUCHIGO_RELEASE_INITIATED_CHECKOUTS') != '1':
            return 'hold_initiated_checkout'
    if late:
        return 'expired_no_gateway'
    if not commit:
        return 'preview_release'
    order.status = 'Cancelled'
    order.payment_status = 'Failed'
    order.cancel_reason = REASON
    # Preserve original gateway amount and ID for late capture reconciliation.
    resolve(order.customer_id, row.reference, False)
    return 'released_expired_checkout'
