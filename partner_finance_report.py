"""Read-only partner earnings report. Stored settlement history is not rewritten."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo

from sqlalchemy import func
from models import (Category, Order, OrderItem, SettlementLine,
                    RestaurantSettlementTerms)

IST = ZoneInfo("Asia/Kolkata")
ZERO = Decimal("0.00")
BEVERAGES = {
    "beverage", "beverages", "drink", "drinks", "cold drink", "cold drinks",
    "cool drink", "cool drinks", "soft drink", "soft drinks", "juice", "juices",
    "fruit juice", "fruit juices", "fresh juice", "fresh juices", "milk shake",
    "milk shakes", "milkshake", "milkshakes", "shake", "shakes", "water",
    "mineral water", "packaged drinking water", "tea", "coffee", "tea coffee",
    "tea and coffee", "soda", "sodas", "lassi", "buttermilk", "mocktail",
    "mocktails", "smoothie", "smoothies",
}
GENERIC = {"", "other", "others", "uncategorized", "uncategorised", "general", "unknown"}


def norm(value):
    return re.sub(r"[^\w]+", " ", str(value or "").casefold()).strip()


def decimal(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() and result >= 0 else None
    except (ValueError, TypeError, InvalidOperation):
        return None


def money(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def display(value):
    return None if value is None else str(money(value))


def date_range(args, default_days=1):
    today = datetime.now(IST).date()
    raw_start, raw_end = args.get("from_date"), args.get("to_date")
    if raw_start or raw_end:
        if not raw_start or not raw_end:
            raise ValueError("Both from_date and to_date are required.")
        start, end = date.fromisoformat(raw_start), date.fromisoformat(raw_end)
    else:
        days = int(args.get("days", default_days))
        if days not in (1, 7, 30, 90):
            raise ValueError("Choose 1, 7, 30 or 90 days.")
        start, end = today - timedelta(days=days - 1), today
    if start > end or (end - start).days >= 366:
        raise ValueError("Choose a valid date range of at most 366 days.")
    return start, end


def utc_boundary(day):
    return datetime.combine(day, time.min, tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def iso_utc(value):
    return value.isoformat() + ("Z" if value.tzinfo is None else "") if value else None


def current_rate(rid):
    row = RestaurantSettlementTerms.query.filter_by(restaurant_id=rid).first()
    rate = decimal(row.commission_percent) if row else None
    return rate if rate is not None and rate <= 100 else None


def category_map():
    rows = Category.query.with_entities(
        Category.id, Category.name, Category.section, Category.parent_id
    ).all()
    by_id = {r.id: r for r in rows}
    result = defaultdict(set)
    for row in rows:
        cur, seen, beverage = row, set(), False
        while cur and cur.id not in seen:
            seen.add(cur.id)
            if norm(cur.section) in {"beverage", "beverages"}:
                beverage = True
                break
            cur = by_id.get(cur.parent_id)
        result[norm(row.name)].add(beverage)
    return result


def beverage_classification(item, mapped):
    category = norm(item.category)
    if category in BEVERAGES:
        return True, True
    flags = mapped.get(category, set())
    if category not in GENERIC and len(flags) == 1:
        return next(iter(flags)), True
    # Do not look up today's menu to invent historical categories.
    return False, False


def calculate_order(order, items, lines, mapped):
    by_item = {line.order_item_id: line for line in lines}
    original = selling = deduction = beverage_original = beverage_selling = ZERO
    missing_original = missing_selling = missing_rates = unknown_categories = 0
    missing_beverage_original = missing_beverage_selling = 0
    food_count = 0
    rates, line_details = set(), []
    ledger_gross = ledger_commission = ledger_net = ZERO
    ledger_complete = bool(items) and len(by_item) == len(items)
    attached = set()
    for item in items:
        line = by_item.get(item.id)
        quantity = item.quantity if isinstance(item.quantity, int) and item.quantity > 0 else None
        op = decimal(item.original_unit_price)
        if op is None and line is not None:
            op = decimal(line.restaurant_unit_price)
        sp = decimal(item.price)
        rate = decimal(line.commission_percent) if line is not None else None
        if rate is not None and rate > 100:
            rate = None
        gross = money(op * quantity) if op is not None and quantity is not None else None
        sold = money(sp * quantity) if sp is not None and quantity is not None else None
        bev, classified = beverage_classification(item, mapped)
        cut = money(gross * rate / Decimal(100)) if gross is not None and rate is not None and not bev else None
        if bev:
            missing_beverage_original += int(gross is None)
            missing_beverage_selling += int(sold is None)
            beverage_original += gross if gross is not None else ZERO
            beverage_selling += sold if sold is not None else ZERO
        else:
            food_count += 1
            unknown_categories += int(not classified)
            missing_original += int(gross is None)
            missing_selling += int(sold is None)
            missing_rates += int(rate is None)
            if rate is not None:
                rates.add(rate)
            if gross is not None:
                original += gross
            if sold is not None:
                selling += sold
            if cut is not None:
                deduction += cut
        # Validate saved ledger against its own original/selling unit prices,
        # not against the expectation that original equals selling.
        if line is not None:
            lg = decimal(line.restaurant_gross)
            lc = decimal(line.commission_amount)
            lp = decimal(line.restaurant_payable)
            lu = decimal(line.restaurant_unit_price)
            cu = decimal(line.customer_unit_price)
            cv = decimal(line.customer_item_value)
            complete = (quantity is not None and line.quantity == quantity and
                        lg is not None and lc is not None and lp is not None and
                        lu is not None and cu is not None and cv is not None and
                        lg == money(lu * quantity) and cv == money(cu * quantity) and
                        sp is not None and money(cu) == money(sp) and
                        lg - lc == lp)
            ledger_complete = ledger_complete and complete
            if lg is not None: ledger_gross += lg
            if lc is not None: ledger_commission += lc
            if lp is not None: ledger_net += lp
            if line.settlement_id is not None: attached.add(line.settlement_id)
        else:
            ledger_complete = False
        line_details.append({
            "name": item.item_name or "", "quantity": quantity,
            "category": item.category or "", "beverage": bev,
            "category_confirmed": classified,
            "original_unit_price": display(op), "selling_unit_price": display(sp),
            "original_amount": display(gross), "selling_amount": display(sold),
            "commission_percent": display(rate) if not bev else None,
            "commission_amount": display(cut),
            "after_commission": display(gross - cut) if cut is not None else None,
        })
    held = bool(order.payment_review_required or norm(order.payment_status) == "refunded"
                or norm(order.refund_status) in {"refunded", "processing"}
                or (decimal(order.refund_amount) or ZERO) > 0
                or (norm(order.payment_type) in {"online", "upi", "card"} and
                    norm(order.payment_status) not in {"paid", "captured", "success"}))
    complete = bool(items) and not held and not missing_original and not missing_rates
    return {
        "id": order.id, "order_id": order.order_id, "status": order.status,
        "payment_status": order.payment_status, "created_at": iso_utc(order.created_at),
        "delivered_at": iso_utc(order.delivered_time), "date_fallback": not bool(order.delivered_time),
        "food_value": display(selling) if items and not missing_selling else None,
        "original_amount": display(original) if items and not missing_original else None,
        "gross": display(original) if items and not missing_original else None,
        "selling_amount": display(selling) if items and not missing_selling else None,
        "commission": display(deduction) if complete else None,
        "payable": display(original - deduction) if complete else None,
        "known_original": display(original), "known_selling": display(selling),
        "known_commission": display(deduction),
        "beverage_original": display(beverage_original) if not missing_beverage_original else None,
        "beverage_selling": display(beverage_selling) if not missing_beverage_selling else None,
        "commission_rates": [display(r) for r in sorted(rates)],
        "snapshot_complete": complete, "payment_review": held,
        "missing_original_count": missing_original, "missing_rate_count": missing_rates,
        "missing_selling_count": missing_selling, "unknown_category_count": unknown_categories,
        "food_item_count": food_count, "items": line_details,
        "ledger_gross": display(ledger_gross) if ledger_complete else None,
        "ledger_commission": display(ledger_commission) if ledger_complete else None,
        "ledger_payable": display(ledger_net) if ledger_complete else None,
        "settlement_ids": sorted(attached),
        "stage": ("Payment / refund review" if held else
                  "Missing original price or rate" if not complete else
                  "Linked to recorded settlement" if attached else
                  "Delivered — estimated food earnings"),
    }


def delivered_report(rid, start, end):
    timestamp = func.coalesce(Order.delivered_time, Order.created_at)
    query = Order.query.filter(
        Order.restaurant_id == rid,
        func.lower(func.trim(Order.status)).in_(("delivered", "completed")),
        timestamp >= utc_boundary(start),
        timestamp < utc_boundary(end + timedelta(days=1)),
    ).order_by(timestamp.desc(), Order.id.desc())
    orders = query.all()
    mapped = category_map()
    items_by, lines_by = defaultdict(list), defaultdict(list)
    ids = [o.id for o in orders]
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        for item in OrderItem.query.filter(
                OrderItem.order_id.in_(chunk), OrderItem.is_removed.is_(False)).all():
            items_by[item.order_id].append(item)
        for line in SettlementLine.query.filter(
                SettlementLine.order_id.in_(chunk), SettlementLine.restaurant_id == rid).all():
            lines_by[line.order_id].append(line)
    rows = [calculate_order(o, items_by[o.id], lines_by[o.id], mapped) for o in orders]
    eligible = [r for r in rows if r["snapshot_complete"]]
    def total(field):
        return None if rows and not eligible else display(sum((Decimal(r[field]) for r in eligible if r[field] is not None), ZERO))
    # Every financial summary value is over the same confirmed subset. Never
    # make a missing original price look like a zero-price order.
    summary = {
        "from_date": start.isoformat(), "to_date": end.isoformat(),
        "date_basis": "Delivered date (IST); creation date fallback for legacy records",
        "delivered_orders": len(rows), "included_orders": len(eligible),
        "review_orders": len(rows) - len(eligible),
        "legacy_date_count": sum(r["date_fallback"] for r in rows),
        "unclassified_category_count": sum(r["unknown_category_count"] for r in eligible),
        "current_commission_percent": display(current_rate(rid)),
        "original_amount": total("original_amount"),
        "commission_amount": total("commission"),
        "after_commission": total("payable"),
        "selling_amount": (total("selling_amount") if all(r["selling_amount"] is not None for r in eligible) else None),
        "beverage_selling": (total("beverage_selling") if all(r["beverage_selling"] is not None for r in eligible) else None),
        "beverage_original": (total("beverage_original") if all(r["beverage_original"] is not None for r in eligible) else None),
        "scope": "Food-only estimate; recognized beverages, delivery and refunds excluded. Unclassified categories are included as food and flagged. Recorded settlements are separate.",
        "commission_rates": sorted({v for r in eligible for v in r["commission_rates"]}, key=Decimal),
    }
    return summary, rows
