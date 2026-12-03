from datetime import datetime, timedelta, timezone
import secrets
from flask import (Blueprint, request, jsonify, render_template, redirect,
                   url_for, flash, session, abort)
from sqlalchemy import select, func, case, cast, Numeric
from sqlalchemy.exc import IntegrityError
from models import (db, Restaurant, Order, OrderItem, Customer,
                    DeliveryLocationSettings, RuchigoCoupon, RuchigoCouponRedemption)
from coupon_service import CouponError, normalize_code, money, check_coupon

IST = timezone(timedelta(hours=5, minutes=30))


def parse_ist(value):
    return datetime.strptime(value, '%Y-%m-%dT%H:%M').replace(
        tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def csrf_token():
    if 'ruchigo_coupon_csrf' not in session:
        session['ruchigo_coupon_csrf'] = secrets.token_urlsafe(32)
    return session['ruchigo_coupon_csrf']


def check_csrf():
    saved = session.get('ruchigo_coupon_csrf', '')
    supplied = request.form.get('coupon_csrf', '')
    if not saved or not secrets.compare_digest(saved, supplied):
        abort(403)


def register_coupon_routes(app, admin_required, get_authenticated_customer):
    bp = Blueprint('ruchigo_coupons', __name__)

    def delivery_location_context():
        """Use the configured delivery locations, not legacy restaurant text."""
        locations = db.session.execute(select(DeliveryLocationSettings).order_by(
            func.lower(DeliveryLocationSettings.location),
            DeliveryLocationSettings.id)).scalars().all()
        assigned_ids = set(db.session.execute(select(Restaurant.delivery_location_id)
            .where(Restaurant.delivery_location_id.is_not(None)).distinct()).scalars().all())
        options = []
        names = {}
        for location in locations:
            names[location.id] = location.location
            notes = []
            if not location.is_active:
                notes.append('Inactive')
            if not location.delivery_enabled:
                notes.append('Delivery disabled')
            if location.id not in assigned_ids:
                notes.append('No assigned restaurants')
            options.append(dict(id=location.id, name=location.location,
                selectable=location.id in assigned_ids,
                note='; '.join(notes)))
        return dict(delivery_locations=options, location_names=names)

    def validate_delivery_location(location_id):
        if location_id is None:
            return
        if db.session.get(DeliveryLocationSettings, location_id) is None:
            raise CouponError('Selected delivery location does not exist.')
        if not db.session.execute(select(Restaurant.id).where(
                Restaurant.delivery_location_id == location_id).limit(1)).first():
            raise CouponError('No restaurant is assigned to that delivery location.')

    @bp.post('/api/app/coupons/validate')
    def validate():
        customer = get_authenticated_customer()
        if customer is None:
            return jsonify(success=False, message='Please sign in to apply a coupon.'), 401
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            app.logger.warning('COUPON VALIDATION FAILED: Invalid JSON object')
            return jsonify(success=False, message='Invalid request.'), 400
        try:
            restaurant = db.session.get(Restaurant, int(data.get('restaurant_id')))
            if restaurant is None:
                raise CouponError('Invalid restaurant.')
            # Preview ONLY: client subtotal is not trusted for order placement.
            coupon, discount = check_coupon(data.get('code'), customer.id,
                data.get('food_subtotal'), restaurant.delivery_location_id,
                data.get('payment_type'))
            return jsonify(success=True, code=coupon.code, title=coupon.title,
                discount=float(discount), estimated=True,
                payment_method=coupon.payment_method,
                required_payment_method="upi" if coupon.payment_method == "upi" else None,
                message=f'Estimated savings ₹{discount:.2f}. Final eligibility checked at checkout.')
        except (CouponError, TypeError, ValueError, OverflowError) as e:
            # Log bounded, escaped request fields only; never log cookies,
            # authorization headers, phone numbers or the complete request.
            def log_value(value):
                return repr(value)[:120].replace('\n', '\\n').replace('\r', '\\r')

            app.logger.warning(
                "\n========== COUPON VALIDATION FAILED ==========\n"
                "COUPON CODE: %s\n"
                "RESTAURANT ID: %s\n"
                "FOOD SUBTOTAL: %s\n"
                "PAYMENT TYPE: %s\n"
                "ONLINE COUPONS ENABLED: %s\n"
                "UPI COUPONS ENABLED: %s\n"
                "ERROR TYPE: %s\n"
                "ERROR: %s\n"
                "==============================================",
                log_value(data.get('code')),
                log_value(data.get('restaurant_id')),
                log_value(data.get('food_subtotal')),
                log_value(data.get('payment_type')),
                app.config.get('RUCHIGO_ONLINE_COUPONS_ENABLED', False),
                app.config.get('RUCHIGO_UPI_COUPONS_ENABLED', False),
                type(e).__name__,
                log_value(str(e)),
            )
            return jsonify(success=False, message=str(e) if isinstance(e, CouponError)
                           else 'Invalid cart.'), 400

    @bp.get('/api/app/coupons')
    def public_coupons():
        now = datetime.utcnow()
        coupons = db.session.execute(select(RuchigoCoupon).where(
            RuchigoCoupon.is_public.is_(True), RuchigoCoupon.is_active.is_(True),
            RuchigoCoupon.starts_at <= now, RuchigoCoupon.expires_at > now)).scalars()
        return jsonify(success=True, coupons=[dict(code=c.code, title=c.title,
            discount_type=c.discount_type, discount_value=float(c.discount_value),
            min_order_amount=float(c.min_order_amount), max_discount=float(c.max_discount),
            location_id=c.location_id, payment_method=c.payment_method,
            expires_at=c.expires_at.isoformat()+'Z') for c in coupons])

    @bp.route('/admin/coupons', methods=['GET', 'POST'])
    @admin_required
    def dashboard():
        if request.method == 'POST':
            check_csrf()
            try:
                f = request.form
                code = normalize_code(f.get('code') or 'SUNDAY-' + secrets.token_hex(3).upper())
                title = f.get('title', '').strip()
                kind = f.get('discount_type')
                value, minimum, cap = map(money, (f.get('discount_value'), f.get('minimum'), f.get('cap')))
                limit, per_customer = int(f.get('max_usage')), int(f.get('per_customer_limit'))
                start, end = parse_ist(f.get('starts_at')), parse_ist(f.get('expires_at'))
                payment = f.get('payment_method')
                location = int(f['location_id']) if f.get('location_id') else None
                if not title or len(title) > 120 or kind not in ('flat', 'percent'):
                    raise CouponError('Enter a valid title and discount type.')
                if min(value, minimum, cap) <= 0 or (kind == 'percent' and value > 100):
                    raise CouponError('Invalid discount values.')
                if not 1 <= per_customer <= limit <= 100000 or end <= start or end <= datetime.utcnow():
                    raise CouponError('Invalid usage limits or validity period.')
                if payment not in ('cod','online','all','upi') or (location is not None and location <= 0):
                    raise CouponError('Invalid location or payment method.')
                validate_delivery_location(location)
                db.session.add(RuchigoCoupon(code=code, title=title, discount_type=kind,
                    discount_value=value, min_order_amount=minimum, max_discount=cap,
                    max_usage=limit, per_customer_limit=per_customer, starts_at=start,
                    expires_at=end, location_id=location, payment_method=payment,
                    is_public=f.get('is_public') == '1', is_active=False))
                db.session.commit()
                flash(f'Coupon {code} created. Review and enable it.', 'success')
            except (CouponError, ValueError, TypeError, OverflowError, IntegrityError) as e:
                db.session.rollback()
                flash(str(e) if isinstance(e, CouponError) else 'Invalid fields or duplicate code.', 'danger')
            return redirect(url_for('ruchigo_coupons.dashboard'))
        totals = select(RuchigoCouponRedemption.coupon_id.label('cid'),
            func.count().label('uses'), func.sum(RuchigoCouponRedemption.discount_amount).label('spent')
            ).group_by(RuchigoCouponRedemption.coupon_id).subquery()
        rows = db.session.execute(select(RuchigoCoupon, func.coalesce(totals.c.uses, 0),
            func.coalesce(totals.c.spent, 0)).outerjoin(totals, totals.c.cid == RuchigoCoupon.id)
            .order_by(RuchigoCoupon.id.desc())).all()
        def local(dt):
            return dt.replace(tzinfo=timezone.utc).astimezone(IST).strftime('%d %b %Y, %I:%M %p')
        return render_template('admin/coupons.html', rows=rows, local=local,
            now=datetime.utcnow(), coupon_csrf=csrf_token(),
            **delivery_location_context())

    @bp.route('/admin/coupons/<int:coupon_id>/edit', methods=['GET', 'POST'])
    @admin_required
    def edit(coupon_id):
        query = select(RuchigoCoupon).where(RuchigoCoupon.id == coupon_id)
        if request.method == 'POST':
            check_csrf()
            # Same row lock as order redemption: prevents editing during redemption.
            query = query.with_for_update()
        coupon = db.session.execute(query).scalar_one_or_none()
        if coupon is None:
            abort(404)
        counts = select(RuchigoCouponRedemption.customer_id,
                        func.count().label('uses')).where(
            RuchigoCouponRedemption.coupon_id == coupon_id
        ).group_by(RuchigoCouponRedemption.customer_id).subquery()
        used, highest = db.session.execute(select(
            func.coalesce(func.sum(counts.c.uses), 0),
            func.coalesce(func.max(counts.c.uses), 0)
        )).one()
        used, highest = int(used), int(highest)
        if request.method == 'POST':
            try:
                f = request.form
                title = f.get('title', '').strip()
                limit, per_customer = int(f.get('max_usage')), int(f.get('per_customer_limit'))
                end = parse_ist(f.get('expires_at'))
                if not title or len(title) > 120:
                    raise CouponError('Enter a valid campaign name.')
                if not 1 <= per_customer <= limit <= 100000:
                    raise CouponError('Invalid usage limits.')
                if limit < used or per_customer < highest:
                    raise CouponError('Limits cannot be lower than existing redemption counts.')
                # Eligibility can change for future orders, even after redemption.
                # Require both submitted fields so an old form cannot accidentally
                # broaden an existing campaign to all delivery locations.
                if 'location_id' not in f or 'payment_method' not in f:
                    raise CouponError('Reload the edit page and select location and payment method.')
                payment = f.get('payment_method')
                location = int(f['location_id']) if f.get('location_id') else None
                if payment not in ('cod', 'online', 'all', 'upi') or (location is not None and location <= 0):
                    raise CouponError('Invalid location or payment method.')
                # An unchanged legacy location may remain selected, but a new
                # selection must exist and have assigned restaurants.
                if location != coupon.location_id:
                    validate_delivery_location(location)
                if used:
                    # Protect the original code, pricing terms and start date.
                    # Eligibility fields are intentionally editable for future orders.
                    start = coupon.starts_at
                    # Compare minute-precision inputs without losing stored seconds.
                    if end == coupon.expires_at.replace(second=0, microsecond=0):
                        end = coupon.expires_at
                    if end != coupon.expires_at and end <= datetime.utcnow():
                        raise CouponError('A changed expiry must be in the future.')
                    latest = db.session.execute(select(func.max(
                        RuchigoCouponRedemption.created_at)).where(
                        RuchigoCouponRedemption.coupon_id == coupon_id)).scalar_one()
                    if latest is not None and end <= latest:
                        raise CouponError('Expiry must be after all existing redemptions.')
                else:
                    code = normalize_code(f.get('code'))
                    kind = f.get('discount_type')
                    value, minimum, cap = map(money, (f.get('discount_value'), f.get('minimum'), f.get('cap')))
                    start = parse_ist(f.get('starts_at'))
                    if kind not in ('flat', 'percent') or min(value, minimum, cap) <= 0 or (kind == 'percent' and value > 100):
                        raise CouponError('Invalid discount values.')
                    if end <= datetime.utcnow():
                        raise CouponError('Expiry must be in the future.')
                    coupon.code = code
                    coupon.discount_type = kind
                    coupon.discount_value = value
                    coupon.min_order_amount = minimum
                    coupon.max_discount = cap
                    coupon.starts_at = start
                if end <= start:
                    raise CouponError('Expiry must be after the start date.')
                # Save eligibility for both used and unused coupons. Existing
                # orders and immutable redemption records are not modified.
                coupon.payment_method = payment
                coupon.location_id = location
                coupon.title = title
                coupon.max_usage = limit
                coupon.per_customer_limit = per_customer
                coupon.expires_at = end
                coupon.is_public = f.get('is_public') == '1'
                db.session.commit()
                flash(f'Coupon {coupon.code} updated. Redemption history preserved.', 'success')
                return redirect(url_for('ruchigo_coupons.dashboard'))
            except (CouponError, ValueError, TypeError, OverflowError, IntegrityError) as e:
                db.session.rollback()
                flash(str(e) if isinstance(e, CouponError) else 'Invalid fields or duplicate code.', 'danger')
                return redirect(url_for('ruchigo_coupons.edit', coupon_id=coupon_id))
        def local_input(dt):
            return dt.replace(tzinfo=timezone.utc).astimezone(IST).strftime('%Y-%m-%dT%H:%M')
        return render_template('admin/coupon_edit.html', coupon=coupon,
            used=used, highest=highest, locked=used > 0,
            local_input=local_input, coupon_csrf=csrf_token(),
            **delivery_location_context())

    @bp.post('/admin/coupons/<int:coupon_id>/toggle')
    @admin_required
    def toggle(coupon_id):
        check_csrf()
        coupon = db.session.execute(select(RuchigoCoupon).where(
            RuchigoCoupon.id == coupon_id).with_for_update()).scalar_one_or_none()
        if not coupon:
            abort(404)
        if not coupon.is_active and coupon.expires_at <= datetime.utcnow():
            flash('Expired coupons cannot be enabled.', 'danger')
        else:
            coupon.is_active = not coupon.is_active
        db.session.commit()
        return redirect(url_for('ruchigo_coupons.dashboard'))

    @bp.get('/admin/coupons/<int:coupon_id>/redemptions')
    @admin_required
    def redemptions(coupon_id):
        coupon = db.get_or_404(RuchigoCoupon, coupon_id)
        R = RuchigoCouponRedemption
        O = Order
        scope = R.coupon_id == coupon_id

        # Round each stored monetary amount to paise before aggregation.
        def amount(column):
            return cast(func.coalesce(column, 0), Numeric(18, 2))

        def total(expression):
            return func.coalesce(func.sum(expression), 0)

        status = func.lower(func.trim(func.coalesce(O.status, '')))
        cancelled = status.in_(['cancelled', 'canceled', 'cna'])
        original_delivery = amount(func.coalesce(O.original_delivery_charge, O.delivery_charge))
        gross = amount(O.items_total) + original_delivery + amount(O.extra_charge)
        before_coupon = amount(O.final_total) + amount(O.discount)
        summary = db.session.execute(select(
            func.count(R.id).label('orders'),
            func.count(func.distinct(R.customer_id)).label('customers'),
            total(amount(O.items_total)).label('food'),
            total(gross).label('original'),
            total(before_coupon).label('before_coupon'),
            total(amount(R.discount_amount)).label('allocated'),
            total(amount(O.discount)).label('stored_discount'),
            total(amount(O.final_total)).label('payable'),
            total(amount(O.restaurant_offer_discount)).label('restaurant_savings'),
            total(original_delivery - amount(O.delivery_charge)).label('delivery_savings'),
            total(amount(O.coins_discount_amount)).label('coin_savings'),
            total(amount(O.manual_discount)).label('manual_savings'),
            total(case((status == 'delivered', 1), else_=0)).label('delivered'),
            total(case((cancelled, 1), else_=0)).label('cancelled'),
            total(case((O.original_delivery_charge.is_(None), 1), else_=0)).label('missing_original_delivery'),
            total(case((status == 'delivered', amount(R.discount_amount)), else_=0)).label('delivered_allocated'),
        ).select_from(R).join(O, O.id == R.order_id).where(scope)).mappings().one()
        summary = dict(summary)
        summary['remaining'] = max(0, coupon.max_usage - summary['orders'])
        summary['other'] = summary['orders'] - summary['delivered'] - summary['cancelled']
        summary['budget'] = money(coupon.max_discount) * coupon.max_usage
        summary['remaining_budget'] = max(money(0), summary['budget'] - summary['allocated'])
        summary['usage_pct'] = min(100, 100 * summary['orders'] / max(1, coupon.max_usage))

        # Pagination applies to details only, not campaign statistics.
        page_size = 25
        pages = max(1, (summary['orders'] + page_size - 1) // page_size)
        page = min(pages, max(1, request.args.get('page', 1, type=int)))
        rows = db.session.execute(select(R, O, Customer, Restaurant, DeliveryLocationSettings)
            .select_from(R).join(O, O.id == R.order_id)
            .outerjoin(Customer, Customer.id == R.customer_id)
            .outerjoin(Restaurant, Restaurant.id == O.restaurant_id)
            .outerjoin(DeliveryLocationSettings, DeliveryLocationSettings.id == O.delivery_location_id)
            .where(scope).order_by(R.id.desc())
            .offset((page - 1) * page_size).limit(page_size)).all()

        order_ids = [o.id for r, o, customer, restaurant, location in rows]
        customer_ids = {r.customer_id for r, o, customer, restaurant, location in rows}
        items_by_order = {}
        if order_ids:
            for item in db.session.execute(select(OrderItem).where(
                OrderItem.order_id.in_(order_ids)).order_by(OrderItem.id)).scalars():
                items_by_order.setdefault(item.order_id, []).append(item)
        campaign_counts = {}
        account_counts = {}
        if customer_ids:
            campaign_counts = dict(db.session.execute(select(R.customer_id, func.count(R.id))
                .where(scope, R.customer_id.in_(customer_ids)).group_by(R.customer_id)).all())
            account_counts = dict(db.session.execute(select(O.customer_id, func.count(O.id))
                .where(O.customer_id.in_(customer_ids)).group_by(O.customer_id)).all())

        def local(dt):
            if dt is None:
                return '—'
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(IST).strftime('%d %b %Y, %I:%M %p')

        details = []
        for r, o, customer, restaurant, location in rows:
            items = items_by_order.get(o.id, [])
            active = [i for i in items if not i.is_removed]
            food = money(o.items_total or 0)
            delivery = money(o.delivery_charge or 0)
            old_delivery = money(o.original_delivery_charge if o.original_delivery_charge is not None else delivery)
            extra = money(o.extra_charge or 0)
            offer = money(o.restaurant_offer_discount or 0)
            coins = money(o.coins_discount_amount or 0)
            manual = money(o.manual_discount or 0)
            discount = money(o.discount or 0)
            payable = money(o.final_total or 0)
            original = food + old_delivery + extra
            ledger = money(r.discount_amount)
            active_total = sum((money(i.price or 0) * (i.quantity or 0) for i in active), money(0))
            details.append(dict(r=r, o=o, customer=customer, restaurant=restaurant,
                location=location, items=items, active_qty=sum(i.quantity or 0 for i in active),
                active_total=active_total, food=food, delivery=delivery, old_delivery=old_delivery,
                extra=extra, offer=offer, coins=coins, manual=manual, discount=discount,
                ledger=ledger, payable=payable, original=original, before_coupon=payable+discount,
                delivery_savings=old_delivery-delivery, savings=original-payable,
                consistent=(ledger == discount and o.coupon_used == coupon.code
                    and r.customer_id == o.customer_id and payable == money(o.get_final_total())
                    and active_total == food-offer),
                campaign_uses=campaign_counts.get(r.customer_id, 0),
                account_orders=account_counts.get(r.customer_id, 0)))
        response = app.make_response(render_template('admin/coupon_redemptions.html',
            coupon=coupon, summary=summary, details=details, page=page, pages=pages,
            has_next=page < pages, local=local, now=datetime.utcnow()))
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    app.register_blueprint(bp)
