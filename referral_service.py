"""Referral attribution only; issuance deliberately disabled pending payment audit."""
import secrets
from extensions import db
from models import Customer
from rewards_models import CustomerReferralCode, CustomerReferral, ReferralCampaign

def code_for(customer_id):
    Customer.query.filter_by(id=customer_id).with_for_update().one()
    row = db.session.get(CustomerReferralCode, customer_id)
    if row is None:
        row = CustomerReferralCode(customer_id=customer_id, code='RG'+secrets.token_hex(12).upper())
        db.session.add(row)
        db.session.flush()
    return row.code

def attribute(customer_id, code):
    if not isinstance(code, str) or not code.strip():
        return False
    campaign = db.session.get(ReferralCampaign, 1)
    from rewards_activation import active
    if not active(campaign,'referral'):
        return False
    owner = CustomerReferralCode.query.filter_by(code=code.strip().upper()).first()
    if not owner or owner.customer_id == customer_id:
        return False
    if db.session.query(CustomerReferral.id).filter_by(referred_id=customer_id).first():
        return False
    db.session.add(CustomerReferral(referrer_id=owner.customer_id, referred_id=customer_id, campaign_id=campaign.id))
    return True
