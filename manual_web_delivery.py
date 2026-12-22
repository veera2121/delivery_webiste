"""Temporary employee-selected web delivery. Native dispatch remains independent."""
import hmac
import os
import secrets
from datetime import datetime

from flask import current_app, session
from models import db, Order, DeliveryPerson, DeliverySettings, DeliveryAssignmentAttempt

WAITING = 'web_manual_waiting'
CONFIRMED = 'web_manual_confirmed'


def enabled():
    return os.getenv('RUC_WEB_MANUAL_DELIVERY', '0') == '1'


def csrf_token():
    value = session.get('web_manual_csrf')
    if not isinstance(value, str) or not value:
        value = secrets.token_urlsafe(32)
        session['web_manual_csrf'] = value
    return value


def csrf_valid(value):
    saved = session.get('web_manual_csrf')
    return isinstance(value, str) and isinstance(saved, str) and bool(saved) and hmac.compare_digest(value, saved)


def web_rider_id():
    if not session.get('delivery_logged_in'):
        return None
    try:
        return int(session.get('delivery_person_id'))
    except (ValueError, TypeError):
        return None


def account_allowed(rider):
    from rider_control_center import restricted
    return bool(rider and rider.is_active and not restricted(rider))


def web_order(order):
    """Persistent explicit marker, separate from native pickup QR states."""
    return bool(order and order.pickup_status in (WAITING, CONFIRMED))


def owns_web_order(order, rider):
    return bool(enabled() and account_allowed(rider) and web_rider_id() == rider.id
                and web_order(order) and order.delivery_person_id == rider.id
                and order.rider_response == 'Accepted')


def payment_ok(order):
    from dispatch_service import _retry_payment_ok
    return (not getattr(order, 'payment_review_required', False)
            and _retry_payment_ok(order)
            and (order.payment_status != 'Paid' or bool(order.payment_verified)))


def _fail(message):
    db.session.rollback()
    return False, message


def direct_assign(order_id, rider_id, scoped_order_query, expected_status=None):
    """Caller must authenticate employee and supply their permission-scoped order query."""
    from rider_earnings_service import quote, outcome
    from dispatch_service import _sync_legacy_terminal_outcome
    if not enabled():
        return _fail('Manual website delivery is disabled.')
    try:
        # Order first, rider second. Recheck location permission under the order lock.
        order = scoped_order_query.populate_existing().with_for_update(of=Order).first()
        if not order or order.id != order_id:
            return _fail('Order not found or access denied.')
        if expected_status and order.status.lower() != expected_status.strip().lower():
            return _fail('Order status changed. Refresh and try again.')
        settings = DeliverySettings.query.order_by(DeliverySettings.id).populate_existing().first()
        if not settings or settings.auto_assign_enabled:
            return _fail('Disable Automatic dispatch before assigning website deliveries.')
        if order.status != 'Ready' or order.delivery_person_id is not None or (order.order_type or '').strip().lower() != 'delivery':
            return _fail('Order must be Ready, unassigned and a delivery order.')
        if not payment_ok(order):
            return _fail('Order payment is not verified or requires review.')
        if order.pickup_status not in (None, '', 'waiting'):
            return _fail('Existing pickup verification must be reviewed before assignment.')
        rider = DeliveryPerson.query.filter_by(id=rider_id).populate_existing().with_for_update().first()
        if not account_allowed(rider):
            return _fail('Select an active, unrestricted rider account.')
        _sync_legacy_terminal_outcome(order)
        if DeliveryAssignmentAttempt.query.filter_by(order_id=order.id, status='Pending').first():
            return _fail('A pending rider offer still exists. Wait for expiry or contact support.')
        now = datetime.utcnow()
        # Website selection is not a timed native offer. No GPS, distance, session,
        # availability, past rejection or rider capacity restriction is applied.
        attempt = DeliveryAssignmentAttempt(order_id=order.id, rider_id=rider.id,
                    status='Accepted', assigned_at=now, expires_at=None, resolved_at=now)
        db.session.add(attempt)
        db.session.flush()
        # No verified rider-to-restaurant distance: no pickup-distance supplement.
        quote(order, rider, attempt, 0.0, now)
        db.session.flush()
        outcome(attempt, 'Accepted')
        order.delivery_person_id = rider.id
        order.delivery_boy_name = rider.name
        order.delivery_boy_phone = rider.phone
        order.status = 'Assigned'
        order.rider_response = 'Accepted'
        order.assigned_at = order.accepted_at = now
        order.assignment_expires_at = None
        order.rejected_at = None
        order.pickup_status = WAITING
        rider.is_available = False
        db.session.commit()
        current_app.logger.info('Manual website assignment order=%s rider=%s', order_id, rider_id)
        return True, 'Delivery partner assigned.'
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Manual website assignment failed order=%s rider=%s', order_id, rider_id)
        return False, 'Unable to assign order. Check earning settings or server logs.'


def locked_web_order(order_id):
    rider_id = web_rider_id()
    if not enabled() or rider_id is None:
        return None, None
    order = Order.query.filter_by(id=order_id).populate_existing().with_for_update().first()
    rider = DeliveryPerson.query.filter_by(id=rider_id).populate_existing().with_for_update().first()
    if not owns_web_order(order, rider):
        db.session.rollback()
        return None, None
    return order, rider


def start(order_id, pickup_confirmed):
    """Rider explicitly confirms physical handover; not a restaurant QR scan."""
    try:
        order, rider = locked_web_order(order_id)
        if not order:
            return _fail('Order not assigned to your website account.'), None
        if order.status == 'Started' and order.pickup_status == CONFIRMED:
            db.session.rollback()
            return (True, 'Delivery already started.'), None
        if order.status != 'Assigned' or order.pickup_status != WAITING:
            return _fail('Order cannot be started in its current state.'), None
        if not pickup_confirmed or not payment_ok(order):
            return _fail('Confirm physical pickup and verified order payment.'), None
        now = datetime.utcnow()
        order.pickup_status = CONFIRMED
        order.pickup_verified_at = now  # Manual rider confirmation time, not QR/restaurant verification.
        order.status = 'Started'
        if not order.otp:
            order.otp = str(secrets.randbelow(900000) + 100000)
        rider_id = rider.id
        db.session.commit()
        return (True, 'Delivery started.'), rider_id
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Manual website start failed order=%s', order_id)
        return (False, 'Unable to start delivery.'), None


def not_available(order_id, reason):
    try:
        order, rider = locked_web_order(order_id)
        if not order or order.status != 'Started' or order.pickup_status != CONFIRMED:
            return _fail('Only your started website delivery can be marked unavailable.')
        reason = (reason or '').strip()
        if not reason or len(reason) > 300:
            return _fail('Enter a reason (1 to 300 characters).')
        order.status = 'Customer Not Available'
        order.not_delivered_reason = reason
        order.not_delivered_time = datetime.utcnow()
        order.delivery_attempts = (order.delivery_attempts or 0) + 1
        # Retain the accepted earning for staff review; never finalize payment on failure.
        from dispatch_service import _fresh, rider_has_active_order
        rider.is_available = bool(_fresh(rider) and not rider_has_active_order(rider.id, exclude_order_id=order.id))
        db.session.commit()
        return True, 'Marked Customer Not Available. Contact staff for follow-up.'
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Manual website unavailable action failed order=%s', order_id)
        return False, 'Unable to update order.'
