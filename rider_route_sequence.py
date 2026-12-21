"""Persist offered route; expose only accepted, outstanding stops to authenticated rider."""
from flask import Blueprint, g, jsonify
from sqlalchemy import text
from models import db, DeliveryPerson, Order
import json

bp = Blueprint('rider_route_sequence', __name__)


def state(rider_id):
    row=db.session.execute(text('SELECT stops, pending FROM rider_route_sequence WHERE rider_id=:rid'), {'rid':rider_id}).first()
    return (row[0], row[1]) if row else ([], None)


def deadlines(rider_id):
    saved,_=state(rider_id)
    return {s['order_id']:s['deadline_epoch'] for s in saved if s['action']=='deliver' and 'deadline_epoch' in s}


def guarded_plan(order, active, rider, settings):
    from smart_dispatch import plan
    from time import time
    return plan(order,active,rider,settings,deadlines(rider.id),time())


def save_offer(rider_id, sequence, offer_id=None, proposal=None):
    from time import time
    sequence=[dict(stop) for stop in sequence]
    pending={'order_id':offer_id,'sequence':sequence,'proposal':proposal,'quoted_at':time()}
    db.session.execute(text('''INSERT INTO rider_route_sequence (rider_id, stops, pending)
        VALUES (:rid, '[]'::jsonb, CAST(:pending AS jsonb)) ON CONFLICT (rider_id)
        DO UPDATE SET pending=EXCLUDED.pending'''), {'rid':rider_id,'pending':json.dumps(pending)})


def accept_offer(order, rider, settings):
    from time import time
    from smart_dispatch import matrix, coords
    saved,pending=state(rider.id)
    if not pending or pending['order_id']!=order.id:
        # Legacy/manual single offers must remain deliverable. Never bypass batch checks.
        if Order.query.filter(Order.delivery_person_id==rider.id,Order.id!=order.id,Order.status.in_(['Out for Delivery','Picked Up','Started'])).first():
            return False
        return True
    proposal=pending.get('proposal')
    now=time()
    if proposal and not settings: return False
    if proposal:
        # Recheck current positions and deadlines before committing a batch.
        active=Order.query.filter(Order.delivery_person_id==rider.id,Order.id!=order.id,Order.status.in_(['Out for Delivery','Picked Up','Started'])).all()
        proposal=guarded_plan(order,active,rider,settings)
        if not proposal: return False
        sequence=proposal['sequence']; arrivals=proposal['arrival_seconds']
    else:
        sequence=pending['sequence']; arrivals={}
        result=matrix([coords(rider),coords(order.restaurant),coords(order)])
        if result and settings:
            _,t=result
            arrivals[order.id]=t[0][1]+settings.smart_stop_min*60+t[1][2]
    old=deadlines(rider.id)
    for stop in sequence:
        oid=stop['order_id']
        if stop['action']=='deliver':
            if oid in old and oid!=order.id: stop['deadline_epoch']=old[oid]
            elif oid in arrivals: stop['deadline_epoch']=now+arrivals[oid]+settings.smart_delay_min*60
    db.session.execute(text('UPDATE rider_route_sequence SET stops=CAST(:stops AS jsonb), pending=NULL WHERE rider_id=:rid'), {'rid':rider.id,'stops':json.dumps(sequence)})
    return True


def outstanding(orders, saved):
    needed = {}
    for o in orders:
        if o.rider_response != 'Accepted' or o.status not in ('Out for Delivery','Picked Up','Started'):
            continue
        from smart_dispatch import picked_up
        picked = picked_up(o)
        needed[o.id] = ['deliver'] if picked else ['pickup','deliver']
    result = []
    for stop in saved:
        oid, action = stop['order_id'], stop['action']
        if needed.get(oid) and needed[oid][0] == action:
            result.append(stop)
            needed[oid].pop(0)
    missing = any(needed.values())
    for oid, actions in needed.items():
        result.extend({'order_id': oid, 'action': action} for action in actions)
    return result, missing


@bp.get('/api/delivery/route-sequence')
def route_sequence():
    rider = getattr(g, 'control_rider', None)
    if rider is None:
        return jsonify(success=False, code='SESSION_REQUIRED'), 401
    orders = Order.query.filter(Order.delivery_person_id == rider.id, Order.rider_response == 'Accepted', Order.status.in_(['Out for Delivery','Picked Up','Started'])).order_by(Order.id).all()
    saved = db.session.execute(text('SELECT stops FROM rider_route_sequence WHERE rider_id=:rid'), {'rid': rider.id}).scalar() or []
    stops, missing = outstanding(orders, saved)
    return jsonify(success=True, sequence=[{k:v for k,v in stop.items() if k != 'offer_metrics'} for stop in stops], fallback=missing, advisory=True)


@bp.get('/api/delivery/route-offer/<int:order_id>')
def route_offer(order_id):
    rider = getattr(g, 'control_rider', None)
    if rider is None:
        return jsonify(success=False, code='SESSION_REQUIRED'), 401
    from datetime import datetime
    order = Order.query.filter_by(id=order_id, delivery_person_id=rider.id, status='Assignment Pending').first()
    if not order or not order.assignment_expires_at or order.assignment_expires_at <= datetime.utcnow():
        return jsonify(success=False, code='OFFER_UNAVAILABLE'), 404
    from dispatch_service import current_assignment_attempt
    attempt = current_assignment_attempt(order)
    if not attempt:
        return jsonify(success=False, code='OFFER_UNAVAILABLE'), 404
    _, pending = state(rider.id)
    proposal = pending.get('proposal') if pending and pending['order_id']==order_id else None
    metrics = {k:proposal[k] for k in ('extra_km','extra_minutes','same_customer','on_route')} if proposal else None
    earnings = db.session.execute(text('SELECT amount_paise FROM order_rider_earnings WHERE attempt_id=:aid AND rider_id=:rid AND order_id=:oid'), {'aid':attempt.id,'rid':rider.id,'oid':order_id}).scalar()
    return jsonify(success=True, order_id=order_id, attempt_id=attempt.id, metrics=metrics, earnings_paise=earnings)



def optimize_remaining(rider, orders, saved, settings, now):
    """Return filtered safe sequence; never create or extend existing deadlines."""
    from smart_dispatch import coords, matrix, best_route
    fallback, _ = outstanding(orders, saved)
    if not fallback or not settings:
        return fallback
    old = {s['order_id']: s['deadline_epoch'] for s in saved
           if s['action'] == 'deliver' and 'deadline_epoch' in s}
    by_id = {o.id: o for o in orders}
    points = [coords(rider)]
    stops = []
    for stop in fallback:
        oid, action = stop['order_id'], stop['action']
        o = by_id[oid]
        points.append(coords(o.restaurant if action == 'pickup' else o))
        stops.append((len(points)-1, oid, action == 'pickup'))
    if len(points) > 7 or any(p is None for p in points):
        return fallback
    result = matrix(points)
    if result is None:
        return fallback
    d, t = result
    limits = {oid: deadline-now for oid, deadline in old.items()}
    route = best_route(stops, d, t, settings.smart_stop_min*60, limits)
    if route is None:
        return fallback
    lookup = {(s['order_id'], s['action']): s for s in fallback}
    return [dict(lookup[oid, 'pickup' if pickup else 'deliver'])
            for _, oid, pickup in route[3]]


def reconcile_routes():
    """Worker-only reconciliation, one short transaction per rider.

    Lock rider before reading state, as assignment mutations serialize on rider.
    Do not lock orders here (assignment takes order then rider).
    """
    from datetime import datetime
    from time import time
    from flask import current_app
    from dispatch_service import _settings, _fresh
    ids = db.session.execute(text("""
        SELECT s.rider_id FROM rider_route_sequence s
        WHERE s.stops <> '[]'::jsonb OR s.pending IS NOT NULL
           OR EXISTS (SELECT 1 FROM "order" o WHERE o.delivery_person_id = s.rider_id
                         AND o.status IN ('Out for Delivery', 'Picked Up', 'Started'))
        ORDER BY s.rider_id
        """)).scalars().all()
    db.session.rollback()
    changed = 0
    for rid in ids:
        try:
            rider = DeliveryPerson.query.filter_by(id=rid).populate_existing().with_for_update(skip_locked=True).first()
            if rider is None:
                db.session.rollback(); continue
            saved, pending = state(rid)
            orders = Order.query.filter(Order.delivery_person_id == rid, Order.status.in_(
                ['Assignment Pending','Out for Delivery','Picked Up','Started'])).order_by(Order.id).all()
            filtered, missing = outstanding(orders, saved)
            pending_valid = pending and any(o.id == pending.get('order_id') and o.status == 'Assignment Pending'
                and o.assignment_expires_at and o.assignment_expires_at > datetime.utcnow() for o in orders)
            new_pending = pending if pending_valid else None
            new_stops = filtered
            if filtered != saved and filtered and _fresh(rider):
                new_stops = optimize_remaining(rider, orders, saved, _settings(), time())
            if new_stops != saved or new_pending != pending:
                db.session.execute(text('UPDATE rider_route_sequence SET stops=CAST(:stops AS jsonb), pending=CAST(:pending AS jsonb) WHERE rider_id=:rid'),
                    {'rid':rid, 'stops':json.dumps(new_stops), 'pending':json.dumps(new_pending) if new_pending is not None else None})
                db.session.commit(); changed += 1
            else:
                db.session.rollback()
        except Exception:
            db.session.rollback()
            current_app.logger.exception('Route reconciliation failed rider=%s', rid)
    return changed
