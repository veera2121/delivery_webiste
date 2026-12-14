"""Record observed order milestones. No commits, dispatch, or notifications.

All new timestamps are naive UTC, matching the existing Order model.
Preparation start means the first explicit Preparing transition, not acceptance.
"""
from datetime import datetime, timezone


def _key(status):
    return ' '.join(str(status or '').lower().replace('_', ' ').split())


def _utc_naive(value=None):
    value = value if value is not None else datetime.now(timezone.utc)
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _once(order, field, now):
    if getattr(order, field) is None:
        setattr(order, field, now)
def record_restaurant_milestone(order, new_status, now=None):
    """
    Record restaurant milestones before status assignment.
    No commits or notifications.
    """

    old = _key(order.status)
    new = _key(new_status)

    print("\n========== ETA RESTAURANT DEBUG ==========")
    print("Order:", order.order_id)
    print("Restaurant ID:", order.restaurant_id)
    print("Raw old status:", repr(order.status))
    print("Raw new status:", repr(new_status))
    print("Normalized old status:", old)
    print("Normalized new status:", new)

    # Prevent duplicate status updates
    if old == new:

        print("ETA SKIPPED: Duplicate status")
        return

    # Protect completed and delivery-stage orders
    blocked_statuses = {
        "delivered",
        "completed",
        "cancelled",
        "canceled",
        "rejected",
        "declined",
        "assignment pending",
        "out for delivery",
        "picked up",
        "started",
        "delivery failed",
        "customer not available",
        "pending payment"
    }

    if old in blocked_statuses:

        print("ETA SKIPPED: Blocked old status:", old)
        return

    now = _utc_naive(now)

    field = None

    # ==========================================
    # RESTAURANT ACCEPTANCE
    # ==========================================

    if (
        new in {"accepted", "confirmed"}
        and old in {
            "pending",
            "placed",
            "accepted",
            "confirmed"
        }
    ):

        field = "restaurant_accepted_at"

    # ==========================================
    # PREPARATION STARTED
    # ==========================================

    elif (
        new == "preparing"
        and old in {
            "pending",
            "placed",
            "accepted",
            "confirmed"
        }
    ):

        field = "preparation_started_at"

    # ==========================================
    # FOOD READY
    # ==========================================

    elif (
        new in {"ready", "ready for pickup"}
        and old in {
            "pending",
            "placed",
            "accepted",
            "confirmed",
            "preparing"
        }
    ):

        field = "food_ready_at"

    # ==========================================
    # RECORD TIMESTAMP
    # ==========================================

    if field is None:

        print(
            "ETA SKIPPED: Unsupported transition:",
            old,
            "->",
            new
        )

    elif getattr(order, field, None) is not None:

        print(
            "ETA ALREADY RECORDED:",
            field,
            getattr(order, field)
        )

    else:

        _once(order, field, now)

        print(
            "ETA TIMESTAMP SET:",
            field,
            getattr(order, field)
        )

    print("Restaurant accepted:", order.restaurant_accepted_at)
    print("Preparation started:", order.preparation_started_at)
    print("Food ready:", order.food_ready_at)
    print("==========================================\n")
def record_delivery_start(order, now=None):
    """Call only after the rider's actual Start Delivery checks pass."""
    if _key(order.status) in {'out for delivery', 'picked up'} and order.pickup_status in {'qr_verified', 'restaurant_confirmed', 'picked_up'}:
        _once(order, 'delivery_started_at', _utc_naive(now))


def record_pickup_verified(order, verified_at):
    """Persist the existing QR verification event onto the Order as well."""
    if verified_at is not None and order.pickup_status == 'qr_verified':
        _once(order, 'pickup_verified_at', _utc_naive(verified_at))


def audit_eta_timestamps():
    from models import Order
    q = Order.query.filter(Order.status == 'Delivered')
    total = q.count()
    print('\n========== ETA TIMESTAMP COVERAGE ==========')
    print('Delivered orders:', total)
    for name in ('restaurant_accepted_at', 'preparation_started_at', 'food_ready_at', 'assigned_at', 'accepted_at', 'pickup_verified_at', 'delivery_started_at', 'delivered_time'):
        count = q.filter(getattr(Order, name).isnot(None)).count()
        print(f'{name}: {count}/{total}')
    print('\n========== VALID ORDERED TIMESTAMP PAIRS ==========')
    for start, end in (('restaurant_accepted_at','food_ready_at'), ('preparation_started_at','food_ready_at'), ('food_ready_at','delivery_started_at'), ('delivery_started_at','delivered_time'), ('created_at','delivered_time')):
        a, b = getattr(Order, start), getattr(Order, end)
        pairs = q.filter(a.isnot(None), b.isnot(None))
        print(f'{start} -> {end}: {pairs.filter(b > a).count()} positive / {pairs.count()} paired')
    print('Positive pairs are candidates only; exclude test orders and validate event semantics before training.')
