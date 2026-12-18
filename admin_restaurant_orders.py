"""Copy these imports/helpers and replace index() in admin_restaurant_orders.py.

Keep your existing admin_orders_bp, IST, DAY, utc_midnight and india_time.
This code is a read-only report; it does not change orders or settlements.
"""
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from flask import Blueprint
from datetime import datetime, timedelta, timezone

admin_orders_bp = Blueprint("admin_orders", __name__)

IST = timezone(timedelta(hours=5, minutes=30))
DAY = timedelta(days=1)


def utc_midnight(day):
    return (
        datetime.combine(day, datetime.min.time(), tzinfo=IST)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def india_time(value):
    if value is None:
        return "—"

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    return value.astimezone(IST).strftime("%d %b %Y, %I:%M %p")
from flask import abort, redirect, render_template, request, session, url_for
from sqlalchemy import and_, or_
from sqlalchemy.orm import selectinload

from models import (
    Category, DeliveryPerson, MenuItem, Order, OrderItem, Restaurant,
    RestaurantSettlementTerms, SettlementLine,
)

_REPORT_ZERO = Decimal("0.00")
_REPORT_CENT = Decimal("0.01")
_REPORT_DEFAULT_RATE = Decimal("10")
_REPORT_BEVERAGE_CATEGORIES = {
    "beverage", "beverages", "drink", "drinks", "cold drink", "cold drinks",
    "cool drink", "cool drinks", "soft drink", "soft drinks", "juice",
    "juices", "fruit juice", "fruit juices", "fresh juice", "fresh juices",
    "milkshake", "milkshakes", "milk shake", "milk shakes", "shake", "shakes",
    "water", "mineral water", "packaged drinking water", "tea", "coffee",
    "tea and coffee", "tea coffee", "soda", "sodas", "lassi", "buttermilk",
    "mocktail", "mocktails", "smoothie", "smoothies",
}
_REPORT_GENERIC_CATEGORIES = {"", "other", "others", "uncategorized", "uncategorised", "unknown", "general"}
_REPORT_AMOUNT_KEYS = (
    "original", "selling", "delivery", "selling_with_delivery",
    "commission", "after_commission", "beverage_selling",
)
_REPORT_COUNT_KEYS = (
    "orders", "food_orders", "beverage_lines", "beverage_qty", "unknown_categories",
    "missing_original", "missing_selling", "missing_qty", "estimated_rate_lines",
    "missing_delivery", "missing_beverage_selling",
)


def _report_normalize(value):
    return re.sub(r"[^\w]+", " ", str(value or "").casefold()).strip()


def _report_decimal(value):
    if value is None:
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            return None
        return number
    except (InvalidOperation, TypeError, ValueError):
        return None


def _report_money(value):
    return value.quantize(_REPORT_CENT, rounding=ROUND_HALF_UP)


def _report_totals():
    return {**{key: _REPORT_ZERO for key in _REPORT_AMOUNT_KEYS},
            **{key: 0 for key in _REPORT_COUNT_KEYS}}


def _report_add(target, source):
    for key in (*_REPORT_AMOUNT_KEYS, *_REPORT_COUNT_KEYS):
        target[key] += source[key]


def _report_category_map():
    # Category.section is stored as "beverage" in admin, but allow the older
    # plural spelling too. Child categories inherit their beverage section.
    categories = Category.query.with_entities(
        Category.id, Category.name, Category.section, Category.parent_id
    ).all()
    by_id = {row.id: row for row in categories}
    mapped = defaultdict(set)
    for row in categories:
        current, seen, beverage = row, set(), False
        while current is not None and current.id not in seen:
            seen.add(current.id)
            if _report_normalize(current.section) in {"beverage", "beverages"}:
                beverage = True
                break
            current = by_id.get(current.parent_id)
        mapped[_report_normalize(row.name)].add(beverage)
    return mapped


def _report_beverage(saved_category, menu_category, category_map):
    # Prefer the order's historical category over today's menu category.
    # Do not use fuzzy item-name matching (it can misclassify meals/combos).
    for source in (saved_category, menu_category):
        key = _report_normalize(source)
        if key in _REPORT_GENERIC_CATEGORIES:
            continue
        if key in _REPORT_BEVERAGE_CATEGORIES:
            return True, True
        flags = category_map.get(key, set())
        if len(flags) == 1:
            return next(iter(flags)), True
    # Unclassified lines remain included and visibly flagged for review.
    return False, False


def _report_in_delivered_scope(row):
    return (
        _report_normalize(row.status) in {"delivered", "completed"}
        and _report_normalize(row.payment_status) != "refunded"
        and _report_normalize(row.refund_status) != "refunded"
    )


def _report_day(created_at):
    if created_at is None:
        return None
    aware = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    return aware.astimezone(IST).date()


def _report_order(row):
    return {
        **_report_totals(),
        "orders": 1,
        "id": row.order_pk,
        "day": _report_day(row.created_at),
        "in_delivered_scope": _report_in_delivered_scope(row),
        "recorded_delivery": _report_decimal(row.delivery_charge),
        "items": [],
        "rates": set(),
    }


def _report_item(report, row, category_map):
    if row.item_pk is None:
        return
    beverage, classified = _report_beverage(row.saved_category, row.menu_category, category_map)
    qty = row.quantity if isinstance(row.quantity, int) and row.quantity > 0 else None
    original = _report_decimal(row.original_unit_price)
    if original is None:
        original = _report_decimal(row.snapshot_original)
    selling = _report_decimal(row.selling_price)
    rate = _report_decimal(row.snapshot_rate)
    estimated_rate = rate is None or rate > 100
    if estimated_rate:
        rate = _report_decimal(row.current_rate)
    if rate is None or rate > 100:
        rate = _REPORT_DEFAULT_RATE
    original_line = _report_money(original * qty) if original is not None and qty is not None else None
    selling_line = _report_money(selling * qty) if selling is not None and qty is not None else None
    commission = None
    net = None
    if beverage:
        report["beverage_lines"] += 1
        report["beverage_qty"] += qty or 0
        if selling_line is None:
            report["missing_beverage_selling"] += 1
        else:
            report["beverage_selling"] += selling_line
    else:
        report["food_orders"] = 1
        report["unknown_categories"] += int(not classified)
        report["missing_qty"] += int(qty is None)
        report["missing_original"] += int(original_line is None)
        report["missing_selling"] += int(selling_line is None)
        report["estimated_rate_lines"] += int(estimated_rate)
        report["rates"].add(rate)
        if original_line is not None:
            # Requested report commission = original price × qty × rate.
            # It is deliberately not the existing ledger's commission amount.
            commission = _report_money(original_line * rate / Decimal("100"))
            net = original_line - commission
            report["original"] += original_line
            report["commission"] += commission
            report["after_commission"] += net
        if selling_line is not None:
            report["selling"] += selling_line
    report["items"].append({
        "id": row.item_pk,
        "name": row.item_name or "Unnamed item",
        "weight": row.weight,
        "qty": qty,
        "category": row.saved_category or row.menu_category or "",
        "beverage": beverage,
        "classified": classified,
        "original_unit": original,
        "selling_unit": selling,
        "original_line": original_line,
        "selling_line": selling_line,
        "rate": rate if not beverage else None,
        "estimated_rate": estimated_rate and not beverage,
        "commission": commission,
        "after_commission": net,
    })


def _report_finish(report):
    # Count the recorded delivery fee once per order containing non-beverage
    # items. Beverage-only orders contribute zero to the food report.
    if report["food_orders"]:
        if report["recorded_delivery"] is None:
            report["missing_delivery"] = 1
        else:
            report["delivery"] = _report_money(report["recorded_delivery"])
    report["selling_with_delivery"] = report["selling"] + report["delivery"]
    report["rates"] = sorted(report["rates"])
    return report


def _report_rows(query, category_map):
    # One streamed projection, no per-item ORM lookups or page-limit bias.
    rows = (
        query.order_by(None)
        .outerjoin(OrderItem, and_(OrderItem.order_id == Order.id, OrderItem.is_removed.is_(False)))
        .outerjoin(SettlementLine, and_(
            SettlementLine.order_item_id == OrderItem.id,
            SettlementLine.order_id == Order.id,
            SettlementLine.restaurant_id == Order.restaurant_id,
        ))
        .outerjoin(RestaurantSettlementTerms, RestaurantSettlementTerms.restaurant_id == Order.restaurant_id)
        .outerjoin(MenuItem, and_(MenuItem.id == OrderItem.food_item_id,
                                  MenuItem.restaurant_id == Order.restaurant_id))
        .with_entities(
            Order.id.label("order_pk"), Order.created_at, Order.status,
            Order.payment_status, Order.refund_status, Order.delivery_charge,
            OrderItem.id.label("item_pk"), OrderItem.item_name, OrderItem.weight,
            OrderItem.quantity, OrderItem.category.label("saved_category"),
            OrderItem.original_unit_price, OrderItem.price.label("selling_price"),
            SettlementLine.restaurant_unit_price.label("snapshot_original"),
            SettlementLine.commission_percent.label("snapshot_rate"),
            RestaurantSettlementTerms.commission_percent.label("current_rate"),
            MenuItem.category.label("menu_category"),
        )
        .order_by(Order.id, OrderItem.id)
        .yield_per(500)
    )
    current = None
    for row in rows:
        if current is None or current["id"] != row.order_pk:
            if current is not None:
                yield _report_finish(current)
            current = _report_order(row)
        _report_item(current, row, category_map)
    if current is not None:
        yield _report_finish(current)


@admin_orders_bp.get("/admin/restaurant-orders")
def index():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))

    stores = Restaurant.query.with_entities(Restaurant.id, Restaurant.name).order_by(
        Restaurant.name, Restaurant.id
    ).all()
    names = {row.id: row.name for row in stores}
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
    scope = request.args.get("summary_scope", "delivered")
    filters["summary_scope"] = scope if scope in {"delivered", "all"} else "delivered"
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

    # Same query/filters as the order list, but BEFORE pagination.
    # Retain only the visible per-order details plus compact summary/daily totals.
    visible_ids = {order.id for _, _, page in groups for order in page.items}
    order_financials = {}
    summary = _report_totals()
    daily = defaultdict(_report_totals)
    category_map = _report_category_map()
    # Match the list's date buckets; unknown and future-dated orders are omitted.
    report_query = query.filter(Order.created_at < midnight + DAY)
    for report in _report_rows(report_query, category_map):
        if report["id"] in visible_ids:
            order_financials[report["id"]] = report
        if filters["summary_scope"] == "all" or report["in_delivered_scope"]:
            _report_add(summary, report)
            _report_add(daily[report["day"]], report)
    daily_totals = [(day, daily[day]) for day in sorted(daily, reverse=True)]

    def page_link(key, number):
        args = {k: v for k, v in filters.items() if v}
        args.update({k + "_page": v for k, v in pages.items() if v > 1})
        args[key + "_page"] = number
        return url_for(".index", restaurant_id=selected, _anchor=key, **args)

    response = render_template(
        "admin_restaurant_orders.html", groups=groups, stores=stores,
        selected=selected, names=names, riders=riders, statuses=statuses,
        filters=filters, page_link=page_link, india_time=india_time,
        order_financials=order_financials, financial_summary=summary,
        daily_totals=daily_totals,
    )
    return response, 200, {"Cache-Control": "private, no-store"}
