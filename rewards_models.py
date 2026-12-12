from datetime import datetime
from extensions import db

class ReferralCampaign(db.Model):
    __tablename__ = 'referral_campaign'
    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    referrer_paise = db.Column(db.Integer, nullable=False, default=3000)
    friend_paise = db.Column(db.Integer, nullable=False, default=2000)
    minimum_paise = db.Column(db.Integer, nullable=False, default=29900)
    budget_paise = db.Column(db.Integer, nullable=False, default=500000)
    validity_days = db.Column(db.Integer, nullable=False, default=30)

    monthly_limit = db.Column(db.Integer, nullable=False, default=20, server_default=db.text("20"))
    redemption_percent = db.Column(db.Integer, nullable=False, default=20, server_default=db.text("20"))
    redemption_max_paise = db.Column(db.Integer, nullable=False, default=5000, server_default=db.text("5000"))
    redemption_min_paise = db.Column(db.Integer, nullable=False, default=19900, server_default=db.text("19900"))
    allow_food = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text("true"))
    allow_grocery = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text("true"))
    allow_bakery = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text("true"))
    allow_cod = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text("true"))
    allow_online = db.Column(db.Boolean, nullable=False, default=True, server_default=db.text("true"))
    allow_coupons = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))
    allow_coins = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))
    referral_requested = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))
    redemption_requested = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))
    starts_at = db.Column(db.DateTime, nullable=True)
    ends_at = db.Column(db.DateTime, nullable=True)

class CustomerWallet(db.Model):
    __tablename__ = 'customer_wallet'
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), primary_key=True)

class WalletCreditLot(db.Model):
    __tablename__ = 'wallet_credit_lot'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer_wallet.customer_id'), nullable=False, index=True)
    credit_reference = db.Column(db.String(180), nullable=True, unique=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    original_paise = db.Column(db.Integer, nullable=False)
    remaining_paise = db.Column(db.Integer, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    __table_args__ = (db.CheckConstraint('remaining_paise >= 0 AND remaining_paise <= original_paise'),)

class WalletTransaction(db.Model):
    __tablename__ = 'wallet_transaction'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer_wallet.customer_id'), nullable=False, index=True)
    reference = db.Column(db.String(180), nullable=False, unique=True)
    kind = db.Column(db.String(24), nullable=False)
    amount_paise = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class WalletReservation(db.Model):
    __tablename__ = 'wallet_reservation'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer_wallet.customer_id'), nullable=False, index=True)
    reference = db.Column(db.String(120), nullable=False, unique=True)
    amount_paise = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='reserved')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class WalletRedemptionAllocation(db.Model):
    __tablename__ = 'wallet_redemption_allocation'
    reservation_id = db.Column(db.Integer, db.ForeignKey('wallet_reservation.id'), primary_key=True)
    lot_id = db.Column(db.Integer, db.ForeignKey('wallet_credit_lot.id'), primary_key=True)
    amount_paise = db.Column(db.Integer, nullable=False)

class CustomerReferralCode(db.Model):
    __tablename__ = 'customer_referral_code'
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), primary_key=True)
    code = db.Column(db.String(32), nullable=False, unique=True)

class CustomerReferral(db.Model):
    __tablename__ = 'customer_referral'
    id = db.Column(db.Integer, primary_key=True)
    referrer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False)
    referred_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, unique=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey('referral_campaign.id'), nullable=False)
    status = db.Column(db.String(24), nullable=False, default='registered')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    qualifying_order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=True, unique=True)
    __table_args__ = (db.CheckConstraint('referrer_id <> referred_id'),)
