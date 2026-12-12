"""Opt-in late checkout refund. Caller holds order lock; never restores wallet."""
import os
from datetime import datetime, timezone
from uuid import uuid5, NAMESPACE_URL
import requests
from extensions import db
from models import OrderRefund
from wallet_order_payment import _reservation
from wallet_checkout import paise
from wallet_payment_recovery import REASON


def eligible(o):
    return (o.status == 'Cancelled' and o.cancel_reason == REASON
            and o.payment_type == 'Online' and o.payment_status == 'Failed'
            and not o.payment_verified and not o.payment_id
            and o.payment_review_required and o.payment_review_payment_id
            and o.payment_review_reason in ('Order no longer awaiting payment', 'Late capture after wallet checkout expiry')
            and o.payment_order_id and not o.payment_link_id and not o.payment_link_url
            and _reservation(o).status == 'released')


def save_refund(o, payment, refund):
    pid = o.payment_review_payment_id
    amount = paise(o.final_total)
    if (payment.get('id') != pid or payment.get('order_id') != o.payment_order_id
        or payment.get('currency') != 'INR' or payment.get('amount') != amount
        or refund.get('payment_id') != pid or refund.get('currency') != 'INR'
        or type(refund.get('amount')) is not int or not 0 < refund['amount'] <= amount
        or refund.get('status') not in ('pending','processed','failed') or not refund.get('id')):
        raise ValueError('Late refund identity mismatch')
    row = db.session.get(OrderRefund, refund['id'])
    if row:
        if (row.order_pk, row.payment_id, row.captured_paise, row.amount_paise) != (o.id,pid,amount,refund['amount']):
            raise ValueError('Existing refund identity mismatch')
        if row.status != 'processed':
            row.status = refund['status']
    else:
        db.session.add(OrderRefund(refund_id=refund['id'], order_pk=o.id, payment_id=pid,
            captured_paise=amount, amount_paise=refund['amount'], status=refund['status'],
            reason='Late payment after checkout expiry', created_at=datetime.fromtimestamp(refund['created_at'], timezone.utc)))
    db.session.flush()


def process(o, commit=False):
    if os.getenv('RUCHIGO_AUTO_LATE_REFUNDS') != '1' or not commit:
        return 'late_refund_disabled_or_preview'
    if os.getenv('RUCHIGO_LIFECYCLE_COMMIT') != '1' or not eligible(o):
        return 'late_refund_manual_review'
    from app import razorpay_client as client
    pid = o.payment_review_payment_id
    amount = paise(o.final_total)
    if amount <= 0 or pid.startswith('pay_SIMULATED'):
        return 'late_refund_manual_review'
    payment = client.payment.fetch(pid)
    gateway = client.order.fetch(o.payment_order_id)
    attempts = client.order.payments(o.payment_order_id)
    items = attempts.get('items', [])
    if (payment.get('id') != pid or payment.get('order_id') != o.payment_order_id
        or payment.get('currency') != 'INR' or payment.get('amount') != amount
        or payment.get('status') not in ('captured','refunded')
        or gateway.get('id') != o.payment_order_id or gateway.get('currency') != 'INR'
        or gateway.get('amount') != amount or gateway.get('amount_paid') != amount
        or attempts.get('count') != len(items) or gateway.get('attempts') != len(items)
        or any(p.get('order_id') != o.payment_order_id for p in items)
        or [p.get('id') for p in items if p.get('status') in ('captured','refunded')] != [pid]
        or any(p.get('status') not in ('captured','refunded','failed') for p in items)):
        return 'late_refund_manual_review'
    url = f'https://api.razorpay.com/v1/payments/{pid}/refunds'
    response = requests.get(url, auth=tuple(client.auth), params={'count':100,'skip':0}, timeout=(5,20))
    response.raise_for_status()
    page = response.json()
    refunds = page['items']
    if len(refunds) >= 100 or page.get('count') != len(refunds):
        return 'late_refund_manual_review'
    for refund in refunds:
        save_refund(o,payment,refund)
    local = OrderRefund.query.filter_by(order_pk=o.id,payment_id=pid).all()
    if {r.refund_id for r in local} != {r['id'] for r in refunds}:
        return 'late_refund_manual_review'
    processed = sum(r.amount_paise for r in local if r.status == 'processed')
    pending = sum(r.amount_paise for r in local if r.status == 'pending')
    if processed == amount and not pending:
        return 'late_refund_processed'
    if local or payment.get('amount_refunded') != 0:
        return 'late_refund_pending' if pending else 'late_refund_manual_review'
    # Durable intent: after an uncertain POST, reconcile only; never blindly retry.
    from sqlalchemy import text
    key = str(uuid5(NAMESPACE_URL, 'ruchigo:late-refund:'+pid))
    inserted = db.session.execute(text('INSERT INTO ruchigo_late_refund_intent (payment_id, order_pk) VALUES (:pid,:oid) ON CONFLICT (payment_id) DO NOTHING RETURNING payment_id'), {'pid':pid,'oid':o.id}).scalar()
    if not inserted:
        return 'late_refund_uncertain_manual_review'
    db.session.commit()
    response = requests.post(f'https://api.razorpay.com/v1/payments/{pid}/refund', auth=tuple(client.auth), headers={'X-Refund-Idempotency':key}, json={'amount':amount,'speed':'normal','notes':{'customer_reason':'Late payment after checkout expiry'}}, timeout=(5,20))
    response.raise_for_status()
    from wallet_order_payment import _order
    o = _order(o.id)
    if not eligible(o) or o.payment_review_payment_id != pid:
        raise ValueError('Late refund order changed')
    refund = client.refund.fetch(response.json()['id'])
    save_refund(o,payment,refund)
    return 'late_refund_'+refund['status']
