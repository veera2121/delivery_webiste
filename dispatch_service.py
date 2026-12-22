from math import radians, sin, cos, sqrt, atan2, isfinite
from datetime import datetime, timedelta

from flask import current_app

from models import (
    db,
    Order,
    DeliveryPerson,
    DeliverySettings,
    DeliveryAssignmentAttempt,
)

from notification_service import (
    send_new_order_notification
)


# ==========================================================
# CONSTANTS
# ==========================================================

ASSIGNMENT_TIMEOUT_SECONDS = 30

# Previous Reject/Expired attempts are tracked per order+rider in the DB.
# Rejection and expiry permit bounded retries after separate cooldowns.

# ----------------------------------------------------------
# Route batching
# ----------------------------------------------------------

MAX_BATCH_ORDERS = 2

MAX_BATCH_DESTINATION_DISTANCE_KM = 1.5

BATCHABLE_RIDER_ORDER_STATUSES = [
    "Out for Delivery",
    "Picked Up",
    "Started",
]

ACTIVE_RIDER_ORDER_STATUSES = [
    "Assigned",
    "Assignment Pending",
    "Out for Delivery",
    "Picked Up",
    "Started",
]


# ==========================================================
# STATUS CONSTANTS
# ==========================================================

ASSIGNMENT_PENDING_STATUS = "Assignment Pending"

OUT_FOR_DELIVERY_STATUS = "Out for Delivery"

READY_STATUS = "Ready"

RIDER_PENDING_RESPONSE = "Pending"

RIDER_ACCEPTED_RESPONSE = "Accepted"

RIDER_REJECTED_RESPONSE = "Rejected"

RIDER_EXPIRED_RESPONSE = "Expired"

# Outcomes used for history reconciliation; retry eligibility is evaluated separately.
TERMINAL_ATTEMPT_STATUSES = {
    RIDER_REJECTED_RESPONSE,
    RIDER_EXPIRED_RESPONSE,
}


# ==========================================================
# PERSISTENT ORDER/RIDER ASSIGNMENT HISTORY
# ==========================================================

def _attempts_for_order(order_id):
    return DeliveryAssignmentAttempt.query.filter_by(order_id=order_id)


RETRY_COOLDOWN_SECONDS = 60
MAX_TIMEOUT_RETRIES = 2
REJECTION_COOLDOWN_SECONDS = 180
MAX_OFFERS_PER_RIDER = 3
HEARTBEAT_TIMEOUT_SECONDS = 90


def _terminal_attempt_for_rider(order_id, rider_id):
    rows = _attempts_for_order(order_id).filter_by(rider_id=rider_id).order_by(DeliveryAssignmentAttempt.id.desc()).all()
    if len(rows) >= MAX_OFFERS_PER_RIDER:
        return rows[0]
    if rows:
        last = rows[0]
        if last.status in ('Rejected', 'Expired', 'Transferred'):
            cooldown = RETRY_COOLDOWN_SECONDS if last.status == 'Expired' else REJECTION_COOLDOWN_SECONDS
            if datetime.utcnow() - (last.resolved_at or last.assigned_at) < timedelta(seconds=cooldown):
                return last
    return None


def current_assignment_attempt(order):
    if not order.delivery_person_id:
        return None
    return _attempts_for_order(order.id).filter_by(rider_id=order.delivery_person_id).order_by(DeliveryAssignmentAttempt.id.desc()).first()


def assignment_attempt_matches(order, data, status):
    attempt = current_assignment_attempt(order)
    return bool(attempt and attempt.status == status and str(attempt.id) == str(data.get('assignment_attempt_id')))


def attempted_rider_ids_for_order(order_id):
    attempts = _attempt_snapshot(order_id)
    return {rid for rid, rows in attempts.items() if _blocked_history(rows, datetime.utcnow())}

def _attempt_snapshot(order_id):
    groups = {}
    for attempt in _attempts_for_order(order_id).order_by(DeliveryAssignmentAttempt.id.desc()).all():
        groups.setdefault(attempt.rider_id, []).append(attempt)
    return groups

def _blocked_history(rows, now):
    if len(rows) >= MAX_OFFERS_PER_RIDER:
        return True
    if rows and rows[0].status in ('Rejected', 'Expired', 'Transferred'):
        last = rows[0]
        cooldown = RETRY_COOLDOWN_SECONDS if last.status == 'Expired' else REJECTION_COOLDOWN_SECONDS
        return now - (last.resolved_at or last.assigned_at) < timedelta(seconds=cooldown)
    return False

def _active_by_rider(riders):
    groups = {r.id: [] for r in riders}
    if not groups:
        return groups
    # A concurrent assignment can change delivery_person_id in PostgreSQL
    # while this session still holds the original Ready order in its identity map.
    # Refresh ORM rows and group by the owner returned in the SAME SQL snapshot.
    rows = (db.session.query(Order, Order.delivery_person_id)
            .filter(Order.delivery_person_id.in_(list(groups)),
                    Order.status.in_(ACTIVE_RIDER_ORDER_STATUSES))
            .populate_existing().order_by(Order.id).all())
    for order, owner_id in rows:
        bucket = groups.get(owner_id)
        if bucket is not None:
            bucket.append(order)
    return groups

def _online_fresh_riders():
    now = datetime.utcnow()
    return [r for r in DeliveryPerson.query.filter(
        DeliveryPerson.is_active.is_(True), DeliveryPerson.is_online.is_(True),
        DeliveryPerson.last_seen >= now - timedelta(seconds=HEARTBEAT_TIMEOUT_SECONDS)
    ).order_by(DeliveryPerson.id).all() if _fresh(r)]


def _sync_legacy_terminal_outcome(order):
    """Backfill history if a legacy reject/expiry route cleared the rider ID.

    The currently deployed reject route sets order.rider_response and clears
    delivery_person_id. The assignment row retains the rider ID, so use the
    latest still-pending attempt to reconcile it to Rejected/Expired.
    """
    if not order or order.delivery_person_id is not None:
        return

    outcome = (getattr(order, "rider_response", None) or "").strip()
    if outcome not in TERMINAL_ATTEMPT_STATUSES:
        return

    attempt = (
        _attempts_for_order(order.id)
        .filter(DeliveryAssignmentAttempt.status == RIDER_PENDING_RESPONSE)
        .order_by(DeliveryAssignmentAttempt.id.desc())
        .first()
    )
    if attempt:
        attempt.status = outcome
        attempt.resolved_at = (
            getattr(order, "rejected_at", None) or datetime.utcnow()
        )
        db.session.flush()
        from rider_earnings_service import outcome as earning_outcome
        earning_outcome(attempt, outcome)
        print(
            f"🧾 HISTORY RECONCILED: order={order.id} "
            f"rider={attempt.rider_id} outcome={outcome}"
        )


def record_assignment_attempt(order, rider, now=None, *, manual_retry=False):
    """Create a Pending history row for a newly offered assignment.

    Returns False if retry limits apply (unless manually overridden),
    or if a duplicate pending offer already exists for this order/rider.
    Caller commits the order and history in the same transaction.
    """
    if not order or not rider:
        return False

    _sync_legacy_terminal_outcome(order)

    terminal = _terminal_attempt_for_rider(order.id, rider.id)
    if terminal and not manual_retry:
        print(
            f"⛔ ASSIGNMENT HISTORY BLOCK: order={order.order_id} "
            f"rider={rider.id} previous outcome={terminal.status}"
        )
        return False

    pending = (
        _attempts_for_order(order.id)
        .filter(
            DeliveryAssignmentAttempt.rider_id == rider.id,
            DeliveryAssignmentAttempt.status == RIDER_PENDING_RESPONSE,
        )
        .order_by(DeliveryAssignmentAttempt.id.desc())
        .first()
    )
    if pending:
        print(
            f"⛔ DUPLICATE OFFER BLOCK: order={order.order_id} "
            f"rider={rider.id} already has a pending attempt"
        )
        return False

    now = now or datetime.utcnow()
    attempt = DeliveryAssignmentAttempt(
        order_id=order.id,
        rider_id=rider.id,
        status=RIDER_PENDING_RESPONSE,
        assigned_at=now,
        expires_at=getattr(order, "assignment_expires_at", None),
        resolved_at=None,
    )
    db.session.add(attempt)
    db.session.flush()
    from rider_earnings_service import quote
    quote(order, rider, attempt, _distance(order, rider), now)
    return True


def record_assignment_outcome(order_id, rider_id, status, resolved_at=None):
    """Record Rejected/Expired/Accepted for a rider/order from a Flask route.

    Call this before clearing order.delivery_person_id in the accept/reject
    route. It intentionally does not commit; the route's transaction commits.
    """
    status = (status or "").strip().title()
    allowed = {RIDER_PENDING_RESPONSE, RIDER_REJECTED_RESPONSE,
               RIDER_EXPIRED_RESPONSE, RIDER_ACCEPTED_RESPONSE}
    if status not in allowed:
        raise ValueError(f"Unsupported assignment outcome: {status}")

    attempt = (
        _attempts_for_order(order_id)
        .filter(
            DeliveryAssignmentAttempt.rider_id == rider_id,
            DeliveryAssignmentAttempt.status == RIDER_PENDING_RESPONSE,
        )
        .order_by(DeliveryAssignmentAttempt.id.desc())
        .first()
    )

    now = resolved_at or datetime.utcnow()
    if attempt is None:
        # Fallback for assignments made before history rows were introduced.
        attempt = DeliveryAssignmentAttempt(
            order_id=order_id,
            rider_id=rider_id,
            status=status,
            assigned_at=now,
            resolved_at=now if status != RIDER_PENDING_RESPONSE else None,
        )
        db.session.add(attempt)
    else:
        attempt.status = status
        attempt.resolved_at = now if status != RIDER_PENDING_RESPONSE else None

    db.session.flush()
    from rider_earnings_service import outcome
    outcome(attempt, status)
    return attempt


# ==========================================================
# DISTANCE
# ==========================================================

def haversine(
    lat1,
    lon1,
    lat2,
    lon2
):
    """
    Returns distance between two GPS points in KM.
    """

    R = 6371.0

    lat1 = radians(float(lat1))
    lon1 = radians(float(lon1))

    lat2 = radians(float(lat2))
    lon2 = radians(float(lon2))

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = (
        sin(dlat / 2) ** 2
        + cos(lat1)
        * cos(lat2)
        * sin(dlon / 2) ** 2
    )

    c = 2 * atan2(
        sqrt(min(1, a)),
        sqrt(max(0, 1 - a))
    )

    return R * c


def calculate_distance_km(
    latitude_1,
    longitude_1,
    latitude_2,
    longitude_2
):
    return haversine(
        latitude_1,
        longitude_1,
        latitude_2,
        longitude_2
    )


# ==========================================================
# RIDER ACTIVE ORDER CHECK
# ==========================================================

def rider_has_active_order(
    rider_id,
    exclude_order_id=None
):
    """
    Returns any unresolved assignment or active delivery.
    """

    query = Order.query.filter(
        Order.delivery_person_id == rider_id,
        Order.status.in_(
            ACTIVE_RIDER_ORDER_STATUSES
        )
    )

    if exclude_order_id is not None:

        query = query.filter(
            Order.id != exclude_order_id
        )

    return query.first()


# ==========================================================
# GET ALL ACTIVE ORDERS FOR RIDER
# ==========================================================

def get_active_orders_for_rider(
    rider_id
):
    """
    Returns active orders for a rider.
    """

    return (
        Order.query
        .filter(
            Order.delivery_person_id == rider_id,
            Order.status.in_(
                ACTIVE_RIDER_ORDER_STATUSES
            )
        )
        .order_by(
            Order.id.asc()
        )
        .all()
    )


# ==========================================================
# FIND NEAREST RIDER EXCLUDING RIDERS
# ==========================================================


def _settings():
    return DeliverySettings.query.order_by(DeliverySettings.id).populate_existing().first()


def _fresh(rider):
    from rider_control_center import restricted
    from rider_bulk_safety import gps_fresh, strict_sessions
    now = datetime.utcnow()
    return bool(not restricted(rider) and rider.is_active and rider.is_online
                and gps_fresh(rider, now, HEARTBEAT_TIMEOUT_SECONDS)
                and (not strict_sessions() or (rider.session_hash and rider.session_expires and rider.session_expires > now)))


def _coords(lat, lng):
    try:
        return isfinite(float(lat)) and isfinite(float(lng)) and abs(float(lat)) <= 90 and abs(float(lng)) <= 180
    except (TypeError, ValueError):
        return False


def _eligible_order(order):
    return bool(order and order.status == READY_STATUS and order.delivery_person_id is None
                and (order.order_type or '').strip().lower() == 'delivery')


def _distance(order, rider):
    restaurant = order.restaurant
    if not restaurant or not _coords(restaurant.latitude, restaurant.longitude) or not _coords(rider.latitude, rider.longitude):
        return float('inf')
    return haversine(restaurant.latitude, restaurant.longitude, rider.latitude, rider.longitude)


def _radius(settings):
    return max(0, float(settings.rider_search_radius or 5))


def _batch_ok(order, active, settings, rider=None):
    from rider_route_sequence import guarded_plan as plan
    return bool(rider and plan(order, active, rider, settings))


def _candidate_groups(order, excluded=(), *, manual_retry=False, settings=None, include_idle=True, include_batch=True):
    """One snapshot per order instead of full rider scans and per-rider SQL queries.
    _assign still revalidates every condition under order->rider locks.
    """
    settings = settings or _settings()
    if not settings or not settings.auto_assign_enabled or not _eligible_order(order):
        return [], []
    excluded = set(excluded)
    attempts = _attempt_snapshot(order.id)
    now = datetime.utcnow()
    if not manual_retry:
        excluded |= {rid for rid, rows in attempts.items() if _blocked_history(rows, now)}
    riders = []
    for rider in _online_fresh_riders():
        if rider.id in excluded:
            continue
        distance = _distance(order, rider)
        if distance <= _radius(settings):
            riders.append((rider, distance))
    active = _active_by_rider([r for r, _ in riders])
    # The active-order query may have refreshed this very order after another
    # dispatcher won the race. Do not continue ranking/batching a lost offer.
    if not _eligible_order(order):
        return [], []
    idle, batch = [], []
    for rider, distance in riders:
        orders = active[rider.id]
        prior = len(attempts.get(rider.id, []))
        tie = (distance, rider.last_assignment or datetime.min, rider.id)
        if include_idle and not orders and rider.is_available:
            idle.append((prior, (), *tie, False, rider))
        if (include_batch and settings.smart_batch_enabled and settings.allow_multiple_orders
                and 1 <= len(orders) < min(3, int(settings.max_orders_per_rider or 1))
                and all(o.rider_response == 'Accepted' and o.status in BATCHABLE_RIDER_ORDER_STATUSES for o in orders)):
            from rider_route_sequence import guarded_plan as plan
            proposal = plan(order, orders, rider, settings)
            if not proposal:
                continue
            from smart_dispatch import same_customer
            priority = (not proposal['same_customer'], not proposal['on_route'], proposal['extra_minutes'], proposal['extra_km'])
            same = bool(settings.smart_same_customer and any(same_customer(o, order) for o in orders))
            batch.append((prior, priority, *tie, same, rider))
    # Preserve prior-attempt count, original smart priorities, distance, fairness and rider id.
    return (sorted(idle, key=lambda row: row[:-2]), sorted(batch, key=lambda row: row[:-2]))

def _candidates(order, excluded=(), batch=False, *, manual_retry=False):
    idle, batched = _candidate_groups(order, excluded, manual_retry=manual_retry,
                                       include_idle=not batch, include_batch=batch)
    return [row[-1] for row in (batched if batch else idle)]


def find_nearest_rider_excluding(order, excluded_rider_ids=None):
    return next(iter(_candidates(order, excluded_rider_ids or ())), None)


def find_nearest_rider(order):
    return find_nearest_rider_excluding(order)


def find_route_batch_rider(order, excluded_rider_ids=None):
    return next(iter(_candidates(order, excluded_rider_ids or (), batch=True)), None)


def find_available_riders():
    riders = [r for r in _online_fresh_riders() if r.is_available]
    active = _active_by_rider(riders)
    return [r for r in riders if not active[r.id]]


def _assign(order, rider, batch=False, *, manual_retry=False, manual_selection=False):
    if not order or not rider:
        return False
    oid, rid = order.id, rider.id
    try:
        # All coordinated API mutations must use the same order-then-rider lock order.
        order = Order.query.filter_by(id=oid).populate_existing().with_for_update().first()
        # A losing concurrent request must release the order lock immediately,
        # rather than locking an unrelated candidate rider or reading settings.
        if not _eligible_order(order) or not _retry_payment_ok(order):
            db.session.rollback(); return False
        rider = DeliveryPerson.query.filter_by(id=rid).populate_existing().with_for_update().first()
        settings = _settings()
        # An authorized employee may select a rider even when auto dispatch is off.
        # Manual selection does not override retry, GPS, payment, or capacity checks.
        if not settings or (not manual_selection and not settings.auto_assign_enabled) or not rider or not _fresh(rider):
            db.session.rollback(); return False
        _sync_legacy_terminal_outcome(order)
        if (not manual_retry and _terminal_attempt_for_rider(oid, rid)) or _distance(order, rider) > _radius(settings):
            db.session.rollback(); return False
        if manual_retry and _attempts_for_order(oid).filter_by(status=RIDER_PENDING_RESPONSE).first():
            db.session.rollback(); return False
        active = get_active_orders_for_rider(rid)
        from rider_route_sequence import guarded_plan as plan
        proposal = plan(order, active, rider, settings) if batch else None
        if (batch and not proposal) or (not batch and (active or not rider.is_available)):
            db.session.rollback(); return False
        if not _fresh(rider):
            db.session.rollback(); return False
        now = datetime.utcnow()
        order.delivery_person_id = rid
        order.delivery_boy_name = rider.name
        order.delivery_boy_phone = rider.phone
        order.status = ASSIGNMENT_PENDING_STATUS
        order.rider_response = RIDER_PENDING_RESPONSE
        order.assigned_at = now
        order.assignment_expires_at = now + timedelta(seconds=max(5, int(settings.rider_accept_timeout or ASSIGNMENT_TIMEOUT_SECONDS)))
        order.accepted_at = None
        order.rejected_at = None
        rider.is_available = False
        rider.last_assignment = now
        if not record_assignment_attempt(order, rider, now, manual_retry=manual_retry):
            db.session.rollback(); return False
        from rider_route_sequence import save_offer
        save_offer(rid, proposal['sequence'] if proposal else [
            {'order_id': oid, 'action': 'pickup'}, {'order_id': oid, 'action': 'deliver'}], offer_id=oid, proposal=proposal)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Assignment failed order=%s rider=%s', oid, rid)
        return False
    try:
        current_app.logger.warning('RIDER PUSH START: order=%s rider=%s', oid, rid)
        sent = send_new_order_notification(rider, order)
        if sent:
            current_app.logger.warning('RIDER PUSH SUCCESS: order=%s rider=%s', oid, rid)
        else:
            current_app.logger.error('RIDER PUSH FAILED: order=%s rider=%s', oid, rid)
    except Exception as exc:
        current_app.logger.error('RIDER PUSH EXCEPTION: order=%s rider=%s error=%s', oid, rid, type(exc).__name__)
    return True


def assign_delivery_to_order(order, rider, *, manual_selection=False):
    return _assign(order, rider, manual_selection=manual_selection)


def assign_batch_order_to_rider(order, rider):
    return _assign(order, rider, batch=True)


def _log_search(oid, source, result):
    # Independent transaction: never commit unrelated caller changes.
    from models import DispatchSearchCounter
    from sqlalchemy.dialects.postgresql import insert
    table = DispatchSearchCounter.__table__
    stmt = insert(table).values(order_id=oid, searches=1,
        no_candidates=int(result == 'No eligible riders'),
        admin_retries=int(source == 'admin'), last_result=result,
        last_search_at=datetime.utcnow())
    stmt = stmt.on_conflict_do_update(index_elements=[table.c.order_id], set_={
        'searches': table.c.searches + 1,
        'no_candidates': table.c.no_candidates + int(result == 'No eligible riders'),
        'admin_retries': table.c.admin_retries + int(source == 'admin'),
        'last_result': stmt.excluded.last_result,
        'last_search_at': stmt.excluded.last_search_at})
    try:
        with db.engine.begin() as conn:
            conn.execute(stmt)
    except Exception:
        current_app.logger.exception('Dispatch search counter failed order=%s', oid)


def _retry_payment_ok(order):
    return ((order.payment_type or '').strip().lower() != 'online'
            or (order.payment_status == 'Paid' and order.payment_verified))


def retry_diagnostics(order):
    """Current eligibility snapshot, not a historical search log."""
    if not _eligible_order(order):
        return 'Order is no longer Ready and unassigned.'
    if not _retry_payment_ok(order):
        return 'Online payment must be verified before retry.'
    settings = _settings()
    if not settings or not settings.auto_assign_enabled:
        return 'Auto dispatch is disabled.'
    restaurant = order.restaurant
    if not restaurant or not _coords(restaurant.latitude, restaurant.longitude):
        return 'Restaurant GPS coordinates are missing or invalid.'
    from collections import Counter
    reasons = Counter()
    for rider in DeliveryPerson.query.all():
        if not rider.is_active or not rider.is_online:
            reasons['offline/inactive'] += 1
        elif not _fresh(rider):
            reasons['stale heartbeat'] += 1
        elif not _coords(rider.latitude, rider.longitude):
            reasons['invalid GPS'] += 1
        elif _distance(order, rider) > _radius(settings):
            reasons['outside radius'] += 1
        else:
            active = get_active_orders_for_rider(rider.id)
            if (active or not rider.is_available) and not _batch_ok(order, active, settings, rider):
                reasons['busy/unavailable'] += 1
            elif _attempts_for_order(order.id).filter_by(rider_id=rider.id, status=RIDER_PENDING_RESPONSE).first():
                reasons['existing pending history'] += 1
            else:
                reasons['currently eligible'] += 1
    if not reasons:
        return 'No riders registered.'
    return 'Current rider check: ' + ', '.join(f'{n} {reason}' for reason, n in reasons.items()) + '.'


def auto_assign_order(order, source='auto', *, manual_retry=False):
    # Only the authenticated admin route opts into the override.
    manual_retry = bool(manual_retry and source == 'admin')
    if not _eligible_order(order):
        return False
    oid = order.id
    if not _retry_payment_ok(order):
        return False
    settings = _settings()
    if not settings or not settings.auto_assign_enabled:
        _log_search(oid, source, 'Auto dispatch disabled')
        return False
    idle, batched = _candidate_groups(order, settings=settings, manual_retry=manual_retry)
    if not _eligible_order(order):
        return False
    candidates = [(batch, row) for batch, rows in ((False, idle), (True, batched)) for row in rows]
    candidates.sort(key=lambda pair: (pair[1][0], not pair[1][-2],
                not pair[0] if settings.smart_batch_enabled else pair[0]))
    for batch, row in candidates:
        rider = row[-1]
        if _assign(order, rider, batch=batch, manual_retry=manual_retry):
            _log_search(oid, source, 'Offer created')
            return True
        # _assign rolls back on a lost race. Refresh the order before trying a
        # different rider. A successfully assigned order must not scan the rest
        # of the candidate list or overwrite the winner's search result.
        order = Order.query.filter_by(id=oid).populate_existing().first()
        if not _eligible_order(order) or not _retry_payment_ok(order):
            db.session.rollback()
            return False
    _log_search(oid, source, 'Candidates changed' if candidates else 'No eligible riders')
    return False


def _cleanup(rider_id=None):
    now = datetime.utcnow()
    from sqlalchemy import or_
    query = Order.query.filter(Order.status == ASSIGNMENT_PENDING_STATUS,
        or_(Order.delivery_person_id.is_(None), Order.assignment_expires_at.is_(None), Order.assignment_expires_at <= now))
    if rider_id is not None:
        query = query.filter_by(delivery_person_id=rider_id)
    ids = [row[0] for row in query.with_entities(Order.id).all()]
    count = 0
    for oid in ids:
        try:
            order = Order.query.filter_by(id=oid).populate_existing().with_for_update(skip_locked=True).first()
            if not order or order.status != ASSIGNMENT_PENDING_STATUS or (order.delivery_person_id is not None and (order.assignment_expires_at is not None and order.assignment_expires_at > now)):
                db.session.rollback(); continue
            rid = order.delivery_person_id
            rider = DeliveryPerson.query.filter_by(id=rid).populate_existing().with_for_update().first() if rid else None
            if rid:
                record_assignment_outcome(oid, rid, RIDER_EXPIRED_RESPONSE, now)
            else:
                order.rider_response = RIDER_EXPIRED_RESPONSE
                _sync_legacy_terminal_outcome(order)
            order.status = READY_STATUS
            order.rider_response = RIDER_EXPIRED_RESPONSE
            order.rejected_at = now
            order.delivery_person_id = None
            order.delivery_boy_name = None
            order.delivery_boy_phone = None
            order.assigned_at = None
            order.assignment_expires_at = None
            db.session.flush()
            if rider:
                rider.is_available = _fresh(rider) and not bool(rider_has_active_order(rid))
            db.session.commit()
            count += 1
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Expiry cleanup failed order=%s', oid)
    return count


def cleanup_all_expired_assignments():
    return _cleanup()


def cleanup_expired_assignments_for_rider(rider):
    if rider is None:
        return 0
    return _cleanup(getattr(rider, 'id', rider))


def assign_waiting_order_to_rider(rider):
    if not rider:
        return None
    cleanup_expired_assignments_for_rider(rider)
    db.session.refresh(rider)
    if not _fresh(rider) or not rider.is_available or rider_has_active_order(rider.id):
        return None
    for order in Order.query.filter_by(status=READY_STATUS, delivery_person_id=None).order_by(Order.created_at, Order.id).all():
        if _eligible_order(order) and auto_assign_order(order):
            if order.delivery_person_id == rider.id:
                return order
    return None


# Process-local cursor for the dedicated single-replica delivery worker.
_dispatch_cursor = None


def _waiting_priority(keys):
    """Prefer compatible batches within a bounded oldest-order window."""
    from rider_route_sequence import guarded_plan as plan
    settings = _settings()
    if not settings or not settings.smart_batch_enabled or not settings.allow_multiple_orders:
        return keys
    if not keys:
        return keys
    riders = []
    fresh = _online_fresh_riders()
    active_groups = _active_by_rider(fresh)
    for rider in fresh:
        active = active_groups[rider.id]
        if 1 <= len(active) < min(3, int(settings.max_orders_per_rider or 1)) and all(o.rider_response == 'Accepted' for o in active):
            riders.append((rider, active))
    ranked = []
    budget = 8
    for index, key in enumerate(keys[:8]):
        order = db.session.get(Order, key[1])
        if not _eligible_order(order) or not _retry_payment_ok(order): continue
        excluded = attempted_rider_ids_for_order(order.id)
        best = None
        for rider, active in sorted(riders, key=lambda pair: _distance(order, pair[0])):
            if budget <= 0: break
            if rider.id in excluded or _distance(order, rider) > _radius(settings): continue
            budget -= 1
            proposal = plan(order, active, rider, settings)
            if proposal:
                score = (not proposal['same_customer'], not proposal['on_route'], proposal['extra_minutes'], proposal['extra_km'], index)
                if best is None or score < best: best = score
        if best is not None: ranked.append((best, key))
    # Always process the oldest order first; never starve it for batching.
    preferred = [key for _, key in sorted(ranked) if key != keys[0]] if keys else []
    return keys[:1] + preferred + [key for key in keys[1:] if key not in preferred]


def dispatch_waiting_orders(limit=50):
    from sqlalchemy import func, and_, or_
    global _dispatch_cursor

    limit = max(1, int(limit))
    query = Order.query.filter(
        Order.status == READY_STATUS,
        Order.delivery_person_id.is_(None),
        func.lower(func.trim(Order.order_type)) == 'delivery',
    )
    page = query
    if _dispatch_cursor is not None:
        created_at, oid = _dispatch_cursor
        if created_at is None:
            page = page.filter(Order.created_at.is_(None), Order.id > oid)
        else:
            page = page.filter(or_(
                Order.created_at > created_at,
                and_(Order.created_at == created_at, Order.id > oid),
                Order.created_at.is_(None),
            ))

    def fetch(q):
        return q.with_entities(Order.created_at, Order.id).order_by(
            Order.created_at.asc().nullslast(), Order.id.asc()
        ).limit(limit).all()

    rows = fetch(page)
    if not rows and _dispatch_cursor is not None:
        _dispatch_cursor = None
        rows = fetch(query)
    # Capture scalar keys before assignment commits expire ORM objects.
    keys = [(created_at, oid) for created_at, oid in rows]
    db.session.rollback()
    assigned = 0
    try:
        ordered_keys = _waiting_priority(keys)
    except Exception:
        current_app.logger.exception("Waiting priority failed; using FIFO")
        ordered_keys = keys
    finally:
        db.session.rollback()
    for created_at, oid in ordered_keys:
        try:
            order = db.session.get(Order, oid)
            if order is not None and auto_assign_order(order):
                assigned += 1
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Dispatch scan failed order=%s', oid)
        finally:
            db.session.rollback()
    if keys:
        _dispatch_cursor = keys[-1]
    if len(keys) < limit:
        _dispatch_cursor = None
    current_app.logger.info(
        'Dispatch scan: scanned=%s assigned=%s first_id=%s last_id=%s next=%s',
        len(keys), assigned, keys[0][1] if keys else None,
        keys[-1][1] if keys else None,
        'oldest' if _dispatch_cursor is None else 'continue',
    )
    return assigned
