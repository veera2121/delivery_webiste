"""Staging award engine. No HTTP route, worker or automatic order hook.
Caller owns transaction. Never enable before refund reconciliation is integrated.
"""
from datetime import datetime, timedelta
from extensions import db
from models import Customer, Order, OrderRefund
from rewards_models import CustomerReferral, ReferralCampaign
from referral_qualification import preview
from wallet_service import credit


def stage_award(referral_id):
    """Exercise actual credit writes in a transaction; caller MUST roll back.
    Campaign may be disabled for this staging test. No commit is performed.
    """
    initial = db.session.get(CustomerReferral, referral_id)
    if initial is None:
        return {'eligible': False, 'reason': 'Referral not found'}
    campaign = ReferralCampaign.query.filter_by(id=initial.campaign_id).populate_existing().with_for_update().one()
    row = CustomerReferral.query.filter_by(id=referral_id).populate_existing().with_for_update().one()
    result = preview(row.id)
    if not result['eligible']:
        return result
    order = Order.query.filter_by(id=result['order_id']).populate_existing().with_for_update().one()
    result = preview(row.id)
    if not result['eligible'] or result['order_id'] != order.id:
        return dict(result, eligible=False, reason='Qualification changed')
    if OrderRefund.query.filter(OrderRefund.order_pk == order.id, OrderRefund.status.in_(['pending','processed'])).first():
        return dict(result, eligible=False, reason='Refund ledger requires review')
    # Lock both customer rows in stable order before wallet writes.
    Customer.query.filter(Customer.id.in_([row.referrer_id,row.referred_id])).order_by(Customer.id).with_for_update().all()
    expires = datetime.utcnow() + timedelta(days=campaign.validity_days)
    prefix = f'referral:{campaign.id}:{row.id}:'
    for customer_id, amount, suffix in [(row.referrer_id,campaign.referrer_paise,'referrer'),(row.referred_id,campaign.friend_paise,'friend')]:
        if amount:
            if not credit(customer_id,amount,prefix+suffix,expires):
                raise RuntimeError('Unexpected existing reward; rollback required')
    row.qualifying_order_id = order.id
    row.status = 'rewarded'
    db.session.flush()
    return dict(result, reason='Staged credits; rollback required', staged=True)


def test_award(referral_id):
    """Run isolated staging transaction and always discard writes."""
    if db.session.new or db.session.dirty or db.session.deleted:
        raise RuntimeError('Use a clean Flask shell session')
    try:
        with db.session.begin_nested() as tx:
            result = stage_award(referral_id)
            tx.rollback()
        return result
    finally:
        db.session.rollback()
