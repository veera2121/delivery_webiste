from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_
from sqlalchemy.orm import lazyload

DEFAULT_COMMISSION_PERCENT = Decimal("10.00")
CENT = Decimal("0.01")


def money(value):
    return Decimal(str(value or "0")).quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_line(restaurant_unit_price, customer_unit_price, quantity, commission_percent):
    """Calculate commission and restaurant payable using original-price commission and restaurant-funded item discounts."""
    original = money(restaurant_unit_price)
    offer_price = money(customer_unit_price)
    qty = int(quantity)
    rate = Decimal(str(commission_percent)).quantize(Decimal("0.01"))

    if qty < 1:
        raise ValueError("Quantity must be at least 1.")
    if original < 0 or offer_price < 0:
        raise ValueError("Prices cannot be negative.")
    if rate < 0 or rate > 100:
        raise ValueError("Commission must be between 0 and 100%.")

    original_total = money(original * qty)
    offer_total = money(offer_price * qty)
    discount = money(max(original_total - offer_total, Decimal("0.00")))

    # Commission is based on the actual offer price.
    commission = money(original_total * rate / Decimal("100"))
    gross = min(original_total, offer_total)
    payable = money(gross - commission)
    if payable < 0:
        raise ValueError("Discount exceeds restaurant payable; review funding.")

    return {
        "quantity": qty,
        "restaurant_unit_price": original,
        "customer_unit_price": offer_price,
        "commission_percent": rate,
        "restaurant_gross": gross,
        "customer_item_value": offer_total,
        "markup_amount": money(offer_total - original_total),
        "commission_amount": commission,
        "restaurant_payable": payable,
    }

def get_restaurant_commission_percent(RestaurantSettlementTerms, restaurant_id):
    """Return the restaurant's currently agreed rate; default is 10% if not configured."""
    terms = RestaurantSettlementTerms.query.filter_by(restaurant_id=restaurant_id).first()
    if not terms:
        return DEFAULT_COMMISSION_PERCENT
    return Decimal(str(terms.commission_percent)).quantize(Decimal("0.01"))


def create_settlement_line(db, SettlementLine, order, order_item,
                           restaurant_unit_price, customer_unit_price,
                           commission_percent=None):
    """Create immutable price/commission snapshot inside the order transaction."""
    if order_item.id is None:
        db.session.flush()

    existing = SettlementLine.query.filter_by(order_item_id=order_item.id).first()
    if existing:
        return existing

    # Explicit zero is valid. Resolve current terms only when no rate was supplied.
    if commission_percent is None:
        from models import RestaurantSettlementTerms
        commission_percent = get_restaurant_commission_percent(
            RestaurantSettlementTerms, order.restaurant_id
        )

    values = calculate_line(
        restaurant_unit_price=restaurant_unit_price,
        customer_unit_price=customer_unit_price,
        quantity=getattr(order_item, "quantity", 1) or 1,
        commission_percent=commission_percent,
    )
    line = SettlementLine(
        order_id=order.id,
        order_item_id=order_item.id,
        restaurant_id=order.restaurant_id,
        **values,
    )
    db.session.add(line)
    db.session.flush()
    return line


def is_delivered(order):
    return str(getattr(order, "status", "") or "").strip().lower() in {"delivered", "customer not available"}


def is_online(order):
    value = str(getattr(order, "payment_type", "") or "").strip().lower()
    return value in {"online", "razorpay", "upi", "card", "netbanking"}


def online_payment_confirmed(order):
    # Adapt this set if your gateway writes a different canonical status.
    status = str(getattr(order, "payment_status", "") or "").strip().lower()
    verified = bool(getattr(order, "payment_verified", False))
    return verified or status in {"paid", "success", "successful", "completed", "captured"}


def order_collection_verified(order, CODCollection):
    if getattr(order, "payment_review_required", False):
        return False
    if is_online(order):
        return online_payment_confirmed(order)
    cod = CODCollection.query.filter_by(order_id=order.id).first()
    if not cod:
        return False
    return cod.status == "reconciled" and money(cod.collected_amount) == money(cod.expected_amount)



def get_order_lines(order, SettlementLine):
    """Return settlement snapshots for an order."""
    return SettlementLine.query.filter_by(order_id=order.id).all()


def _lock_settlement_generation(db):
    """Serialize generation across periods, including overlapping date ranges."""
    from sqlalchemy import text

    if db.session.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Settlement generation requires PostgreSQL transaction locking.")
    # A fixed application-specific two-integer advisory lock. Released on commit/rollback.
    db.session.execute(text("SELECT pg_advisory_xact_lock(784621, 31001)"))


def generate_weekly_drafts(db, Order, Restaurant, SettlementLine, RestaurantSettlement,
                           CODCollection, period_start, period_end):
    """Refresh one open draft per restaurant/period, or create a supplementary draft.

    Approved and paid statements and their lines are never reassigned. Do not split
    an order across statements. Existing draft lines are retained if they need review.
    The date convention is unchanged: stored delivered_time, falling back to updated_at.
    """
    from sqlalchemy import select
    from models import OrderItem

    if period_end < period_start:
        raise ValueError("Week end cannot be before week start.")

    try:
        _lock_settlement_generation(db)

        # Lock existing statements in a deterministic order. This also coordinates
        # with approve_settlement / record_payout, which lock the same table rows.
        table = RestaurantSettlement.__table__
        statement_ids = db.session.execute(
            select(table.c.id).where(
                table.c.period_start == period_start,
                table.c.period_end == period_end,
            ).order_by(table.c.id).with_for_update()
        ).scalars().all()
        statements = RestaurantSettlement.query.options(lazyload("*")).filter(
            RestaurantSettlement.id.in_(statement_ids)
        ).populate_existing().all()
        drafts = {}
        closed_restaurants = set()
        for statement in statements:
            rid = statement.restaurant_id
            if statement.status == "draft":
                if rid in drafts:
                    raise ValueError(f"Restaurant {rid} has multiple drafts for this period. Review before generating.")
                drafts[rid] = statement
            elif statement.status in ("approved", "paid"):
                closed_restaurants.add(rid)
            else:
                raise ValueError(f"Unexpected settlement status on #{statement.id}.")

        # Read only current values; a long-running shell may otherwise hold stale ORM objects.
        orders = Order.query.options(lazyload("*")).populate_existing().all()
        order_by_id = {o.id: o for o in orders}
        all_lines = SettlementLine.query.populate_existing().all()
        by_order = {}
        by_statement = {}
        for line in all_lines:
            by_order.setdefault(line.order_id, []).append(line)
            if line.settlement_id is not None:
                by_statement.setdefault(line.settlement_id, []).append(line)

        active_ids = {}
        for oid, item_id in db.session.query(OrderItem.order_id, OrderItem.id).filter(
            OrderItem.is_removed.is_(False)
        ).all():
            active_ids.setdefault(oid, set()).add(item_id)

        selected = {rid: list(by_statement.get(s.id, [])) for rid, s in drafts.items()}
        issues = {}
        def flag(rid, oid, reason):
            issues.setdefault(rid, {}).setdefault(oid, set()).add(reason)

        def in_period(order):
            dt = getattr(order, "delivered_time", None) or getattr(order, "not_delivered_time", None) or getattr(order, "updated_at", None)
            if dt is None:
                return False
            day = (dt + timedelta(hours=5, minutes=30)).date() if isinstance(dt, datetime) else dt
            return period_start <= day <= period_end

        def problem(order, lines):
            if not order or not is_delivered(order) or not in_period(order):
                return "delivery status/date invalid"
            if getattr(order, "payment_review_required", False):
                return "payment review required"
            ids = active_ids.get(order.id, set())
            if not ids or ids != {line.order_item_id for line in lines} or len(ids) != len(lines):
                return "missing or inconsistent item snapshots"
            if any(line.restaurant_id != order.restaurant_id for line in lines):
                return "restaurant mismatch"
            if any(money(line.restaurant_gross) - money(line.commission_amount)
                   != money(line.restaurant_payable) for line in lines):
                return "snapshot payout mismatch"
            for line in lines:
                expected = calculate_line(line.restaurant_unit_price, line.customer_unit_price, line.quantity, line.commission_percent)
                if any(money(getattr(line, k)) != money(expected[k]) for k in ('restaurant_gross','commission_amount','restaurant_payable')):
                    return "legacy calculation requires review"
            from wallet_settlement_guard import validate_lines
            try:
                validate_lines(order, lines, OrderItem.query.filter_by(order_id=order.id).all())
            except ValueError as exc:
                return str(exc)
            return None

        # Keep already assigned draft lines in the totals, but block approval if
        # the order is no longer eligible or if its snapshots are split.
        for rid, statement in drafts.items():
            for oid in {line.order_id for line in selected[rid]}:
                order = order_by_id.get(oid)
                lines = by_order.get(oid, [])
                reason = problem(order, lines)
                if not order or order.restaurant_id != rid:
                    reason = "restaurant mismatch"
                if any(line.settlement_id not in (None, statement.id) for line in lines):
                    reason = "order split across settlements"
                if reason:
                    flag(rid, oid, reason)

        for order in orders:
            rid = getattr(order, "restaurant_id", None)
            if not rid or not is_delivered(order):
                continue
            lines = by_order.get(order.id, [])
            if not in_period(order):
                if not (getattr(order, "delivered_time", None) or getattr(order, "not_delivered_time", None) or getattr(order, "updated_at", None)) and (not lines or any(line.settlement_id is None for line in lines)):
                    flag(rid, order.id, "delivery date missing")
                continue
            draft = drafts.get(rid)
            draft_id = draft.id if draft else None
            unassigned = [line for line in lines if line.settlement_id is None]
            if lines and not unassigned and all(line.settlement_id != draft_id for line in lines):
                # Entire order already assigned to another statement. Never take it again.
                continue
            if any(line.settlement_id not in (None, draft_id) for line in lines):
                flag(rid, order.id, "order split across settlements")
                continue
            reason = problem(order, lines)
            if reason:
                flag(rid, order.id, reason)
                continue
            if unassigned:
                selected.setdefault(rid, []).extend(unassigned)

        created_or_updated = []
        for rid in sorted(set(drafts) | set(selected) | set(issues)):
            lines = selected.get(rid, [])
            review = issues.get(rid, {})
            settlement = drafts.get(rid)
            if settlement is None:
                if not lines and not review:
                    continue
                settlement = RestaurantSettlement(
                    restaurant_id=rid,
                    period_start=period_start,
                    period_end=period_end,
                    status="draft",
                )
                db.session.add(settlement)
                db.session.flush()

            for line in lines:
                if line.settlement_id not in (None, settlement.id):
                    raise ValueError(f"Settlement line {line.id} is already assigned.")
                if line.settlement_id is None:
                    line.settlement_id = settlement.id

            def total(field):
                return money(sum((money(getattr(line, field)) for line in lines), Decimal("0")))

            settlement.order_count = len({line.order_id for line in lines})
            settlement.food_gross = total("restaurant_gross")
            settlement.customer_item_value = total("customer_item_value")
            settlement.markup_total = total("markup_amount")
            settlement.commission_total = total("commission_amount")
            # Existing workflow does not support manual adjustments during generation.
            if money(settlement.adjustment_total) != 0:
                raise ValueError(f"Settlement #{settlement.id} has adjustments; review manually before refreshing.")
            settlement.adjustment_total = Decimal("0.00")
            settlement.payout_total = total("restaurant_payable")
            settlement.missing_snapshot_count = len(review)
            prefix = "Supplementary draft. " if rid in closed_restaurants else "Draft generated. "
            if review:
                details = "; ".join(
                    f"order {oid}: {', '.join(sorted(reasons))}"
                    for oid, reasons in sorted(review.items())
                )
                settlement.notes = prefix + "Review required before approval: " + details
            else:
                settlement.notes = prefix + "Review totals before approval."
            created_or_updated.append(settlement)

        db.session.commit()
        return created_or_updated
    except Exception:
        db.session.rollback()
        raise


def approve_settlement(db, RestaurantSettlement, settlement_id, admin_name=None):
    from sqlalchemy import select

    table = RestaurantSettlement.__table__

    # Lock only the settlement table row. No ORM relationships are joined.
    locked_id = db.session.execute(
        select(table.c.id)
        .where(table.c.id == settlement_id)
        .with_for_update()
    ).scalar_one_or_none()

    if locked_id is None:
        raise ValueError("Settlement not found.")

    # Load the ORM object separately; this query does not request a row lock.
    settlement = RestaurantSettlement.query.filter_by(id=locked_id).populate_existing().first()

    if not settlement:
        raise ValueError("Settlement not found.")

    if settlement.status != "draft":
        raise ValueError("Only draft settlements can be approved.")

    if settlement.missing_snapshot_count:
        raise ValueError(
            "Cannot approve: missing or inconsistent price snapshots must be resolved."
        )

    if not settlement.order_count:
        raise ValueError("Cannot approve a settlement without orders.")

    if settlement.payout_total < 0:
        raise ValueError("Cannot approve a negative payout.")

    from models import Order, OrderItem, SettlementLine
    from wallet_settlement_guard import validate_lines
    for oid in {line.order_id for line in settlement.lines}:
        order = Order.query.filter_by(id=oid).populate_existing().with_for_update().one()
        lines = SettlementLine.query.filter_by(order_id=oid).all()
        items = OrderItem.query.filter_by(order_id=oid).all()
        if not is_delivered(order) or {i.id for i in items if not i.is_removed} != {l.order_item_id for l in lines} or any(l.settlement_id != settlement.id for l in lines):
            raise ValueError("Order changed; regenerate statement.")
        for line in lines:
            expected = calculate_line(line.restaurant_unit_price, line.customer_unit_price, line.quantity, line.commission_percent)
            if any(money(getattr(line,k)) != expected[k] for k in ("restaurant_gross","commission_amount","restaurant_payable")):
                raise ValueError("Legacy snapshot requires review.")
        validate_lines(order, lines, items)
    settlement.status = "approved"
    settlement.approved_at = datetime.utcnow()
    settlement.approved_by = (admin_name or "admin")[:120]

    db.session.commit()
    return settlement

def record_payout(
    db,
    RestaurantSettlement,
    SettlementPayout,
    settlement_id,
    amount,
    payment_reference,
    paid_on,
    payment_method="bank_transfer",
    notes=None,
    recorded_by=None,
):
    from sqlalchemy import select
    from datetime import datetime

    _lock_settlement_generation(db)
    # Lock only the settlement table row; avoid ORM relationship joins.
    table = RestaurantSettlement.__table__

    locked_id = db.session.execute(
        select(table.c.id)
        .where(table.c.id == settlement_id)
        .with_for_update()
    ).scalar_one_or_none()

    if locked_id is None:
        raise ValueError("Settlement not found.")

    # Load the ORM object separately, without requesting a row lock.
    settlement = (
        RestaurantSettlement.query
        .filter_by(id=locked_id)
        .populate_existing()
        .first()
    )

    if not settlement:
        raise ValueError("Settlement not found.")

    if settlement.status != "approved":
        raise ValueError("Only approved settlements can be marked paid.")

    from sqlalchemy import text, func
    db.session.execute(text("SELECT pg_advisory_xact_lock(784621, 31002)"))
    paid = sum((money(p.amount) for p in SettlementPayout.query.filter_by(settlement_id=settlement.id).all()), money(0))
    amount = money(amount)
    if not amount.is_finite() or amount <= 0 or amount > money(settlement.payout_total) - paid:
        raise ValueError("Amount must be positive and no greater than outstanding balance.")
    reference = str(payment_reference or "").strip()
    if not reference or len(reference) > 160:
        raise ValueError("Valid payment reference required.")
    if SettlementPayout.query.filter(func.lower(SettlementPayout.payment_reference) == reference.lower()).first():
        raise ValueError("Payment reference already recorded.")

    payout = SettlementPayout(
        settlement_id=settlement.id,
        amount=amount,
        payment_reference=reference[:160],
        paid_on=paid_on,
        payment_method=(payment_method or "bank_transfer")[:40],
        notes=notes,
        recorded_by=(recorded_by or "admin")[:120],
    )

    db.session.add(payout)
    if paid + amount == money(settlement.payout_total):
        settlement.status = "paid"
        settlement.paid_at = datetime.utcnow()

    db.session.commit()
    return payout


def reconcile_cod(db, Order, CODCollection, order_id, collected_amount,
                  expected_amount=None, collected_by="rider", handover_reference=None,
                  notes=None, reconciled_by=None):
    order = Order.query.filter_by(id=order_id).with_for_update().first()
    if not order:
        raise ValueError("Order not found.")
    if not is_delivered(order):
        raise ValueError("COD can only be reconciled after the order is delivered.")
    if is_online(order):
        raise ValueError("This is an online-payment order, not COD.")
    if expected_amount is None:
        computed_total = order.get_final_total() if hasattr(order, "get_final_total") else getattr(order, "final_total", 0)
        expected = money(computed_total)
    else:
        expected = money(expected_amount)
    collected = money(collected_amount)
    status = "reconciled" if collected == expected else ("short" if collected < expected else "over")
    existing = CODCollection.query.filter_by(order_id=order.id).first()
    if existing:
        if existing.status == "reconciled":
            raise ValueError("COD is already reconciled. Use an audited adjustment workflow to change it.")
        existing.expected_amount = expected
        existing.collected_amount = collected
        existing.collected_by = collected_by
        existing.handover_reference = handover_reference
        existing.notes = notes
        existing.reconciled_by = reconciled_by
        existing.reconciled_at = datetime.utcnow()
        existing.status = status
        record = existing
    else:
        record = CODCollection(
            order_id=order.id,
            expected_amount=expected,
            collected_amount=collected,
            collected_by=collected_by,
            handover_reference=handover_reference,
            notes=notes,
            reconciled_by=reconciled_by,
            status=status,
        )
        db.session.add(record)
    db.session.commit()
    return record
