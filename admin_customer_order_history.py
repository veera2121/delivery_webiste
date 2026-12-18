"""RucHiGo admin customer-history counts.

In app.py, after db and Order are defined and before the app starts:
    from admin_customer_order_history import register_admin_customer_order_history
    register_admin_customer_order_history(app, db, Order)

No new route or migration. Existing authenticated dashboard routes render
the count through a Jinja global, once per full-page or AJAX render.
"""
from sqlalchemy import and_, case, func


EXCLUDED_ORDER_STATUSES = ("", "pending payment", "payment failed")


def normalize_customer_phone(value):
    """Match the employee dashboard's Indian mobile normalization."""
    digits = "".join(ch for ch in str(value or "") if ch in "0123456789")
    if len(digits) == 10:
        return digits
    if len(digits) == 12 and digits.startswith("91"):
        return digits[-10:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[-10:]
    return None


def register_admin_customer_order_history(app, db, Order):
    """Register a batched, read-only aggregate for the existing admin templates."""

    def admin_customer_order_counts(orders):
        phone_by_order = {
            order.id: normalize_customer_phone(order.phone)
            for order in orders
        }
        phones = {phone for phone in phone_by_order.values() if phone}
        if not phones:
            return {}

        digits = func.regexp_replace(
            func.coalesce(Order.phone, ""), "[^0-9]", "", "g"
        )
        normalized_phone = case(
            (func.length(digits) == 10, digits),
            (
                and_(func.length(digits) == 12, func.left(digits, 2) == "91"),
                func.right(digits, 10),
            ),
            (
                and_(func.length(digits) == 11, func.left(digits, 1) == "0"),
                func.right(digits, 10),
            ),
            else_=None,
        )

        # Count across all dates, locations and restaurant categories. No order
        # details outside the current page are exposed to the template.
        counts = dict(
            db.session.query(normalized_phone, func.count(Order.id))
            .filter(
                normalized_phone.in_(phones),
                func.lower(func.trim(func.coalesce(Order.status, ""))).notin_(
                    EXCLUDED_ORDER_STATUSES
                ),
            )
            .group_by(normalized_phone)
            .all()
        )
        return {
            order_id: int(counts.get(phone, 0))
            for order_id, phone in phone_by_order.items()
            if phone
        }

    app.add_template_global(
        admin_customer_order_counts, name="admin_customer_order_counts"
    )
    return admin_customer_order_counts
