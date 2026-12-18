"""Read-only admin delivery earnings report. Uses saved V6 earning snapshots.
No settlement creation, payment changes or calls to live earning calculators.
"""
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from itertools import groupby
from math import ceil

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
DELIVERED = {"delivered", "completed"}
CLOSED = {"cancelled", "canceled", "rejected", "refunded", "cna", "customer not available", "not delivered", "failed"}
MONEY_KEYS = ("fee", "original_fee", "earning", "comparable_fee", "comparable_earning", "difference",
              "bill", "cod_bill", "online_bill")
COUNT_KEYS = ("orders", "delivered", "active", "closed", "unassigned", "missing_earning", "conflict",
              "pending_snapshot", "missing_fee", "missing_original_fee", "missing_bill", "held", "comparable",
              "cod", "online", "other_payment", "fallback_date", "unknown_date", "non_delivered_finalized")


def norm(value):
    return str(value or "").strip().lower()


def money(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0:
            return number.quantize(CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        pass
    return None


def paise(value):
    # The saved database unit is paise, not rupees.
    if value is None:
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0 and number == number.to_integral_value():
            return money(number / 100)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        pass
    return None


def totals():
    return {**{k: ZERO for k in MONEY_KEYS}, **{k: 0 for k in COUNT_KEYS}}


def add(target, report):
    for key in MONEY_KEYS + COUNT_KEYS:
        target[key] += report["totals"][key]


def payment_kind(row):
    modes = {norm(row.payment_type), norm(row.payment_source), norm(row.payment_method_used)}
    # Real online payment indicators beat the original COD checkout selection.
    if modes & {"online", "upi", "card", "netbanking", "net banking", "wallet", "deliveryqr", "checkout"}:
        return "online"
    if modes & {"cod", "cash", "cash on delivery", "cash_on_delivery"}:
        return "cod"
    return "other"


def describe(row, attempts, *, bill, held, day):
    """One row per ORDER regardless of number of assignment attempts.

    Only an unambiguous Finalized record for the assigned rider is recognized
    as completed-delivery earnings. Other attempts remain visible for audit.
    """
    result = totals()
    result["orders"] = 1
    delivered = norm(row.status) in DELIVERED
    result["delivered" if delivered else "closed" if norm(row.status) in CLOSED else "active"] = 1
    result["unassigned"] = int(row.rider_id is None)
    result["fallback_date"] = int(delivered and row.delivered_time is None and row.created_at is not None)
    result["unknown_date"] = int(day is None)

    finalized = [a for a in attempts if norm(a["status"]) == "finalized"]
    matching = [a for a in finalized if a["rider_id"] == row.rider_id and row.rider_id is not None]
    accepted = [a for a in attempts if a["rider_id"] == row.rider_id and norm(a["status"]) == "accepted"]
    fee, original_fee = money(row.delivery_charge), money(row.original_delivery_charge)
    earned, quote, chosen = None, None, None
    if len(accepted) == 1:
        quote = accepted[0]["amount"]
    if delivered:
        if len(finalized) == 1 and len(matching) == 1 and matching[0]["amount"] is not None:
            chosen = matching[0]
            earned = chosen["amount"]
            state = "Finalized"
        elif finalized:
            state = "Review earning records"
            result["conflict"] = 1
        else:
            state = "Not finalized" if accepted else "Not recorded"
            result["pending_snapshot"] = int(bool(accepted))
        result["missing_earning"] = int(earned is None)
        result["held"] = int(bool(held))
        for key, value in (("fee", fee), ("original_fee", original_fee), ("earning", earned), ("bill", bill)):
            if value is not None:
                result[key] = value
        for key, value in (("missing_fee", fee), ("missing_original_fee", original_fee), ("missing_bill", bill)):
            result[key] = int(value is None)
        kind = payment_kind(row)
        result[kind if kind in {"cod", "online"} else "other_payment"] = 1
        if kind in {"cod", "online"} and bill is not None:
            result[kind + "_bill"] = bill
        if earned is not None and fee is not None and not held:
            result["comparable"] = 1
            result["comparable_fee"] = fee
            result["comparable_earning"] = earned
            result["difference"] = fee - earned
    else:
        state = "Accepted estimate" if quote is not None else "Not delivered"
        if finalized:
            result["non_delivered_finalized"] = 1
            state = "Review: finalized on non-delivered order"
    return {
        "id": row.order_pk, "order_id": row.order_id, "rider_id": row.rider_id,
        "restaurant_id": row.restaurant_id, "location_id": row.location_id,
        "status": row.status, "customer_name": row.customer_name, "created_at": row.created_at,
        "delivered_time": row.delivered_time, "day": day, "payment_type": row.payment_type,
        "payment_status": row.payment_status, "payment_kind": payment_kind(row),
        "pickup_status": row.pickup_status, "rider_response": row.rider_response,
        "distance_km": row.distance_km, "fee": fee, "original_fee": original_fee,
        "bill": bill, "earning": earned, "quote": quote, "state": state,
        "chosen": chosen, "attempts": attempts, "totals": result,
        "difference": result["difference"] if result["comparable"] else None,
        "date_fallback": bool(result["fallback_date"]),
        "held": bool(held), "delivered": delivered,
    }


def render_rider_report():
    from flask import abort, render_template, request, url_for
    from sqlalchemy import case, func, or_
    from models import Order, Restaurant, DeliveryPerson, DeliveryLocationSettings, OrderRiderEarning, RiderSettlement
    from admin_restaurant_orders import IST, DAY, utc_midnight, india_time, _customer_bill, _report_payment_hold, _BILL_FIELDS

    stores = Restaurant.query.with_entities(Restaurant.id, Restaurant.name).order_by(Restaurant.name, Restaurant.id).all()
    rider_options = DeliveryPerson.query.with_entities(DeliveryPerson.id, DeliveryPerson.name, DeliveryPerson.phone,
                                                         DeliveryPerson.is_active, DeliveryPerson.is_online).order_by(
        DeliveryPerson.name, DeliveryPerson.id).all()
    locations = DeliveryLocationSettings.query.with_entities(DeliveryLocationSettings.id, DeliveryLocationSettings.location).order_by(
        DeliveryLocationSettings.location).all()
    names = {r.id: r.name for r in stores}
    riders = {r.id: r for r in rider_options}
    location_names = {r.id: r.location for r in locations}

    def selected_id(key, options):
        raw = request.args.get(key, "").strip()
        value = request.args.get(key, type=int)
        if raw and value not in options:
            abort(404, "Unknown filter.")
        return value

    selected = selected_id("restaurant_id", names)
    rider_id = selected_id("rider_id", riders)
    location_id = selected_id("location_id", location_names)
    filters = {k: request.args.get(k, "").strip() for k in ("q", "status", "from_date", "to_date")}
    try:
        start = date.fromisoformat(filters["from_date"]) if filters["from_date"] else None
        end = date.fromisoformat(filters["to_date"]) if filters["to_date"] else None
        if start and end and start > end:
            abort(400, "From date must be on or before To date.")
        lower = utc_midnight(start) if start else None
        upper = utc_midnight(end + DAY) if end else None
    except (ValueError, OverflowError):
        abort(400, "Enter a valid date range.")

    delivered = func.lower(func.trim(Order.status)).in_(sorted(DELIVERED))
    timestamp = case((delivered, func.coalesce(Order.delivered_time, Order.created_at)), else_=Order.created_at)
    loc = func.coalesce(Order.delivery_location_id, Restaurant.delivery_location_id)
    query = Order.query.outerjoin(Restaurant, Order.restaurant_id == Restaurant.id).filter(
        or_(Order.delivery_person_id.isnot(None), delivered))
    if selected is not None:
        query = query.filter(Order.restaurant_id == selected)
    if rider_id is not None:
        query = query.filter(Order.delivery_person_id == rider_id)
    if location_id is not None:
        query = query.filter(loc == location_id)
    if lower is not None:
        query = query.filter(timestamp >= lower)
    if upper is not None:
        query = query.filter(timestamp < upper)
    if filters["q"]:
        term = filters["q"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(or_(*(c.ilike("%" + term + "%", escape="\\") for c in
                                   (Order.order_id, Order.customer_name, Order.phone))))
    statuses = [r[0] for r in query.with_entities(Order.status).distinct().order_by(Order.status).all() if r[0]]
    if filters["status"]:
        query = query.filter(Order.status == filters["status"])

    args = {"restaurant_id": selected, "rider_id": rider_id, "location_id": location_id, **filters}
    def link(**changes):
        current = {**args, **changes}
        return url_for(".rider_earnings", **{k: v for k, v in current.items() if v is not None and v != ""})

    page = max(1, min(1000000, request.args.get("page", 1, type=int)))
    per_page = 25
    matching_count = query.count()
    page_count = max(1, ceil(matching_count / per_page))
    page = min(page, page_count)
    visible_ids = [r[0] for r in query.with_entities(Order.id).order_by(timestamp.desc().nullslast(), Order.id.desc())
                   .offset((page - 1) * per_page).limit(per_page).all()]
    visible = set(visible_ids)
    details = {}

    columns = [Order.id.label("order_pk"), Order.order_id, Order.restaurant_id,
               Order.delivery_person_id.label("rider_id"), loc.label("location_id"),
               Order.customer_name, Order.status, Order.created_at, Order.delivered_time,
               timestamp.label("report_time"), Order.original_delivery_charge, Order.payment_type,
               Order.payment_source, Order.payment_method_used, Order.payment_status,
               Order.payment_review_required, Order.refund_status, Order.refund_amount,
               Order.rider_response, Order.pickup_status, Order.distance_km]
    columns.extend(getattr(Order, key) for key in _BILL_FIELDS)
    e = OrderRiderEarning
    rows = query.outerjoin(e, e.order_id == Order.id).with_entities(
        *columns, e.attempt_id, e.rider_id.label("earning_rider_id"), e.status.label("earning_status"),
        e.amount_paise, e.pickup_km, e.delivery_km, e.finalized_at, e.breakdown
    ).order_by(Order.id, e.attempt_id).yield_per(500)

    summary = totals()
    daily = defaultdict(totals)
    by_rider = defaultdict(totals)
    for oid, group in groupby(rows, key=lambda row: row.order_pk):
        row = None
        attempts = []
        for record in group:
            row = record
            if record.attempt_id is not None:
                attempts.append({"id": record.attempt_id, "rider_id": record.earning_rider_id,
                                 "status": record.earning_status, "amount": paise(record.amount_paise),
                                 "pickup_km": record.pickup_km, "delivery_km": record.delivery_km,
                                 "finalized_at": record.finalized_at,
                                 "breakdown": record.breakdown if oid in visible else None})
        if row.report_time is not None:
            from datetime import timezone
            dt = row.report_time if row.report_time.tzinfo else row.report_time.replace(tzinfo=timezone.utc)
            day = dt.astimezone(IST).date()
        else:
            day = None
        report = describe(row, attempts, bill=_customer_bill(row), held=_report_payment_hold(row), day=day)
        add(summary, report)
        add(daily[day], report)
        add(by_rider[row.rider_id], report)
        if oid in visible:
            details[oid] = report

    today = datetime.now(IST).date()
    shortcuts = []
    for label, first, last in (("Today", today, today), ("Yesterday", today-DAY, today-DAY),
                               ("Last 7 days", today-6*DAY, today), ("Last 30 days", today-29*DAY, today),
                               ("All dates", None, None)):
        first, last = first.isoformat() if first else "", last.isoformat() if last else ""
        shortcuts.append((label, link(from_date=first, to_date=last),
                          first == filters["from_date"] and last == filters["to_date"]))

    # Native settlements are rider/day BATCH records, not linked to individual orders.
    # Do not allocate or double count batch earnings on restaurant-filtered views.
    show_batches = selected is None and location_id is None and not filters["q"] and not filters["status"]
    batches = []
    batch_counts = Counter()
    if show_batches:
        batch_query = RiderSettlement.query
        if rider_id is not None:
            batch_query = batch_query.filter(RiderSettlement.rider_id == rider_id)
        if start:
            batch_query = batch_query.filter(RiderSettlement.settlement_date >= start)
        if end:
            batch_query = batch_query.filter(RiderSettlement.settlement_date <= end)
        for status, count in batch_query.with_entities(RiderSettlement.status, func.count(RiderSettlement.id)).group_by(
                RiderSettlement.status).all():
            batch_counts[norm(status)] += count
        batches = batch_query.order_by(RiderSettlement.settlement_date.desc(), RiderSettlement.batch_no.desc(),
                                       RiderSettlement.id.desc()).limit(50).all()

    response = render_template(
        "admin_restaurant_rider_earnings.html", stores=stores, names=names, rider_options=rider_options, riders=riders,
        locations=locations, location_names=location_names, selected=selected, rider_id=rider_id, location_id=location_id,
        statuses=statuses, filters=filters, shortcuts=shortcuts, link=link, summary=summary,
        daily=[(d, daily[d]) for d in sorted(daily, key=lambda d: d or date.min, reverse=True)],
        by_rider=sorted(by_rider.items(), key=lambda p: (-p[1]["delivered"], -p[1]["orders"], p[0] or 0)),
        orders=[details[oid] for oid in visible_ids if oid in details], page=page, page_count=page_count,
        matching_count=matching_count, per_page=per_page, india_time=india_time,
        show_batches=show_batches, batches=batches, batch_counts=batch_counts,
    )
    return response, 200, {"Cache-Control": "private, no-store"}
