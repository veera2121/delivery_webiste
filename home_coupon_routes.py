"""Public, location-scoped coupon discovery for the Flutter Home screen.

Register once after configuring the app and before serving requests.
This route does not redeem a coupon or change the checkout API.
"""
from datetime import datetime

from flask import jsonify, request
from sqlalchemy import func, or_, select

from models import db, DeliveryLocationSettings, Restaurant, RuchigoCoupon, RuchigoCouponRedemption


def register_home_coupon_routes(app):
    if "ruchigo_home_public_coupons" in app.view_functions:
        return

    @app.get("/api/app/coupons/home", endpoint="ruchigo_home_public_coupons")
    def home_public_coupons():
        name = (request.args.get("location") or "").strip()
        if not name or len(name) > 200:
            return jsonify(success=False, message="Select a delivery location."), 400

        def reply(location_id, location_name, coupons):
            response = jsonify(success=True, location_id=location_id,
                               location=location_name, coupons=coupons)
            response.headers["Cache-Control"] = "no-store"
            return response

        # Resolve the chosen service area against the canonical location table.
        L = DeliveryLocationSettings
        locations = db.session.execute(select(L).where(
            func.lower(func.trim(L.location)) == name.lower(),
            L.is_active.is_(True), L.delivery_enabled.is_(True),
        ).limit(2)).scalars().all()
        if len(locations) != 1:
            # Unknown, ambiguous or disabled area: never show another area's offers.
            return reply(None, name, [])
        location = locations[0]
        if not db.session.execute(select(Restaurant.id).where(
            Restaurant.delivery_location_id == location.id
        ).limit(1)).first():
            return reply(location.id, location.location, [])

        C = RuchigoCoupon
        R = RuchigoCouponRedemption
        now = datetime.utcnow()  # Coupon timestamps are stored UTC-naive.
        online_enabled = bool(app.config.get("RUCHIGO_ONLINE_COUPONS_ENABLED", False))
        upi_enabled = online_enabled and bool(app.config.get("RUCHIGO_UPI_COUPONS_ENABLED", False))
        methods = ["cod", "all"]
        if online_enabled:
            methods.append("online")
        if upi_enabled:
            methods.append("upi")

        uses = select(func.count(R.id)).where(R.coupon_id == C.id).correlate(C).scalar_subquery()
        coupons = db.session.execute(select(C).where(
            C.is_public.is_(True), C.is_active.is_(True),
            C.starts_at <= now, C.expires_at > now,
            or_(C.location_id == location.id, C.location_id.is_(None)),
            C.payment_method.in_(methods), uses < C.max_usage,
            C.discount_type.in_(["flat", "percent"]),
            C.discount_value > 0, C.max_discount > 0,
        ).order_by(C.expires_at.asc(), C.id.desc())).scalars().all()

        result = []
        for c in coupons:
            if c.discount_type == "percent" and c.discount_value > 100:
                continue
            # 'all' still supports COD when the online coupon feature is disabled.
            effective_method = "cod" if c.payment_method == "all" and not online_enabled else c.payment_method
            result.append(dict(
                id=c.id, code=c.code, title=c.title,
                discount_type=c.discount_type,
                discount_value=float(c.discount_value),
                min_order_amount=float(c.min_order_amount),
                max_discount=float(c.max_discount),
                location_id=c.location_id,
                payment_method=effective_method,
                expires_at=c.expires_at.isoformat() + "Z",
            ))
        return reply(location.id, location.location, result)
