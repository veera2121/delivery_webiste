from datetime import datetime
from extensions import db

class EngagementPreference(db.Model):
    __tablename__ = 'engagement_preference'
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), primary_key=True)
    opted_in = db.Column(db.Boolean, nullable=False, default=False)
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    city = db.Column(db.String(100))
    context_at = db.Column(db.DateTime)
    cart_restaurant_id = db.Column(db.Integer)
    cart_hash = db.Column(db.String(64))
    cart_changed_at = db.Column(db.DateTime)
    last_active = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class EngagementDevice(db.Model):
    __tablename__ = 'engagement_device'
    token = db.Column(db.String(512), primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    platform = db.Column(db.String(10), nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

class EngagementMessage(db.Model):
    __tablename__ = 'engagement_message'
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('customer.id'), nullable=False, index=True)
    key = db.Column(db.String(100), nullable=False)
    title = db.Column(db.String(120), nullable=False)
    body = db.Column(db.String(500), nullable=False)
    state = db.Column(db.String(20), nullable=False, default='queued')
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    opened_at = db.Column(db.DateTime)
    target_restaurant_id = db.Column(db.Integer)
    read_at = db.Column(db.DateTime)
    scheduled_at = db.Column(db.DateTime)
    sent_at = db.Column(db.DateTime)
    platform = db.Column(db.String(10), nullable=False, default="both", server_default="both")
    __table_args__ = (db.UniqueConstraint('customer_id','key',name='uq_engagement_customer_key'),)

class EngagementSettings(db.Model):
    __tablename__ = 'engagement_settings'
    id = db.Column(db.Integer, primary_key=True)
    paused = db.Column(db.Boolean, nullable=False, default=True)
    abandoned = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    nearby = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    offers = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    meal = db.Column(db.Boolean, nullable=False, default=False)
    inactive = db.Column(db.Boolean, nullable=False, default=False)
    wallet = db.Column(db.Boolean, nullable=False, default=False)
