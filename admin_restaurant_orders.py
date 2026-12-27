"""Admin-only restaurant orders and daily performance report.
Standalone replacement for admin_restaurant_orders.py.
Keeps the existing admin_orders.index endpoint and registered blueprint.
Read-only: never changes orders, price snapshots, commissions or payouts.
"""
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from types import MethodType, SimpleNamespace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from flask import Blueprint, abort, redirect, render_template, request, session, url_for
from sqlalchemy import and_, or_
from sqlalchemy.orm import selectinload

from models import (
    Category, DeliveryPerson, MenuItem, Order, OrderItem, Restaurant,
    RestaurantSettlementTerms, SettlementLine,
)

admin_orders_bp = Blueprint("admin_orders", __name__)
IST = timezone(timedelta(hours=5, minutes=30))
DAY = timedelta(days=1)


def utc_midnight(day):
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def india_time(created_at):
    if created_at is None:
        return "Time unavailable"
    value = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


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
    "commission", "after_commission", "beverage_selling", "customer_bill",
    "cod_bill", "online_bill", "other_bill", "food_markup", "food_gross",
    "saved_settlement_commission", "saved_settlement_payable", "saved_item_margin",
)
_REPORT_COUNT_KEYS = (
    "orders", "food_orders", "beverage_lines", "beverage_qty", "unknown_categories",
    "missing_original", "missing_selling", "missing_qty", "estimated_rate_lines",
    "missing_delivery", "missing_beverage_selling", "missing_bill", "food_qty",
    "rate_mismatch_lines", "default_rate_lines",
    "missing_settlement_lines", "settlement_conflict_lines", "matched_settlement_lines",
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


def _report_payment_hold(row):
    payment = _report_normalize(row.payment_status)
    refund = _report_normalize(row.refund_status)
    method = _report_normalize(row.payment_type)
    return (
        bool(row.payment_review_required)
        or payment == "refunded"
        or refund in {"refunded", "processing", "pending"}
        or (_report_decimal(row.refund_amount) or _REPORT_ZERO) > 0
        or (method in {"online", "upi", "card"} and payment not in {"paid", "captured", "success"})
    )


def _report_in_delivered_scope(row):
    return _report_normalize(row.status) in {"delivered", "completed"} and not _report_payment_hold(row)


def _customer_key(phone, customer_id):
    # Deduplicate common Indian number formats; never guess identities from names.
    digits = re.sub(r"[^0-9]", "", str(phone or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10 and digits[0] in "6789":
        return ("phone", digits)
    if customer_id is not None:
        return ("customer", str(customer_id))
    if 7 <= len(digits) <= 15 and len(set(digits)) > 1:
        return ("phone", digits)
    return None


_BILL_FIELDS = (
    "items_total", "delivery_charge", "extra_charge", "discount",
    "restaurant_offer_discount", "coins_discount_amount", "manual_discount",
    "wallet_discount_paise",
)


def _customer_bill(row):
    # The source model's get_final_total() handles all bill adjustments.
    # Reuse that method against this streamed projection (not a live ORM row).
    # If a later model needs extra fields, fail visibly rather than inventing 0.
    try:
        order = SimpleNamespace(**{name: getattr(row, name) for name in _BILL_FIELDS})
        order.get_pre_wallet_total = MethodType(Order.get_pre_wallet_total, order)
        bill = _report_decimal(Order.get_final_total(order))
        return _report_money(bill) if bill is not None else None
    except (AttributeError, TypeError, ValueError, InvalidOperation, OverflowError):
        return None


def _activity_totals():
    return {
        "orders": 0, "delivered": 0, "closed": 0, "active": 0, "pending_payment": 0,
        "other": 0, "held_delivered": 0, "customer_keys": Counter(),
        "unknown_customer_orders": 0, "bill": _REPORT_ZERO, "missing_bill": 0,
        "restaurants": set(),
    }


def _activity_add(target, report):
    target["orders"] += 1
    status = report["status"]
    if status in {"delivered", "completed"}:
        target["delivered"] += 1
        target["held_delivered"] += int(not report["in_delivered_scope"])
    elif status in {"cancelled", "canceled", "rejected", "restaurant rejected",
                    "declined", "customer not available", "cna", "refunded",
                    "cancelled by customer", "canceled by customer", "rejected by restaurant"}:
        target["closed"] += 1
    elif status == "pending payment":
        target["pending_payment"] += 1
    elif status in {"pending", "placed", "new", "accepted", "confirmed", "preparing",
                    "ready", "assignment pending", "assigned", "out for delivery",
                    "picked up", "started", "in transit"}:
        target["active"] += 1
    else:
        target["other"] += 1
    if report["customer_key"] is None:
        target["unknown_customer_orders"] += 1
    else:
        target["customer_keys"][report["customer_key"]] += 1
    if report["restaurant_id"] is not None:
        target["restaurants"].add(report["restaurant_id"])
    target["bill"] += report["customer_bill"]
    target["missing_bill"] += report["missing_bill"]


def _activity_finish(target):
    # Never send the identifiers themselves to the template.
    return {**{k: v for k, v in target.items() if k not in {"customer_keys", "restaurants"}},
            "customers": len(target["customer_keys"]),
            "repeat_customers": sum(n > 1 for n in target["customer_keys"].values()),
            "restaurant_count": len(target["restaurants"])}


def _summary_add(target, report):
    _report_add(target, report)


def _report_day(created_at):
    if created_at is None:
        return None
    aware = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=timezone.utc)
    return aware.astimezone(IST).date()


def _report_order(row):
    bill = _customer_bill(row)
    method = _report_normalize(row.payment_type)
    return {
        **_report_totals(),
        "orders": 1,
        "id": row.order_pk,
        "restaurant_id": row.restaurant_id,
        "status": _report_normalize(row.status),
        "customer_key": _customer_key(row.phone, row.customer_id),
        "customer_bill": bill if bill is not None else _REPORT_ZERO,
        "missing_bill": int(bill is None),
        "cod_bill": bill if bill is not None and method in {"cod", "cash", "cash on delivery"} else _REPORT_ZERO,
        "online_bill": bill if bill is not None and method in {"online", "upi", "card"} else _REPORT_ZERO,
        "other_bill": bill if bill is not None and method not in {"online", "upi", "card", "cod", "cash", "cash on delivery"} else _REPORT_ZERO,
        "day": _report_day(row.created_at),
        "in_delivered_scope": _report_in_delivered_scope(row),
        "recorded_delivery": _report_decimal(row.delivery_charge),
        "items": [],
        "rates": set(),
        "configured_rates": set(),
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
    # Zero is a valid explicit rate, whether saved or currently configured.
    # Never replace a valid historical settlement rate with today's rate.
    saved_rate = _report_decimal(row.snapshot_rate)
    if saved_rate is not None and saved_rate > 100:
        saved_rate = None
    current_rate = _report_decimal(row.current_rate)
    if current_rate is not None and current_rate > 100:
        current_rate = None

    if saved_rate is not None:
        rate, rate_source = saved_rate, "saved"
    elif current_rate is not None:
        rate, rate_source = current_rate, "current"
    else:
        rate, rate_source = _REPORT_DEFAULT_RATE, "default"
    estimated_rate = rate_source != "saved"
    rate_mismatch = (saved_rate is not None and current_rate is not None
                     and saved_rate != current_rate)
    original_line = _report_money(original * qty) if original is not None and qty is not None else None
    selling_line = _report_money(selling * qty) if selling is not None and qty is not None else None
    # The saved original price is the restaurant base, not a customer's
    # pre-offer menu price. Old rows have no separate regular price snapshot.
    regular = _report_decimal(getattr(row, "regular_customer_unit_price", None))
    offer_unit = None
    offer_line = None
    offer_percent = None
    if regular is not None and selling is not None and regular >= selling:
        offer_unit = _report_money(regular - selling)
        if qty is not None:
            offer_line = _report_money(offer_unit * qty)
        if regular > 0:
            offer_percent = _report_money(offer_unit / regular * 100)

    # Ledger fields are snapshots, not an estimate of actual cash payouts.
    # Never substitute today's menu price or today's commission terms.
    snapshot_base = _report_decimal(row.snapshot_original)
    snapshot_selling = _report_decimal(getattr(row, "snapshot_selling", None))
    snapshot_qty = getattr(row, "snapshot_qty", None)
    snapshot_commission = _report_decimal(getattr(row, "snapshot_commission", None))
    snapshot_payable = _report_decimal(getattr(row, "snapshot_payable", None))
    snapshot_gross = _report_decimal(getattr(row, "snapshot_gross", None))
    snapshot_exists = getattr(row, "snapshot_id", None) is not None
    snapshot_complete = (
        snapshot_exists and snapshot_qty is not None and snapshot_base is not None
        and snapshot_selling is not None and snapshot_commission is not None
        and snapshot_payable is not None and snapshot_gross is not None
        and saved_rate is not None
    )
    snapshot_matches = False
    if snapshot_complete and qty is not None and original is not None and selling is not None:
        snapshot_matches = (
            snapshot_qty == qty and _report_money(snapshot_base) == _report_money(original)
            and _report_money(snapshot_selling) == _report_money(selling)
            and _report_money(snapshot_base * qty * saved_rate / Decimal("100")) == _report_money(snapshot_commission)
            and _report_money(min(snapshot_base, snapshot_selling) * qty) == _report_money(snapshot_gross)
            and _report_money(snapshot_gross - snapshot_commission) == _report_money(snapshot_payable)
        )
    commission = None
    net = None
    markup = None
    gross = None
    if beverage:
        report["beverage_lines"] += 1
        report["beverage_qty"] += qty or 0
        if selling_line is None:
            report["missing_beverage_selling"] += 1
        else:
            report["beverage_selling"] += selling_line
    else:
        report["food_orders"] = 1
        # Keep the existing base-less-commission report metrics unchanged.
        # Add only verified, matching ledger snapshots to saved totals.
        if snapshot_matches:
            report["matched_settlement_lines"] += 1
            report["saved_settlement_commission"] += _report_money(snapshot_commission)
            report["saved_settlement_payable"] += _report_money(snapshot_payable)
            report["saved_item_margin"] += _report_money(snapshot_selling * qty - snapshot_payable)
        else:
            report["missing_settlement_lines"] += 1
            if snapshot_exists:
                report["settlement_conflict_lines"] += 1
        report["food_qty"] += qty or 0
        report["unknown_categories"] += int(not classified)
        report["missing_qty"] += int(qty is None)
        report["missing_original"] += int(original_line is None)
        report["missing_selling"] += int(selling_line is None)
        report["estimated_rate_lines"] += int(estimated_rate)
        report["rate_mismatch_lines"] += int(rate_mismatch)
        report["default_rate_lines"] += int(rate_source == "default")
        report["rates"].add(rate)
        if current_rate is not None:
            report["configured_rates"].add(current_rate)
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
        if original_line is not None and selling_line is not None:
            markup = selling_line - original_line
            gross = markup + commission
            report["food_markup"] += markup
            report["food_gross"] += gross
    report["items"].append({
        "id": row.item_pk,
        "name": row.item_name or "Unnamed item",
        "weight": row.weight,
        "qty": qty,
        "category": row.saved_category or row.menu_category or "",
        "beverage": beverage,
        "classified": classified,
        "original_unit": original,
        "regular_unit": regular,
        "offer_unit": offer_unit,
        "offer_line": offer_line,
        "offer_percent": offer_percent,
        "snapshot_base": snapshot_base,
        "snapshot_selling": snapshot_selling,
        "snapshot_qty": snapshot_qty,
        "snapshot_rate": saved_rate,
        "snapshot_commission": snapshot_commission,
        "snapshot_payable": snapshot_payable,
        "snapshot_gross": snapshot_gross,
        "snapshot_exists": snapshot_exists,
        "snapshot_matches": snapshot_matches,
        "selling_unit": selling,
        "original_line": original_line,
        "selling_line": selling_line,
        "rate": rate if not beverage else None,
        "estimated_rate": estimated_rate and not beverage,
        "rate_source": rate_source if not beverage else None,
        "configured_rate": current_rate if not beverage else None,
        "rate_mismatch": rate_mismatch and not beverage,
        "food_markup": markup,
        "food_gross": gross,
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
    report["configured_rates"] = sorted(report["configured_rates"])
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
            Order.restaurant_id, Order.customer_id, Order.phone, Order.payment_type,
            Order.payment_status, Order.payment_review_required, Order.refund_status,
            Order.refund_amount,
            *(getattr(Order, name) for name in _BILL_FIELDS),
            OrderItem.id.label("item_pk"), OrderItem.item_name, OrderItem.weight,
            OrderItem.quantity, OrderItem.category.label("saved_category"),
            OrderItem.original_unit_price, OrderItem.price.label("selling_price"),
            OrderItem.regular_customer_unit_price,
            SettlementLine.id.label("snapshot_id"),
            SettlementLine.restaurant_unit_price.label("snapshot_original"),
            SettlementLine.customer_unit_price.label("snapshot_selling"),
            SettlementLine.quantity.label("snapshot_qty"),
            SettlementLine.commission_amount.label("snapshot_commission"),
            SettlementLine.restaurant_payable.label("snapshot_payable"),
            SettlementLine.restaurant_gross.label("snapshot_gross"),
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
    def filter_url(restaurant_id=selected, from_date=filters["from_date"], to_date=filters["to_date"]):
        args = {"restaurant_id": restaurant_id, "q": filters["q"],
                "status": filters["status"], "summary_scope": filters["summary_scope"],
                "from_date": from_date, "to_date": to_date}
        return url_for(".index", **{key: val for key, val in args.items() if val is not None and val != ""})

    date_options = []
    for label, first, last in (
        ("Today", today, today), ("Yesterday", today - DAY, today - DAY),
        ("Last 7 days", today - 6 * DAY, today), ("Last 30 days", today - 29 * DAY, today),
        ("All dates", None, None),
    ):
        first_text = first.isoformat() if first else ""
        last_text = last.isoformat() if last else ""
        date_options.append((label, filter_url(from_date=first_text, to_date=last_text),
                             filters["from_date"] == first_text and filters["to_date"] == last_text))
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
    activity = _activity_totals()
    scope_activity = _activity_totals()
    daily = defaultdict(_report_totals)
    daily_activity = defaultdict(_activity_totals)
    restaurant_summaries = defaultdict(_report_totals)
    restaurant_activity = defaultdict(_activity_totals)
    historical_rates = set()
    category_map = _report_category_map()
    # All counts and totals are computed before pagination using the same
    # restaurant/search/status/date predicates as the order list.
    report_query = query.filter(Order.created_at < midnight + DAY)
    for report in _report_rows(report_query, category_map):
        day, rid = report["day"], report["restaurant_id"]
        _activity_add(activity, report)
        _activity_add(daily_activity[day], report)
        _activity_add(restaurant_activity[rid], report)
        if filters["summary_scope"] == "all" or report["in_delivered_scope"]:
            _summary_add(summary, report)
            _activity_add(scope_activity, report)
            _summary_add(daily[day], report)
            _summary_add(restaurant_summaries[rid], report)
            historical_rates.update(report["rates"])
        if report["id"] in visible_ids:
            # The identity key is internal and not needed in item detail cards.
            order_financials[report["id"]] = {k: v for k, v in report.items() if k != "customer_key"}

    daily_totals = [(day, daily[day], _activity_finish(daily_activity[day]),
                     filter_url(from_date=day.isoformat(), to_date=day.isoformat()))
                    for day in sorted(daily_activity, reverse=True)]
    restaurant_totals = [
        (rid, names.get(rid, "Unknown restaurant"), restaurant_summaries[rid],
         _activity_finish(restaurant_activity[rid]),
         filter_url(restaurant_id=rid) if rid in names else None)
        for rid in sorted(restaurant_activity, key=lambda rid: (-restaurant_activity[rid]["orders"],
                        names.get(rid, "").casefold(), rid or 0))
    ]
    current_commission = None
    if selected is not None:
        terms = RestaurantSettlementTerms.query.filter_by(restaurant_id=selected).first()
        if terms:
            value = _report_decimal(terms.commission_percent)
            current_commission = value if value is not None and value <= 100 else None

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
        daily_totals=daily_totals, restaurant_totals=restaurant_totals,
        activity=_activity_finish(activity), scope_activity=_activity_finish(scope_activity),
        historical_rates=sorted(historical_rates), current_commission=current_commission,
        date_options=date_options,

    )
    return response, 200, {"Cache-Control": "private, no-store"}


@admin_orders_bp.get("/admin/restaurant-orders/rider-earnings")
def rider_earnings():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))
    # Lazy import keeps the original restaurant orders route independent.
    from admin_rider_earnings_report import render_rider_report
    return render_rider_report()
