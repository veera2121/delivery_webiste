"""Internal transaction helper. No commits. Any confirmed refund disqualifies
an award, subject to business approval. Spent/reserved credits require review;
never debit unrelated credits or guess legacy lot ownership."""
from datetime import datetime
from extensions import db
from models import Order, OrderRefund, Customer
from rewards_models import CustomerReferral, ReferralCampaign, WalletCreditLot, WalletTransaction, WalletRedemptionAllocation, WalletReservation

def reverse_referral(referral_id):
    initial = db.session.get(CustomerReferral, referral_id)
    if not initial:
        raise ValueError('Unknown referral')
    ReferralCampaign.query.filter_by(id=initial.campaign_id).with_for_update().one()
    row = CustomerReferral.query.filter_by(id=referral_id).populate_existing().with_for_update().one()
    if row.status == 'reversed':
        return {'status':'already_reversed'}
    if row.status != 'rewarded' or not row.qualifying_order_id:
        raise ValueError('No qualifying award')
    order = Order.query.filter_by(id=row.qualifying_order_id).populate_existing().with_for_update().one()
    if order.customer_id != row.referred_id:
        raise ValueError('Order ownership mismatch')
    from wallet_cod_refunds import has_cash_refund
    if not OrderRefund.query.filter_by(order_pk=order.id, status='processed').first() and not has_cash_refund(order.id):
        return {'status':'no_confirmed_refund'}
    Customer.query.filter(Customer.id.in_([row.referrer_id,row.referred_id])).order_by(Customer.id).with_for_update().all()
    total = 0
    spent = 0
    prefix = f'referral:{row.campaign_id}:{row.id}:'
    for cid, suffix in [(row.referrer_id,'referrer'),(row.referred_id,'friend')]:
        ref = prefix+suffix
        entry = WalletTransaction.query.filter_by(reference=ref).one_or_none()
        if not entry:
            continue
        lot = WalletCreditLot.query.filter_by(credit_reference=ref).populate_existing().with_for_update().one_or_none()
        if not lot or lot.customer_id != cid or entry.customer_id != cid or entry.kind != 'credit' or entry.amount_paise != lot.original_paise:
            raise ValueError('Credit linkage missing or inconsistent; manual review')
        if lot.revoked_at:
            continue
        amount = lot.remaining_paise
        spent += lot.original_paise - amount
        lot.remaining_paise = 0
        lot.revoked_at = datetime.utcnow()
        db.session.add(WalletTransaction(customer_id=cid, reference='reverse:'+ref, kind='reversal', amount_paise=-amount))
        total += amount
    row.status = 'reversal_review' if spent else 'reversed'
    db.session.flush()
    return {'status':row.status,'removed_paise':total,'spent_or_reserved_paise':spent}
