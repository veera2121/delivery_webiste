"""Read-only browser workflow endpoints for the existing RucHiGO partner API.

Register the blueprint once, after the existing restaurant partner API.
No new tables or changes to order status, settlements, or notification workers.
"""
from datetime import datetime, timedelta, timezone
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import case, func
from sqlalchemy.orm import joinedload, selectinload
from models import Order
from restaurant_partner_api import restaurant_partner_required, _order_json
from partner_finance_report import date_range, utc_boundary, iso_utc, decimal, display
from partner_order_reminders import configuration, eligible_since

restaurant_partner_web_bp = Blueprint(
    "restaurant_partner_web", __name__, url_prefix="/api/restaurant-partner/web"
)

ACTIVE = ("New", "Accepted", "Preparing", "Ready", "Handover", "Payment pending")
FINISHED = ("Delivered", "Rejected", "Cancelled", "Customer not available")
FILTERS = set(ACTIVE + FINISHED + ("History", "All", "Other"))


def stage_expression():
    status = func.lower(func.trim(func.coalesce(Order.status, "")))
    pickup = func.lower(func.trim(func.coalesce(Order.pickup_status, "")))
    confirmed = pickup.in_(("qr_verified", "restaurant_confirmed", "picked_up"))
    ready = status.in_(("ready", "assignment pending", "out for delivery"))
    return case(
        (status.in_(("delivered", "completed")), "Delivered"),
        (status.in_(("cancelled", "canceled", "cancelled by customer", "canceled by customer")), "Cancelled"),
        (status.in_(("rejected", "restaurant rejected", "rejected by restaurant", "declined")), "Rejected"),
        (status.in_(("customer not available", "cna")), "Customer not available"),
        (status.in_(("picked up", "started", "picked_up", "in transit")), "Handover"),
        (ready & confirmed, "Handover"),
        (ready, "Ready"),
        (status.in_(("accepted", "confirmed")), "Accepted"),
        (status == "preparing", "Preparing"),
        (status.in_(("pending", "new", "placed")), "New"),
        (status == "pending payment", "Payment pending"),
        else_="Other",
    )


def private_json(payload, status=200):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store"
    return response, status


def owned_query():
    # Never trust a restaurant_id supplied in the browser query string.
    return Order.query.filter(Order.restaurant_id == request.restaurant_partner_restaurant.id)


def web_order(order, stage):
    data = _order_json(order)
    data["web_stage"] = stage
    data["preparation_started_at"] = iso_utc(order.preparation_started_at)
    data["restaurant_accepted_at"] = iso_utc(order.restaurant_accepted_at)
    data["food_ready_at"] = iso_utc(order.food_ready_at)
    data["delivery_started_at"] = iso_utc(order.delivery_started_at)
    data["can_accept"] = stage == "New" and eligible_since(order) is not None
    # Use only the original price saved at order time; no current menu fallback.
    items = {item.id: item for item in order.items if not item.is_removed}
    safe_items = []
    for row in data["items"]:
        item = items.get(row.get("id"))
        if item is None:
            continue
        row["original_unit_price"] = display(decimal(item.original_unit_price))
        row["selling_unit_price"] = display(decimal(item.price))
        safe_items.append(row)
    data["items"] = safe_items
    data["items_count"] = len(safe_items)
    return data


@restaurant_partner_web_bp.get("/live")
@restaurant_partner_required
def live():
    """Small scoped heartbeat: accurate workflow counts and reminder candidates.

    Counts span the restaurant's entire workflow, not the first order page.
    Reminders use precisely the same eligibility and maximum age as the app.
    """
    stage = stage_expression()
    base = owned_query()
    counts = dict(base.with_entities(stage, func.count(Order.id)).group_by(stage).all())
    try:
        seconds, max_age = configuration()
    except (ValueError, TypeError):
        current_app.logger.exception("Invalid partner reminder configuration")
        seconds, max_age = 30, 60
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Recent creation OR recent payment (a previously unpaid order can become
    # eligible later). The worker's eligibility rule remains authoritative.
    cutoff = now - timedelta(minutes=max_age)
    pending = base.filter(
        stage == "New",
        (Order.created_at >= cutoff) | (Order.payment_time >= cutoff)
    ).all()
    alerts = []
    for order in pending:
        since = eligible_since(order)
        if since is not None and cutoff <= since <= now:
            alerts.append({"id": order.id, "order_id": order.order_id or str(order.id),
                           "eligible_at": iso_utc(since)})
    return private_json({"success": True, "counts": counts,
                         "reminder_seconds": seconds,
                         "reminder_max_age_minutes": max_age,
                         "alerts": alerts, "server_time": iso_utc(now)})


@restaurant_partner_web_bp.get("/orders")
@restaurant_partner_required
def orders():
    group = request.args.get("group", "New")
    page = request.args.get("page", 1, type=int)
    if group not in FILTERS or not 1 <= page <= 10000:
        return private_json({"success": False, "message": "Invalid order filter or page."}, 400)
    stage = stage_expression()
    query = owned_query()
    if group == "History":
        query = query.filter(stage.in_(FINISHED))
    elif group != "All":
        query = query.filter(stage == group)
    sort_time = Order.created_at
    if group == "Delivered":
        # Match the native settlement date basis: delivered time in IST,
        # creation timestamp only for historical missing delivery dates.
        try:
            start, end = date_range(request.args, default_days=30)
            lower, upper = utc_boundary(start), utc_boundary(end + timedelta(days=1))
        except (ValueError, OverflowError, TypeError) as exc:
            return private_json({"success": False, "message": str(exc)}, 400)
        sort_time = func.coalesce(Order.delivered_time, Order.created_at)
        query = query.filter(sort_time >= lower, sort_time < upper)
    pagination = query.options(joinedload(Order.delivery_person), selectinload(Order.items)).order_by(
        sort_time.desc(), Order.id.desc()
    ).paginate(page=page, per_page=20, error_out=False)
    # The expression, rather than a stale client-side status list, determines
    # each row's grouping. Reuse the native API's persisted handover fields.
    ids = [order.id for order in pagination.items]
    stages = dict(owned_query().with_entities(Order.id, stage).filter(Order.id.in_(ids)).all()) if ids else {}
    return private_json({"success": True,
        "orders": [web_order(order, stages[order.id]) for order in pagination.items if order.id in stages],
        "pagination": {"page": pagination.page, "pages": pagination.pages,
                       "total": pagination.total, "has_next": pagination.has_next,
                       "has_prev": pagination.has_prev}})
