"""Read-only gateway reconciliation and rollback-only cancellation rehearsal."""
from datetime import datetime, timedelta
import argparse


def classify(gateway, attempts, expected, gateway_id):
    if gateway.get('id') != gateway_id or gateway.get('currency') != 'INR' or gateway.get('amount') != expected:
        return 'gateway_mismatch'
    items = attempts.get('items')
    if not isinstance(items, list) or attempts.get('count') != len(items):
        return 'incomplete_attempts'
    if any(p.get('order_id') != gateway_id for p in items):
        return 'gateway_mismatch'
    captures = [p for p in items if p.get('status') == 'captured']
    if captures:
        if len(captures) != 1 or captures[0].get('amount') != expected or captures[0].get('currency') != 'INR' or captures[0].get('amount_refunded') != 0 or not captures[0].get('id'):
            return 'capture_review'
        return 'captured_review'
    if gateway.get('status') == 'paid':
        return 'capture_review'
    if any(p.get('status') == 'authorized' for p in items):
        return 'authorized_hold'
    return 'hold_gateway_order'  # Failed attempts do not close a Razorpay order.


def run(check_gateway=False, limit=50):
    from app import app, razorpay_client
    from extensions import db
    from models import Order
    from sqlalchemy import or_, and_
    from wallet_order_payment import _order, release_uninitiated_order
    from wallet_cancel import restore_cancelled_cod
    from wallet_checkout import paise
    with app.app_context():
        ids = [r[0] for r in db.session.query(Order.id).filter(
            Order.wallet_reservation_id.isnot(None),
            or_(Order.status == 'Cancelled', and_(Order.status == 'Pending Payment', Order.created_at < datetime.utcnow()-timedelta(minutes=15)))
        ).order_by(Order.id).limit(limit).all()]
        db.session.rollback()
        for oid in ids:
            try:
                order = _order(oid)
                if order.payment_order_id:
                    if not check_gateway:
                        result = 'gateway_check_not_requested'
                    else:
                        gateway = razorpay_client.order.fetch(order.payment_order_id)
                        attempts = razorpay_client.order.payments(order.payment_order_id)
                        result = classify(gateway, attempts, paise(order.final_total), order.payment_order_id)
                elif order.status == 'Cancelled' and order.payment_type == 'COD':
                    result = 'COD restoration rehearsal: '+str(restore_cancelled_cod(oid))
                elif order.status == 'Cancelled' and order.payment_type == 'Online':
                    result = 'Uninitiated release rehearsal: '+str(release_uninitiated_order(oid))
                else:
                    result = 'manual_review'
                print(oid, result)
            except Exception as exc:
                print(oid, 'review_required', type(exc).__name__)
            finally:
                db.session.rollback()
                db.session.remove()
        print('Reviewed:', len(ids), '| No changes committed')

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-gateway', action='store_true', help='Read Razorpay using configured credentials')
    parser.add_argument('--limit', type=int, default=50)
    args = parser.parse_args()
    if not 1 <= args.limit <= 500:
        parser.error('limit must be 1..500')
    run(args.check_gateway, args.limit)
