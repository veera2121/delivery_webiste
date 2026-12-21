import hashlib
import hmac
from rider_bulk_safety import strict_sessions
import secrets
import os
from datetime import datetime, timedelta
from flask import Blueprint, request, session, abort, jsonify, render_template, redirect, url_for, g, current_app
from models import db, DeliveryPerson, Order, RiderControlEvent, Restaurant, DeliveryLocationSettings
from firebase_admin import messaging

bp = Blueprint('rider_control', __name__)

def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()

def notify(token, title, body, kind, event_id=None, rider_id=None):
    if not token:
        return False
    data = {'type': kind, 'title': title, 'body': body}
    if event_id is not None: data['event_id'] = str(event_id)
    if rider_id is not None: data['rider_id'] = str(rider_id)
    try:
        messaging.send(messaging.Message(token=token, data=data,
            android=messaging.AndroidConfig(priority='high')))
        return True
    except Exception as exc:
        current_app.logger.warning('Rider notice failed: %s', type(exc).__name__)
        return False

def restricted(rider):
    return rider.control_status == 'blocked' or (rider.control_status == 'suspended' and (not rider.suspended_until or rider.suspended_until > datetime.utcnow()))

def issue_session(rider, data):
    rider = DeliveryPerson.query.filter_by(id=rider.id).populate_existing().with_for_update().one()
    if not rider.is_active:
        db.session.rollback()
        return None, (jsonify(success=False, code='ACCOUNT_DISABLED', message='Your delivery partner account is inactive.'), 403)
    device = data.get('device_id')
    if not isinstance(device,str) or not 8 <= len(device) <= 128:
        if strict_sessions() or restricted(rider):
            db.session.rollback()
            return None, (jsonify(success=False, code='UPDATE_REQUIRED', message='Update your delivery app'), 426)
        db.session.rollback()
        return {}, None
    # Password verification occurs in the rider login route before this function.
    # Serialize handover with dispatch and rider actions. Require explicit
    # confirmation for a device switch with a live session OR unresolved orders,
    # even if the previous session has expired. Do not strand accepted orders.
    previous_device = rider.session_device
    device_changed = previous_device != device
    from dispatch_service import rider_has_active_order
    has_active_delivery = bool(rider_has_active_order(rider.id))
    valid_session = bool(rider.session_hash and rider.session_expires
                         and rider.session_expires > datetime.utcnow())
    if (device_changed
            and (valid_session or (previous_device and has_active_delivery))
            and data.get('replace_session') is not True):
        db.session.rollback()
        return None, (jsonify(success=False, code='DEVICE_CONFLICT',
            message='Confirm this device to continue. Existing deliveries will be preserved.'), 409)
    # A confirmed handover rotates the bearer token and preserves order ownership.
    # Fresh GPS and an explicit online request are required for further offers.
    old = rider.fcm_token if device_changed else None
    token = secrets.token_urlsafe(48)
    rider.session_hash = digest(token)
    rider.session_device = device
    rider.session_expires = datetime.utcnow() + timedelta(days=30)
    if device_changed:
        rider.fcm_token = None
        rider.last_seen = None
    if device_changed or not has_active_delivery:
        rider.is_online = rider.is_available = False
    elif has_active_delivery:
        rider.is_available = False
    db.session.commit()
    if old:
        notify(old,'Signed out','Your account signed in on another device.','rider_force_logout')
    return {'session_token': token, **account_state(rider)}, None
def authenticated_rider(allow_web=False):
    auth = request.headers.get('Authorization', '')
    if auth:
        if not auth.startswith('Bearer ') or not 1 <= len(auth[7:]) <= 512:
            return None
        rider = DeliveryPerson.query.filter_by(session_hash=digest(auth[7:])).first()
        return rider if rider and rider.session_expires and rider.session_expires > datetime.utcnow() else None
    if allow_web and session.get('delivery_logged_in') and session.get('delivery_person_id'):
        return db.session.get(DeliveryPerson, session['delivery_person_id'])
    return None


def locked_session_matches(rider, *, allow_restricted=False, allow_web=False, require_token=False):
    """Recheck authorization after acquiring rider row lock; guard alone is not enough."""
    if not rider or (not allow_restricted and (not rider.is_active or restricted(rider))):
        return False
    auth = request.headers.get('Authorization', '')
    if auth:
        return bool(auth.startswith('Bearer ') and 1 <= len(auth[7:]) <= 512
                    and rider.session_hash and rider.session_expires
                    and rider.session_expires > datetime.utcnow()
                    and hmac.compare_digest(rider.session_hash, digest(auth[7:])))
    if require_token:
        return False
    if allow_web and session.get('delivery_logged_in'):
        return str(session.get('delivery_person_id')) == str(rider.id) and not restricted(rider)
    # Explicit temporary compatibility mode for old app versions only.
    return not strict_sessions()


@bp.before_app_request
def guard():
    path = request.path
    if not path.startswith('/api/delivery/'):
        return
    if path.startswith('/api/delivery/auth/') or path in (
        '/api/delivery/application', '/api/delivery/application-status',
        '/api/delivery/application/send-otp', '/api/delivery/application/verify-otp',
        '/api/delivery/surge-status'
    ):
        return
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify(success=False, message='Invalid request'), 400
    rid = data.get('rider_id', request.args.get('rider_id'))
    auth = request.headers.get('Authorization', '')
    rider = None
    if auth.startswith('Bearer '):
        rider = authenticated_rider()
        if not rider:
            return jsonify(success=False, code='SESSION_REVOKED'), 401
        if any(v is not None and str(v) != str(rider.id) for v in (data.get('rider_id'), request.args.get('rider_id'))):
            return jsonify(success=False, code='SESSION_MISMATCH'), 403
        g.control_rider = rider
    elif strict_sessions() or auth:
        return jsonify(success=False, code='SESSION_REQUIRED'), 401
    elif rid is not None:
        try:
            rider = db.session.get(DeliveryPerson, int(rid))
        except (ValueError, TypeError):
            return jsonify(success=False, message='Invalid rider'), 400
    if rider and not rider.is_active:
        return jsonify(success=False, code='ACCOUNT_DISABLED', message='Your delivery partner account is inactive.'), 403
    if rider and restricted(rider):
        allowed = {
            ('GET', '/api/delivery/control/status'),
            ('POST', '/api/delivery/rider/fcm-token'),
            ('GET', '/api/delivery/settlement'),
            ('GET', '/api/delivery/settlement/history'),
        }
        if getattr(g, 'control_rider', None) is not None and (request.method, path) in allowed:
            return
        return jsonify(success=False, code='ACCOUNT_RESTRICTED',
                       message=rider.control_reason or 'Account restricted',
                       **account_state(rider)), 403


def account_state(rider):
    blocked = restricted(rider)
    effective = rider.control_status if blocked else 'active'
    reason = rider.control_reason if blocked else None
    return dict(
        status=effective, control_status=effective,
        reason=reason, control_reason=reason, is_restricted=blocked,
        suspended_until=rider.suspended_until.isoformat()+'Z' if blocked and rider.suspended_until else None,
        is_online=bool(rider.is_online and not blocked),
        is_available=bool(rider.is_available and not blocked),
        permissions=dict(can_go_online=not blocked, can_accept_orders=not blocked,
                         can_view_order_history=not blocked, can_view_profile=True,
                         can_view_notifications=True, can_view_settlements=True,
                         can_contact_support=True))


@bp.get('/api/delivery/control/status')
def status():
    rider = getattr(g, 'control_rider', None)
    if not rider:
        return jsonify(success=False, code='SESSION_REQUIRED'), 401
    events = RiderControlEvent.query.filter_by(rider_id=rider.id).order_by(RiderControlEvent.id.desc()).limit(100).all()
    return jsonify(success=True, rider_id=rider.id, rider_name=rider.name or '',
                   **account_state(rider),
                   notices=[dict(id=e.id, title=e.title, body=e.body, kind=e.kind,
                                 created_at=e.created_at.isoformat()+'Z') for e in events])

def rider_location(r):
    restaurant = r.restaurant
    if restaurant:
        settings = restaurant.delivery_location_settings
        return (settings.location if settings else restaurant.location or '').strip() or '__unassigned__'
    return '__unassigned__'

@bp.route('/admin/rider-control',methods=['GET','POST'])
def admin():
    if not session.get('admin_logged_in'): abort(403)
    if request.method == 'POST':
        action=request.form.get('action'); title=request.form.get('title','').strip()[:120]; body=request.form.get('body','').strip()[:1000]
        target=request.form.get('rider_id',''); audience=request.form.get('audience','all')
        location=request.form.get('location','all')
        mode=request.form.get('recipient_mode','selected' if target else 'bulk')
        if not body or action not in ('offer','surge','announcement','warning','blocked','suspended','unblock','logout'): abort(400)
        if mode not in ('selected','bulk') or audience not in ('all','online','offline'): abort(400)
        try:
            selected={int(x) for x in request.form.getlist('rider_ids') if x}
            if target: selected.add(int(target))
            hours=int(request.form.get('hours','24'))
        except (ValueError,TypeError): abort(400)
        if not 1 <= hours <= 720: abort(400)
        if mode=='selected' and not selected: abort(400)
        if action in ('warning','blocked','suspended','unblock','logout') and (mode!='selected' or len(selected)!=1): abort(400)
        candidates=DeliveryPerson.query.order_by(DeliveryPerson.id).all()
        ids=[r.id for r in candidates if (mode!='selected' or r.id in selected)
             and (location=='all' or rider_location(r)==location)
             and (audience=='all' or bool(r.is_online)==(audience=='online'))]
        if not ids or (mode=='selected' and set(ids)!=selected):
            return 'Recipient selection changed or is empty. Refresh and select again.',400
        for rid in ids:
            r=DeliveryPerson.query.filter_by(id=rid).populate_existing().with_for_update().one()
            token=r.fcm_token
            if action in ('blocked','suspended','logout'):
                # Do not strand a customer order. Retry after active work is resolved.
                outstanding = Order.query.filter(Order.delivery_person_id==rid, Order.status.in_(['Assignment Pending','Accepted','Out for Delivery','Picked Up','Started'])).first()
                if outstanding:
                    message = f'Cannot {action} rider {r.name} (#{rid}). Outstanding order: {outstanding.order_id}. Status: {outstanding.status}. Resolve this order first.'
                    db.session.rollback()
                    return current_app.response_class(message, status=409, mimetype='text/plain')
                r.is_online=r.is_available=False
                if action=='logout':
                    r.session_hash=r.session_device=r.session_expires=r.fcm_token=None
                else:
                    r.control_status=action; r.control_reason=body
                    r.suspended_until=datetime.utcnow()+timedelta(hours=hours) if action=='suspended' else None
            elif action=='unblock':
                r.control_status='active'; r.control_reason=None; r.suspended_until=None
            kind='rider_'+('force_logout' if action=='logout' else 'unblocked' if action=='unblock' else action)
            event=RiderControlEvent(rider_id=rid,kind=kind,title=title or action.title(),body=body,actor=str(session.get('admin_id') or session.get('admin_username') or 'admin'))
            db.session.add(event); db.session.commit()
            event.sent=notify(token,event.title,body,kind,event.id,rid); db.session.commit()
        return redirect(url_for('rider_control.admin'))
    riders=DeliveryPerson.query.order_by(DeliveryPerson.id).all()
    locations=sorted({rider_location(r) for r in riders} | {x.location for x in DeliveryLocationSettings.query.all()})
    return render_template('admin_rider_control.html',riders=riders,locations=locations,rider_locations={r.id:rider_location(r) for r in riders},events=RiderControlEvent.query.order_by(RiderControlEvent.id.desc()).limit(100).all())
