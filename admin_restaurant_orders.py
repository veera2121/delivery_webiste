from datetime import date, datetime, time, timedelta, timezone

from flask import Blueprint, abort, redirect, render_template, request, session, url_for
from sqlalchemy import or_
from sqlalchemy.orm import selectinload

from models import DeliveryPerson, Order, Restaurant

admin_orders_bp = Blueprint("admin_orders", __name__)
IST = timezone(timedelta(hours=5, minutes=30))
DAY = timedelta(days=1)


def utc_midnight(day):
    """Convert a restaurant business day's midnight to the database's naive UTC."""
    return datetime.combine(day, time.min, IST).astimezone(timezone.utc).replace(tzinfo=None)


def india_time(value):
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


@admin_orders_bp.get("/admin/restaurant-orders")
def index():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))

    stores = Restaurant.query.with_entities(Restaurant.id, Restaurant.name).order_by(
        Restaurant.name, Restaurant.id
    ).all()
    names = dict((row.id, row.name) for row in stores)
    raw_id = request.args.get("restaurant_id", "").strip()
    selected = request.args.get("restaurant_id", type=int)
    if raw_id and selected not in names:
        abort(404)

    query = Order.query
    if selected is not None:
        query = query.filter(Order.restaurant_id == selected)
    statuses = [row[0] for row in query.with_entities(Order.status).distinct()
                .filter(Order.status.isnot(None)).order_by(Order.status).all() if row[0]]
    filters = {k: request.args.get(k, "").strip()
               for k in ("q", "status", "from_date", "to_date")}
    if filters["q"]:
        term = filters["q"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(or_(*(col.ilike(f"%{term}%", escape="\\")
                                  for col in (Order.order_id, Order.customer_name, Order.phone))))
    if filters["status"]:
        query = query.filter(Order.status == filters["status"])

    try:
        start = date.fromisoformat(filters["from_date"]) if filters["from_date"] else None
        end = date.fromisoformat(filters["to_date"]) if filters["to_date"] else None
        if start and end and start > end:
            abort(400, "From date must be on or before To date.")
        if start:
            query = query.filter(Order.created_at >= utc_midnight(start))
        if end:
            query = query.filter(Order.created_at < utc_midnight(end + DAY))
    except (ValueError, OverflowError):
        abort(400, "Enter a valid date range.")

    today = datetime.now(IST).date()
    midnight = utc_midnight(today)
    yesterday = midnight - DAY
    buckets = [
        ("today", "Today", query.filter(Order.created_at >= midnight, Order.created_at < midnight + DAY)),
        ("yesterday", "Yesterday", query.filter(Order.created_at >= yesterday, Order.created_at < midnight)),
        ("older", "Older", query.filter(Order.created_at < yesterday)),
    ]
    pages = {key: max(1, request.args.get(key + "_page", 1, type=int))
             for key, _, _ in buckets}
    groups = []
    for key, title, subset in buckets:
        result = subset.options(selectinload(Order.items)).order_by(
            Order.created_at.desc(), Order.id.desc()
        ).paginate(page=pages[key], per_page=10, error_out=False)
        groups.append((key, title, result))

    rider_ids = {
        order.delivery_person_id
        for _, _, page in groups
        for order in page.items
        if order.delivery_person_id is not None
    }
    riders = {
        rider.id: rider
        for rider in DeliveryPerson.query.filter(DeliveryPerson.id.in_(rider_ids)).all()
    } if rider_ids else {}

    def page_link(key, number):
        args = {k: v for k, v in filters.items() if v}
        args.update({k + "_page": v for k, v in pages.items() if v > 1})
        args[key + "_page"] = number
        return url_for(".index", restaurant_id=selected, _anchor=key, **args)

    response = render_template("admin_restaurant_orders.html", groups=groups, stores=stores,
                               selected=selected, names=names, riders=riders, statuses=statuses, filters=filters,
                               page_link=page_link, india_time=india_time)
    return response, 200, {"Cache-Control": "private, no-store"}
