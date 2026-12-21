from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from models import db, RiderEarningSettings, OrderRiderEarning

DEFAULT = dict(slabs=[[2,30],[3,40],[5,50],[7,65],[10,85]], extra=10, cap=40, pickup_km=2, pickup_pay=10, rules=[dict(name='Rain',amount=15,enabled=False),dict(name='Night',amount=10,enabled=False,start='22:00',end='06:00'),dict(name='Lunch',amount=10,enabled=False,start='12:00',end='15:00'),dict(name='Dinner',amount=15,enabled=False,start='19:00',end='22:00'),dict(name='High demand',amount=20,enabled=False)])
def money(x):
    return int((Decimal(str(x))*100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
def validate(c):
    def num(x, maxval=100000):
        d=Decimal(str(x))
        if not d.is_finite() or not 0<=d<=maxval: raise ValueError('Invalid nonnegative number')
        return float(d)
    slabs=[[num(k,1000),num(v)] for k,v in c['slabs']]
    if not slabs or len(slabs)>50 or any(k<=0 or (i and k<=slabs[i-1][0]) for i,(k,v) in enumerate(slabs)): raise ValueError('Slabs must increase strictly')
    out=dict(slabs=slabs, **{k:num(c[k]) for k in ('extra','cap','pickup_km','pickup_pay')},rules=[])
    if len(c['rules'])>30: raise ValueError('Too many rules')
    for r in c['rules']:
        rule=dict(name=str(r['name'])[:80],amount=num(r['amount']),enabled=r.get('enabled') is True)
        if r.get('start') or r.get('end'):
            for k in ('start','end'): rule[k]=datetime.strptime(r[k],'%H:%M').strftime('%H:%M')
            if rule['start']==rule['end']: raise ValueError('Equal schedule times')
        out['rules'].append(rule)
    return out

def calculate(c, distance, pickup, now):
    d=Decimal(str(distance)); p=Decimal(str(pickup))
    if not d.is_finite() or not p.is_finite() or min(d,p)<0: raise ValueError('Invalid distance')
    slabs=c['slabs']; last=slabs[-1]
    base=money(next((v for k,v in slabs if d<=Decimal(str(k))),last[1]))+money(max(Decimal(0),d-Decimal(str(last[0])))*Decimal(str(c['extra'])))
    local=now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).strftime('%H:%M')
    remaining=money(c['cap']); parts=[dict(name='Distance',paise=base)]
    for r in c['rules']:
        if not r['enabled']: continue
        a,b=r.get('start'),r.get('end')
        if a and not (a<=local<b if a<b else local>=a or local<b): continue
        value=min(remaining,money(r['amount'])); remaining-=value
        if value: parts.append(dict(name=r['name'],paise=value))
    if p>=Decimal(str(c['pickup_km'])) and c['pickup_pay']: parts.append(dict(name='Pickup',paise=money(c['pickup_pay'])))
    return parts

def quote(order,rider,attempt,pickup,now):
    location=order.delivery_location_id or getattr(order.restaurant,'delivery_location_id',None)
    settings=RiderEarningSettings.query.filter_by(location_id=location).first() if location else None
    if settings and settings.enabled:
        if order.distance_km is None: raise ValueError('Missing delivery distance')
        parts=calculate(settings.config,order.distance_km,pickup,now)
    else: parts=[dict(name='Legacy rate',paise=money(order.delivery_charge or 0))]
    row=OrderRiderEarning(attempt_id=attempt.id,order_id=order.id,rider_id=rider.id,amount_paise=sum(p['paise'] for p in parts),breakdown=parts, pickup_km=pickup,delivery_km=order.distance_km,status='Quoted')
    db.session.add(row); return row

def current(order):
    from dispatch_service import current_assignment_attempt
    attempt=current_assignment_attempt(order)
    return db.session.get(OrderRiderEarning,attempt.id) if attempt else None

def outcome(attempt,status):
    row=db.session.get(OrderRiderEarning,attempt.id)
    if row and row.status!='Finalized': row.status=status

def finalize(order):
    row=current(order)
    if row:
        if row.status not in ('Accepted','Finalized'): raise ValueError('Earning quote not accepted')
        row.status='Finalized'; row.finalized_at=datetime.utcnow()

def payload(order):
    row=current(order)
    return dict(rider_earning=row.amount_paise/100 if row else float(order.delivery_charge or 0),customer_delivery_charge=float(order.delivery_charge or 0),earning_breakdown=row.breakdown if row else [],pickup_distance_km=row.pickup_km if row else None)

def earning(order):
    return payload(order)['rider_earning']


def earnings_for_orders(orders):
    """Bulk equivalent of earning(order), preserving legacy fallback and latest attempt."""
    from models import DeliveryAssignmentAttempt
    orders = list(orders)
    values = {order.id: float(order.delivery_charge or 0) for order in orders}
    if not orders:
        return values
    owners = {order.id: order.delivery_person_id for order in orders}
    latest = {}
    for attempt in DeliveryAssignmentAttempt.query.filter(
        DeliveryAssignmentAttempt.order_id.in_(list(owners))
    ).order_by(DeliveryAssignmentAttempt.id.desc()).all():
        if owners.get(attempt.order_id) == attempt.rider_id:
            latest.setdefault(attempt.order_id, attempt.id)
    if latest:
        rows = OrderRiderEarning.query.filter(OrderRiderEarning.attempt_id.in_(list(latest.values()))).all()
        by_id = {row.attempt_id: row.amount_paise / 100 for row in rows}
        for oid, aid in latest.items():
            if aid in by_id:
                values[oid] = by_id[aid]
    return values
