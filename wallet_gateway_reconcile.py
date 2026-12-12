"""Reconcile existing wallet-funded online orders using the existing payment handler.
Default is read-only; explicit commit is independently gated. Never releases a gateway order.
"""
import argparse
import os
from wallet_gateway_review import classify


def capture_candidate(gateway, attempts, expected, gateway_id):
    if classify(gateway, attempts, expected, gateway_id) != 'captured_review':
        return None
    if gateway.get('status') != 'paid' or gateway.get('amount_paid') != expected or gateway.get('amount_due') != 0:
        return None
    return next(p for p in attempts['items'] if p['status'] == 'captured')


def run(commit=False, after=0, limit=50):
    if commit and os.getenv('RUCHIGO_GATEWAY_RECONCILE_COMMIT') != '1':
        raise RuntimeError('Gateway commit gate disabled')
    from app import app, razorpay_client, _save_captured_payment, _payment_capture_issue
    from extensions import db
    from models import Order
    from wallet_order_payment import _order, _reservation
    from wallet_checkout import paise
    with app.app_context():
        ids = [r[0] for r in db.session.query(Order.id).filter(
            Order.id > after, Order.wallet_reservation_id.isnot(None),
            Order.payment_type == 'Online', Order.status == 'Pending Payment',
            Order.payment_order_id.isnot(None)).order_by(Order.id).limit(limit).all()]
        db.session.rollback()
        for oid in ids:
            try:
                o = _order(oid)
                if o.status != 'Pending Payment' or o.payment_review_required or o.payment_id or o.payment_status == 'Paid' or o.payment_verified or _reservation(o).status != 'reserved':
                    print(oid, 'state_review'); continue
                expected = paise(o.final_total)
                if expected <= 0 or expected != paise(o.get_final_total()):
                    print(oid, 'total_review'); continue
                gateway = razorpay_client.order.fetch(o.payment_order_id)
                attempts = razorpay_client.order.payments(o.payment_order_id)
                payment = capture_candidate(gateway, attempts, expected, o.payment_order_id)
                if not payment:
                    print(oid, classify(gateway, attempts, expected, o.payment_order_id)); continue
                if _payment_capture_issue(o, payment) or Order.query.filter(Order.id != oid, Order.payment_id == payment['id']).first():
                    print(oid, 'capture_review'); continue
                if commit:
                    response, status = _save_captured_payment(o, payment, 'Checkout')
                    print(oid, 'handler_status', status)
                else:
                    print(oid, 'verified_capture_candidate_no_write')
            except Exception as exc:
                print(oid, 'review_required', type(exc).__name__)
            finally:
                db.session.rollback()
                db.session.remove()
        print('Reviewed:', len(ids), 'Next after:', ids[-1] if ids else after, 'Commit:', commit)

if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--commit', action='store_true')
    p.add_argument('--after', type=int, default=0)
    p.add_argument('--limit', type=int, default=50)
    a = p.parse_args()
    if not 1 <= a.limit <= 100 or a.after < 0:
        p.error('Invalid pagination')
    run(a.commit, a.after, a.limit)
