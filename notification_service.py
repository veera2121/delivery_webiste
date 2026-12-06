"""RucHiGo FCM notifications. Existing public function signatures retained."""
import logging
import math
from datetime import datetime, timedelta, timezone
from firebase_admin import messaging

logger = logging.getLogger(__name__)


def _utc(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _send(title, body, target_type, target_value, data, android=None):
    if target_type not in ('topic', 'token') or not target_value:
        logger.warning('FCM skipped: missing or unsupported target')
        return None
    try:
        payload = {str(k): str(v) for k, v in (data or {}).items()}
        # Keep existing data-only contract; supply text if not already present.
        payload.setdefault('title', str(title or ''))
        payload.setdefault('body', str(body or ''))
        kwargs = {'data': payload, target_type: target_value}
        if android is not None:
            kwargs['android'] = android
        response = messaging.send(messaging.Message(**kwargs))
        logger.info('FCM accepted: target_type=%s type=%s', target_type, payload.get('type', 'generic'))
        return response
    except messaging.UnregisteredError:
        # Do not mutate rider records here: token registration can race with send.
        logger.warning('FCM registration expired; device must register again')
    except Exception as exc:
        # Avoid logging tokens, addresses, phone numbers or raw payloads.
        logger.warning('FCM send failed: %s', type(exc).__name__)
    return None


def send_push_notification(title, body, target_type='topic', target_value='all_users', data=None):
    return _send(title, body, target_type, target_value, data)


def send_new_order_notification(rider, order):
    try:
        token = getattr(rider, 'fcm_token', None)
        if not token or order is None:
            return False
        if (order.delivery_person_id != rider.id or
                order.status != 'Assignment Pending' or
                order.rider_response != 'Pending'):
            return False
        expiry = getattr(order, 'assignment_expires_at', None)
        if expiry is None:
            logger.warning('FCM order offer skipped: missing expiry')
            return False
        expiry = _utc(expiry)
        remaining = math.floor((expiry - datetime.now(timezone.utc)).total_seconds())
        if remaining <= 0:
            return False
        restaurant = getattr(order, 'restaurant', None)
        charge = getattr(order, 'delivery_charge', None)
        charge = 0 if charge is None else charge
        from rider_earnings_service import payload
        import json
        earnings = payload(order)
        earning = earnings['rider_earning']
        assigned = getattr(order, 'assigned_at', None)
        from dispatch_service import current_assignment_attempt
        attempt = current_assignment_attempt(order)
        if not attempt or attempt.status != 'Pending':
            return False
        data = {
            'assignment_attempt_id': str(attempt.id),
            'type': 'new_order',
            'order_id': str(order.id),
            'order_number': str(order.order_id or ''),
            'customer_name': str(order.customer_name or ''),
            'customer_phone': str(order.phone or ''),
            'restaurant_name': str(getattr(restaurant, 'name', '') or ''),
            'total': str(order.final_total or 0),
            'payment_type': str(order.payment_type or 'COD'),
            'payment_status': str(getattr(order, 'payment_status', '') or ''),
            'payment_source': str(getattr(order, 'payment_source', '') or ''),
            'payment_verified': str(bool(getattr(order, 'payment_verified', False))).lower(),
            'address': str(order.address or ''),
            'distance': str(order.distance_km or 0),
            'delivery_charge': str(charge),
            'rider_earning': str(earning),
            'earning_breakdown': json.dumps(earnings['earning_breakdown']),
            'pickup_distance_km': str(earnings['pickup_distance_km'] or 0),
            'assignment_expires_at': expiry.isoformat().replace('+00:00', 'Z'),
            'assigned_at': _utc(assigned).isoformat().replace('+00:00', 'Z') if assigned else '',
            'rider_id': str(rider.id),
        }
        android = messaging.AndroidConfig(priority='high', ttl=timedelta(seconds=min(remaining, 2419200)))
        return bool(_send('New Delivery Order',
                          f'Order #{order.order_id} | Earn ₹{earning} | {order.distance_km or 0} km',
                          'token', token, data, android))
    except Exception as exc:
        logger.warning('Delivery notification failed: %s', type(exc).__name__)
        return False
