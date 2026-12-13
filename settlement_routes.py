import csv
import io
from datetime import date, datetime, timedelta

from flask import request, redirect, url_for, render_template, flash, Response, session
from sqlalchemy import func

from settlement_service import (
    generate_weekly_drafts,
    approve_settlement,
    record_payout,
    reconcile_cod,
    money,
    is_delivered,
    is_online,
    get_restaurant_commission_percent,
)


def register_settlement_routes(app, db, Order, OrderItem, Restaurant):
    """Register RucHiGO settlement routes.

    Location filtering uses Restaurant.delivery_location_id.
    This module does not register the separate COD bulk-handover routes.
    """
    from models import (
        SettlementLine,
        RestaurantSettlement,
        SettlementPayout,
        CODCollection,
        RestaurantSettlementTerms,
        DeliveryLocationSettings,
    )

    def _require_admin():
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login"))
        return None

    def _admin_name():
        return str(
            session.get("admin_username") or session.get("admin_name") or "admin"
        )[:120]

    def _get_location_context(raw_value=None):
        """Return validated location selection, location rows, and matching restaurant IDs."""
        location_filter = (
            request.values.get("location_id", "all")
            if raw_value is None
            else str(raw_value)
        )
        location_filter = (location_filter or "all").strip()

        locations = DeliveryLocationSettings.query.order_by(
            DeliveryLocationSettings.location.asc()
        ).all()

        valid_ids = {loc.id for loc in locations}
        if location_filter not in ("all", "unassigned"):
            try:
                location_id = int(location_filter)
                if location_id not in valid_ids:
                    location_filter = "all"
            except (TypeError, ValueError):
                location_filter = "all"

        if location_filter == "all":
            restaurant_ids = None
        elif location_filter == "unassigned":
            restaurant_ids = {
                rid
                for (rid,) in db.session.query(Restaurant.id)
                .filter(Restaurant.delivery_location_id.is_(None))
                .all()
            }
        else:
            location_id = int(location_filter)
            restaurant_ids = {
                rid
                for (rid,) in db.session.query(Restaurant.id)
                .filter(Restaurant.delivery_location_id == location_id)
                .all()
            }

        return location_filter, locations, restaurant_ids

    def _filtered_settlement_query(period_start=None, period_end=None, location_filter="all"):
        query = RestaurantSettlement.query.join(
            Restaurant, Restaurant.id == RestaurantSettlement.restaurant_id
        )

        if period_start is not None:
            query = query.filter(RestaurantSettlement.period_start == period_start)
        if period_end is not None:
            query = query.filter(RestaurantSettlement.period_end == period_end)

        if location_filter == "unassigned":
            query = query.filter(Restaurant.delivery_location_id.is_(None))
        elif location_filter != "all":
            try:
                location_id = int(location_filter)
            except (TypeError, ValueError):
                location_id = None
            if location_id is not None:
                query = query.filter(Restaurant.delivery_location_id == location_id)

        return query

    @app.route("/admin/settlements", methods=["GET", "POST"])
    def admin_settlements():
        guard = _require_admin()
        if guard:
            return guard

        today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()
        default_start = today
        default_end = today

        try:
            period_start = date.fromisoformat(
                request.values.get("start", default_start.isoformat())
            )
            period_end = date.fromisoformat(
                request.values.get("end", default_end.isoformat())
            )
            if period_end < period_start:
                raise ValueError("Week end cannot be before week start.")
        except ValueError:
            flash("Invalid date range. Please select a valid start and end date.", "danger")
            period_start, period_end = default_start, default_end

        location_filter, locations, filtered_restaurant_ids = _get_location_context()

        if request.method == "POST" and request.form.get("action") == "save_commission":
            try:
                restaurant_id = int(request.form.get("restaurant_id", "0"))
                restaurant = Restaurant.query.get(restaurant_id)
                if not restaurant:
                    raise ValueError("Restaurant not found.")

                # Prevent changing a restaurant outside the selected location via a forged form.
                if (
                    filtered_restaurant_ids is not None
                    and restaurant_id not in filtered_restaurant_ids
                ):
                    raise ValueError("That restaurant is outside the selected location.")

                rate = money(request.form.get("commission_percent"))
                if rate < 0 or rate > 100:
                    raise ValueError("Commission must be between 0 and 100%.")

                terms = RestaurantSettlementTerms.query.filter_by(
                    restaurant_id=restaurant_id
                ).first()
                if not terms:
                    terms = RestaurantSettlementTerms(restaurant_id=restaurant_id)
                    db.session.add(terms)

                terms.commission_percent = rate
                terms.updated_at = datetime.utcnow()
                terms.updated_by = _admin_name()
                db.session.commit()
                flash(
                    "Restaurant commission terms saved. This applies to new order snapshots only.",
                    "success",
                )
            except Exception as exc:
                db.session.rollback()
                flash(str(exc), "danger")

            return redirect(
                url_for(
                    "admin_settlements",
                    start=period_start.isoformat(),
                    end=period_end.isoformat(),
                    location_id=location_filter,
                )
            )

        if request.method == "POST" and request.form.get("action") == "generate":
            try:
                # NOTE: generate_weekly_drafts currently generates drafts across all locations.
                # The selected location filters the report after generation; it does not limit generation.
                generated = generate_weekly_drafts(
                    db,
                    Order,
                    Restaurant,
                    SettlementLine,
                    RestaurantSettlement,
                    CODCollection,
                    period_start,
                    period_end,
                )
                flash(
                    f"Draft generation completed. {len(generated)} restaurant settlement(s) reviewed across all locations.",
                    "success",
                )
            except Exception as exc:
                db.session.rollback()
                app.logger.exception("Settlement draft generation failed")
                flash(str(exc), "danger")

            return redirect(
                url_for(
                    "admin_settlements",
                    start=period_start.isoformat(),
                    end=period_end.isoformat(),
                    location_id=location_filter,
                )
            )

        settlements = _filtered_settlement_query(
            period_start, period_end, location_filter
        ).order_by(RestaurantSettlement.created_at.desc()).all()

        cod_pending = []
        history = []
        orders = Order.query.filter(func.lower(Order.status).in_(["delivered", "customer not available"])).order_by(Order.id.desc()).all()
        for order in orders:
            if filtered_restaurant_ids is not None and order.restaurant_id not in filtered_restaurant_ids:
                continue
            dt = order.delivered_time or order.not_delivered_time or order.updated_at
            if not dt or not period_start <= (dt + timedelta(hours=5, minutes=30)).date() <= period_end:
                continue
            items = OrderItem.query.filter_by(order_id=order.id, is_removed=False).all()
            lines = SettlementLine.query.filter_by(order_id=order.id).all()
            history.append(dict(order=order, items=items, lines=lines, complete=bool(items) and {i.id for i in items} == {l.order_item_id for l in lines}))
        ledger = RestaurantSettlement.query.order_by(RestaurantSettlement.id.desc()).all()
        paid_by = {}
        for p in SettlementPayout.query.all():
            paid_by[p.settlement_id] = paid_by.get(p.settlement_id, money(0)) + money(p.amount)
        ledger = [s for s in ledger if filtered_restaurant_ids is None or s.restaurant_id in filtered_restaurant_ids]

        restaurant_query = Restaurant.query
        if filtered_restaurant_ids is not None:
            restaurant_query = restaurant_query.filter(
                Restaurant.id.in_(filtered_restaurant_ids)
            )
        restaurants = restaurant_query.order_by(Restaurant.name.asc()).all()

        commission_terms = {
            term.restaurant_id: term.commission_percent
            for term in RestaurantSettlementTerms.query.all()
        }

        summary = {
            "count": len(settlements),
            "draft": sum(1 for s in settlements if s.status == "draft"),
            "approved": sum(1 for s in settlements if s.status == "approved"),
            "paid": sum(1 for s in settlements if s.status == "paid"),
            "payout": money(
                sum((money(s.payout_total) for s in settlements), money(0))
            ),
        }

        return render_template(
            "settlements.html",
            settlements=settlements,
            summary=summary,
            period_start=period_start,
            period_end=period_end,
            cod_pending=cod_pending, history=history, ledger=ledger, paid_by=paid_by, today=today,
            restaurants=restaurants,
            commission_terms=commission_terms,
            locations=locations,
            location_filter=location_filter,
        )

    @app.route("/admin/restaurant-finance/<int:restaurant_id>", methods=["GET", "POST"])
    def admin_restaurant_finance(restaurant_id):
        guard = _require_admin()
        if guard:
            return guard
        from settlement_service import _lock_settlement_generation, calculate_line
        from wallet_settlement_guard import validate_lines
        from decimal import Decimal
        restaurant = Restaurant.query.get_or_404(restaurant_id)
        today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()
        def day(o):
            dt = o.delivered_time or o.not_delivered_time or o.updated_at
            return (dt + timedelta(hours=5, minutes=30)).date() if dt else None
        def inspect(o):
            items = OrderItem.query.filter_by(order_id=o.id, is_removed=False).all()
            lines = SettlementLine.query.filter_by(order_id=o.id).all()
            if not is_delivered(o) or not day(o) or getattr(o, 'payment_review_required', False):
                return items, lines, 'Order requires review'
            if not items or len(items) != len(lines) or {i.id for i in items} != {l.order_item_id for l in lines}:
                return items, lines, 'Missing snapshots'
            by_id = {i.id:i for i in items}
            try:
                for l in lines:
                    i = by_id[l.order_item_id]
                    if l.restaurant_id != restaurant_id or l.quantity != i.quantity or money(l.customer_unit_price) != money(i.price):
                        raise ValueError('Item mismatch')
                    expected = calculate_line(l.restaurant_unit_price, i.price, i.quantity, l.commission_percent)
                    if any(money(getattr(l,k)) != money(expected[k]) for k in ('restaurant_gross','commission_amount','restaurant_payable','markup_amount','customer_item_value')):
                        raise ValueError('Legacy calculation requires review')
                validate_lines(o, lines, items)
            except ValueError as exc:
                return items, lines, str(exc)
            return items, lines, None
        if request.method == 'POST':
            try:
                _lock_settlement_generation(db)
                action = request.form.get('action')
                if action == 'review':
                    o = Order.query.filter_by(id=int(request.form['order_id']), restaurant_id=restaurant_id).with_for_update().one()
                    items, lines, issue = inspect(o)
                    if not is_delivered(o) or not day(o) or getattr(o,'payment_review_required',False) or not items or any(l.settlement_id is not None for l in lines):
                        raise ValueError('Only eligible unassigned orders can be corrected here.')
                    if not request.form.get('confirmed') or not request.form.get('reason','').strip():
                        raise ValueError('Confirm historical prices and enter evidence.')
                    old = {l.order_item_id:l for l in lines}
                    if set(old) - {i.id for i in items}:
                        raise ValueError('Removed item snapshots require manual review.')
                    for i in items:
                        base = Decimal(request.form['base_'+str(i.id)])
                        rate = Decimal(request.form['rate_'+str(i.id)])
                        if not base.is_finite() or not rate.is_finite():
                            raise ValueError('Invalid price or rate')
                        values = calculate_line(base,i.price,i.quantity,rate)
                        l = old.get(i.id)
                        if l is None:
                            l = SettlementLine(order_id=o.id,order_item_id=i.id,restaurant_id=restaurant_id)
                            db.session.add(l)
                        for k,v in values.items(): setattr(l,k,v)
                    db.session.flush()
                    _,_,issue = inspect(o)
                    if issue: raise ValueError(issue)
                    app.logger.warning('Finance price review order=%s admin=%s evidence=%s',o.id,_admin_name(),request.form['reason'][:500])
                    db.session.commit()
                    flash('Historical prices confirmed. Order ready for payment.','success')
                elif action == 'pay':
                    ids = sorted(set(int(x) for x in request.form.getlist('order_ids')))
                    if not ids: raise ValueError('Select verified unpaid orders.')
                    orders = Order.query.filter(Order.id.in_(ids),Order.restaurant_id==restaurant_id).order_by(Order.id).with_for_update().all()
                    if len(orders)!=len(ids): raise ValueError('Invalid order selection')
                    lines=[]
                    for o in orders:
                        _, ls, issue=inspect(o)
                        if issue or any(l.settlement_id is not None for l in ls): raise ValueError('Order already assigned or requires review')
                        lines.extend(ls)
                    total=lambda k: sum((money(getattr(l,k)) for l in lines),money(0))
                    st=RestaurantSettlement(restaurant_id=restaurant_id,period_start=min(day(o) for o in orders),period_end=max(day(o) for o in orders),status='approved',order_count=len(orders),food_gross=total('restaurant_gross'),customer_item_value=total('customer_item_value'),markup_total=total('markup_amount'),commission_total=total('commission_amount'),adjustment_total=money(0),payout_total=total('restaurant_payable'),missing_snapshot_count=0,approved_at=datetime.utcnow(),approved_by=_admin_name(),notes='Direct payment: verified selected orders')
                    db.session.add(st); db.session.flush()
                    for l in lines: l.settlement_id=st.id
                    db.session.flush()
                    record_payout(db,RestaurantSettlement,SettlementPayout,st.id,request.form.get('amount'),request.form.get('payment_reference'),date.fromisoformat(request.form.get('paid_on') or today.isoformat()),request.form.get('payment_method') or 'bank_transfer',request.form.get('notes'),_admin_name())
                    flash('Payment recorded.','success')
                else: raise ValueError('Unknown action')
            except Exception as exc:
                db.session.rollback(); app.logger.exception('Restaurant finance action failed'); flash(str(exc),'danger')
            return redirect(url_for('admin_restaurant_finance',restaurant_id=restaurant_id,start=request.args.get('start','2000-01-01'),end=request.args.get('end',today.isoformat())))
        try:
            start=date.fromisoformat(request.args.get('start','2000-01-01')); end=date.fromisoformat(request.args.get('end',today.isoformat()))
            if end<start: raise ValueError()
        except ValueError: start,end=date(2000,1,1),today
        rows=[]
        for o in Order.query.filter_by(restaurant_id=restaurant_id).order_by(Order.id.desc()).all():
            if not is_delivered(o) or (day(o) and not start<=day(o)<=end): continue
            items,lines,issue=inspect(o)
            assigned=any(l.settlement_id is not None for l in lines)
            rows.append(dict(order=o,items=items,lines=lines,issue=issue,assigned=assigned,payable=sum((money(l.restaurant_payable) for l in lines),money(0)),day=day(o)))
        statements=RestaurantSettlement.query.filter_by(restaurant_id=restaurant_id).order_by(RestaurantSettlement.id.desc()).all()
        payments=SettlementPayout.query.join(RestaurantSettlement, SettlementPayout.settlement_id==RestaurantSettlement.id).filter(RestaurantSettlement.restaurant_id==restaurant_id).order_by(SettlementPayout.id.desc()).all()
        paid_by={}
        for p in payments: paid_by[p.settlement_id]=paid_by.get(p.settlement_id,money(0))+money(p.amount)
        return render_template('restaurant_finance.html',restaurant=restaurant,rows=rows,statements=statements,payments=payments,paid_by=paid_by,today=today,start=start,end=end,yesterday=today-timedelta(days=1),rate=get_restaurant_commission_percent(RestaurantSettlementTerms,restaurant_id))

    @app.route("/admin/settlements/<int:settlement_id>", methods=["GET", "POST"])
    def admin_settlement_detail(settlement_id):
        guard = _require_admin()
        if guard:
            return guard

        settlement = RestaurantSettlement.query.get_or_404(settlement_id)

        if request.method == "POST":
            action = request.form.get("action")
            try:
                if action == "approve":
                    approve_settlement(
                        db, RestaurantSettlement, settlement.id, _admin_name()
                    )
                    flash(
                        "Settlement approved. Record the actual bank transfer next.",
                        "success",
                    )
                elif action == "payout":
                    record_payout(
                        db,
                        RestaurantSettlement,
                        SettlementPayout,
                        settlement.id,
                        request.form.get("amount"),
                        request.form.get("payment_reference"),
                        date.fromisoformat(
                            request.form.get("paid_on")
                            or date.today().isoformat()
                        ),
                        request.form.get("payment_method") or "bank_transfer",
                        request.form.get("notes"),
                        _admin_name(),
                    )
                    flash("Payout recorded successfully.", "success")
                else:
                    flash("Unknown action.", "danger")
            except Exception as exc:
                db.session.rollback()
                app.logger.exception("Settlement action failed")
                flash(str(exc), "danger")

            return redirect(
                url_for("admin_settlement_detail", settlement_id=settlement.id)
            )

        lines = SettlementLine.query.filter_by(
            settlement_id=settlement.id
        ).order_by(SettlementLine.order_id.asc()).all()
        payouts = SettlementPayout.query.filter_by(
            settlement_id=settlement.id
        ).all()

        return render_template(
            "settlement_detail.html",
            settlement=settlement,
            lines=lines,
            payouts=payouts, outstanding=money(settlement.payout_total)-sum((money(p.amount) for p in payouts),money(0)),
        )

    @app.route("/admin/settlements/cod/<int:order_id>", methods=["POST"])
    def admin_reconcile_cod(order_id):
        guard = _require_admin()
        if guard:
            return guard

        try:
            reconcile_cod(
                db,
                Order,
                CODCollection,
                order_id,
                collected_amount=request.form.get("collected_amount"),
                expected_amount=request.form.get("expected_amount") or None,
                collected_by=request.form.get("collected_by") or "rider",
                handover_reference=request.form.get("handover_reference"),
                notes=request.form.get("notes"),
                reconciled_by=_admin_name(),
            )
            flash(
                "COD reconciliation saved. Any short/over amount remains flagged for review.",
                "success",
            )
        except Exception as exc:
            db.session.rollback()
            app.logger.exception("COD reconciliation failed")
            flash(str(exc), "danger")

        return redirect(request.referrer or url_for("admin_settlements"))

    @app.route("/admin/settlements/export.csv")
    def admin_settlement_export():
        guard = _require_admin()
        if guard:
            return guard

        try:
            start = date.fromisoformat(request.args.get("start", ""))
            end = date.fromisoformat(request.args.get("end", ""))
            if end < start:
                raise ValueError
        except ValueError:
            return "Invalid or missing start/end date.", 400

        location_filter, locations, _restaurant_ids = _get_location_context(
            request.args.get("location_id", "all")
        )

        rows = _filtered_settlement_query(
            start, end, location_filter
        ).order_by(RestaurantSettlement.restaurant_id.asc()).all()

        stream = io.StringIO()
        writer = csv.writer(stream)
        writer.writerow(
            [
                "Settlement ID",
                "Restaurant",
                "Location",
                "Period Start",
                "Period End",
                "Status",
                "Eligible Orders",
                "Original Food Gross",
                "Customer Item Value",
                "Markup",
                "Commission",
                "Adjustments",
                "Restaurant Payout",
                "Review Required",
            ]
        )

        for s in rows:
            restaurant = s.restaurant
            location_name = (
                restaurant.delivery_location_settings.location
                if restaurant
                and getattr(restaurant, "delivery_location_settings", None)
                else "Unassigned"
            )
            writer.writerow(
                [
                    s.id,
                    restaurant.name if restaurant else s.restaurant_id,
                    location_name,
                    s.period_start,
                    s.period_end,
                    s.status,
                    s.order_count,
                    s.food_gross,
                    s.customer_item_value,
                    s.markup_total,
                    s.commission_total,
                    s.adjustment_total,
                    s.payout_total,
                    s.missing_snapshot_count,
                ]
            )

        return Response(
            stream.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=ruchigo-settlements-{start}-{end}.csv"
                )
            },
        )

    # ================= SETTLEMENT REPORTS =================
    @app.route("/admin/settlement-reports", methods=["GET"])
    def admin_settlement_reports():
        guard = _require_admin()
        if guard:
            return guard

        location_filter, locations, _restaurant_ids = _get_location_context(
            request.args.get("location_id", "all")
        )

        settlements = _filtered_settlement_query(
            location_filter=location_filter
        ).order_by(RestaurantSettlement.created_at.desc()).all()

        return render_template(
            "settlement_reports.html",
            settlements=settlements,
            locations=locations,
            location_filter=location_filter,
        )
