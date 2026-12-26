"""Opt-in transaction runner. Default is rollback-only. Redemption remains disabled.
Use one worker; database locks protect individual transactions.
"""
import os
import logging
from extensions import db
from models import Order, OrderRefund
from rewards_models import CustomerReferral, ReferralCampaign
from referral_awards import stage_award
from wallet_cod_refunds import CashRefundConfirmation, has_cash_refund
from referral_reversal import reverse_referral
from wallet_cancel import restore_cancelled_cod
from wallet_order_payment import release_uninitiated_order
from wallet_refund_reconciliation import reconcile_processed_refunds

log = logging.getLogger(__name__)

def award(referral_id):
    r = db.session.get(CustomerReferral, referral_id)
    if not r:
        return {'eligible': False, 'reason': 'Missing referral'}
    c = ReferralCampaign.query.filter_by(id=r.campaign_id).populate_existing().with_for_update().one()
    from rewards_activation import active
    if not active(c,'referral'):
        return {'eligible': False, 'reason': 'Campaign disabled'}
    return stage_award(referral_id)

def process_order(order_id, commit=False):
    from wallet_order_payment import _order
    o = _order(order_id)
    if not o.wallet_reservation_id:
        return 'no_wallet'
    if o.payment_review_required and o.status == 'Cancelled' and o.cancel_reason == 'Wallet checkout expired after 15 minutes':
        from late_payment_refunds import process
        return process(o, commit=commit)
    if o.payment_type == 'Online' and (o.status == 'Pending Payment' or (o.status == 'Cancelled' and o.cancel_reason == 'Wallet checkout expired after 15 minutes')):
        from wallet_payment_recovery import recover
        return recover(o, commit=commit)
    if o.payment_type == 'COD' and has_cash_refund(o.id):
        return 'cash_refund_already_recorded'
    if o.status == 'Cancelled' and not o.payment_id and not o.payment_order_id and not o.payment_verified and o.payment_status != 'Paid':
        if o.payment_type == 'COD':
            return restore_cancelled_cod(o.id)
        if o.payment_type == 'Online':
            return release_uninitiated_order(o.id)
    if o.payment_type == 'Online' and OrderRefund.query.filter_by(order_pk=o.id,status='processed').first():
        return reconcile_processed_refunds(o.id)
    return 'hold_or_no_action'

def run_batch(cursor=0, limit=50, commit=False):
    if commit and os.environ.get('RUCHIGO_LIFECYCLE_COMMIT') != '1':
        raise RuntimeError('Commit switch disabled')
    cursor = cursor if isinstance(cursor, dict) else {}
    # Store query factories, never Query objects bound to a session which
    # may be removed during processing of an earlier task.
    tasks = [
        ('award', lambda: CustomerReferral.query.filter_by(status='registered'), CustomerReferral.id, award),
        ('reverse', lambda: CustomerReferral.query.filter(CustomerReferral.status=='rewarded', db.or_(CustomerReferral.qualifying_order_id.in_(db.session.query(OrderRefund.order_pk).filter_by(status='processed')), CustomerReferral.qualifying_order_id.in_(db.session.query(CashRefundConfirmation.order_id)))), CustomerReferral.id, reverse_referral),
        ('order', lambda: Order.query.filter(Order.wallet_reservation_id.isnot(None)), Order.id, lambda ident: process_order(ident, commit=commit)),
    ]
    next_cursor = {}
    for name, make_query, key, fn in tasks:
        # Each ID scan starts on the currently scoped session. Keep only
        # scalar IDs, and release that session even when the scan fails.
        try:
            ids = [x[0] for x in make_query().with_entities(key).filter(key > cursor.get(name,0)).order_by(key).limit(limit).all()]
            db.session.rollback()
        finally:
            db.session.remove()
        for ident in ids:
            try:
                result = fn(ident)
                if commit:
                    db.session.commit()
                else:
                    db.session.rollback()
                log.info('%s id=%s commit=%s result=%s',name,ident,commit,result)
            except Exception:
                db.session.rollback()
                log.exception('%s id=%s requires review',name,ident)
            finally:
                db.session.remove()
        next_cursor[name] = ids[-1] if len(ids)==limit else 0
    return next_cursor
