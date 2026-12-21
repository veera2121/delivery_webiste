"""Independent SQLAlchemy models. Uses the application's existing db instance."""
from extensions import db
from sqlalchemy.orm import deferred
from .policy import utc_now


class PromotionCampaign(db.Model):
    __tablename__ = "rg_promo_campaign"
    id = db.Column(db.Integer, primary_key=True)
    business_name = db.Column(db.String(160), nullable=False)
    category = db.Column(db.String(100), nullable=False, default="")
    title = db.Column(db.String(180), nullable=False)
    headline = db.Column(db.String(180), nullable=False, default="")
    description = db.Column(db.Text, nullable=False, default="")
    terms = db.Column(db.Text, nullable=False, default="")
    address = db.Column(db.String(500), nullable=False, default="")
    phone = db.Column(db.String(20), nullable=False, default="")
    whatsapp = db.Column(db.String(20), nullable=False, default="")
    website_url = db.Column(db.String(1000), nullable=False, default="")
    maps_url = db.Column(db.String(1000), nullable=False, default="")
    slot = db.Column(db.Integer, nullable=False)
    mode = db.Column(db.String(20), nullable=False)
    starts_at = db.Column(db.DateTime, nullable=False)
    ends_at = db.Column(db.DateTime, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    archived = db.Column(db.Boolean, nullable=False, default=False)
    payment_status = db.Column(db.String(20), nullable=False, default="pending")
    amount_paise = db.Column(db.Integer, nullable=False, default=0)
    payment_reference = db.Column(db.String(160), nullable=False, default="")
    pricing_id = db.Column(db.Integer, db.ForeignKey("rg_promo_price.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(db.DateTime, nullable=False, default=utc_now, onupdate=utc_now)
    targets = db.relationship("PromotionTarget", cascade="all, delete-orphan", lazy="selectin")
    images = db.relationship(
        "PromotionImage", cascade="all, delete-orphan",
        lazy="selectin", order_by="PromotionImage.sort_order"
    )
    __table_args__ = (
        db.CheckConstraint("slot IN (1, 2)", name="ck_rg_promo_slot"),
        db.CheckConstraint("mode IN ('exclusive', 'rotation')", name="ck_rg_promo_mode"),
        db.CheckConstraint("slot <> 1 OR mode = 'exclusive'", name="ck_rg_promo_top1_exclusive"),
        db.CheckConstraint("ends_at > starts_at", name="ck_rg_promo_dates"),
        db.CheckConstraint("amount_paise >= 0", name="ck_rg_promo_amount"),
        db.Index("ix_rg_promo_eligible", "slot", "enabled", "payment_status", "starts_at", "ends_at"),
    )

    @property
    def location_ids(self):
        return {target.location_id for target in self.targets}


class PromotionTarget(db.Model):
    __tablename__ = "rg_promo_target"
    campaign_id = db.Column(db.Integer, db.ForeignKey("rg_promo_campaign.id", ondelete="CASCADE"), primary_key=True)
    # Existing delivery-location IDs are validated against DeliveryLocationSettings.
    # No foreign key into existing tables, so this module cannot block their deletion.
    location_id = db.Column(db.Integer, primary_key=True, index=True)


class PromotionImage(db.Model):
    __tablename__ = "rg_promo_image"
    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("rg_promo_campaign.id", ondelete="CASCADE"), nullable=False, index=True)
    role = db.Column(db.String(20), nullable=False)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    filename = db.Column(db.String(100), nullable=False, default="promotion.jpg")
    mime = db.Column(db.String(30), nullable=False, default="image/jpeg")
    width = db.Column(db.Integer, nullable=False)
    height = db.Column(db.Integer, nullable=False)
    content = deferred(db.Column(db.LargeBinary, nullable=False))
    __table_args__ = (db.CheckConstraint("role IN ('banner', 'mobile', 'cover', 'logo', 'gallery')", name="ck_rg_promo_image_role"),)


class PromotionPrice(db.Model):
    __tablename__ = "rg_promo_price"
    id = db.Column(db.Integer, primary_key=True)
    slot = db.Column(db.Integer, nullable=False)
    mode = db.Column(db.String(20), nullable=False)
    days = db.Column(db.Integer, nullable=False)
    amount_paise = db.Column(db.Integer, nullable=False)
    __table_args__ = (
        db.UniqueConstraint("slot", "mode", "days", name="uq_rg_promo_price"),
        db.CheckConstraint("slot IN (1, 2) AND days > 0 AND amount_paise >= 0", name="ck_rg_promo_price"),
    )


class PromotionPlacement(db.Model):
    __tablename__ = "rg_promo_placement"
    order_pk = db.Column(db.Integer, primary_key=True)
    slot = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("rg_promo_campaign.id"), nullable=False, index=True)
    location_id = db.Column(db.Integer, nullable=False)
    assigned_at = db.Column(db.DateTime, nullable=False, default=utc_now)


class PromotionEvent(db.Model):
    __tablename__ = "rg_promo_event"
    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(db.Integer, db.ForeignKey("rg_promo_campaign.id"), nullable=False, index=True)
    order_pk = db.Column(db.Integer, nullable=False)
    slot = db.Column(db.Integer, nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    occurred_at = db.Column(db.DateTime, nullable=False, default=utc_now, index=True)
    __table_args__ = (
        db.UniqueConstraint("campaign_id", "order_pk", "kind", name="uq_rg_promo_event_once"),
        db.CheckConstraint("kind IN ('impression','popup_open','phone','whatsapp','website','directions')", name="ck_rg_promo_event_kind"),
        db.Index("ix_rg_promo_event_campaign_kind", "campaign_id", "kind"),
    )


PROMOTION_TABLES = (
    PromotionPrice.__table__, PromotionCampaign.__table__, PromotionTarget.__table__,
    PromotionImage.__table__, PromotionPlacement.__table__, PromotionEvent.__table__
)
