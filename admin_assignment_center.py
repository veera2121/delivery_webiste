from datetime import datetime, timedelta
from flask import Blueprint, render_template, request, session, abort, redirect, url_for, flash
from sqlalchemy import func, or_
from models import db, Order, DeliveryPerson, DeliveryAssignmentAttempt as Attempt, DeliverySettings, DispatchSearchCounter
from dispatch_service import auto_assign_order, _eligible_order, _fresh, retry_diagnostics

bp = Blueprint('assignment_center', __name__)

@bp.before_request
def authorize():
    if not session.get('admin_logged_in'):
        abort(403)

@bp.get('/admin/delivery-assignments')
def index():
    now = datetime.utcnow()
    today = (now + timedelta(hours=5, minutes=30)).replace(hour=0, minute=0, second=0, microsecond=0)-timedelta(hours=5, minutes=30)
    q = request.args.get('q','').strip()[:100]
    scope = request.args.get('scope','live')
    page = max(1, request.args.get('page',1,type=int))
    base = Order.query.filter(func.lower(func.trim(Order.order_type))=='delivery')
    live = base.filter(Order.status.in_(['Ready','Assignment Pending','Out for Delivery','Picked Up','Started']))
    query = live if scope=='live' else base.filter(Order.created_at>=today) if scope=='today' else base
    if q:
        query = query.filter(or_(Order.order_id.ilike('%'+q+'%'), Order.id==int(q) if q.isdigit() and len(q)<10 else db.false()))
    pager = query.order_by(Order.id.desc()).paginate(page=page,per_page=20,error_out=False)
    ids = [o.id for o in pager.items]
    history = {}
    for a in Attempt.query.filter(Attempt.order_id.in_(ids)).order_by(Attempt.id).all():
        history.setdefault(a.order_id,[]).append(a)
    counters = {c.order_id:c for c in DispatchSearchCounter.query.filter(DispatchSearchCounter.order_id.in_(ids)).all()}
    riders = DeliveryPerson.query.all()
    names = {r.id:r.name for r in riders}
    stats = dict(waiting=live.filter(Order.status=='Ready',Order.delivery_person_id.is_(None)).count(), pending=live.filter(Order.status=='Assignment Pending').count(), online=sum(bool(_fresh(r)) for r in riders), available=sum(bool(_fresh(r) and r.is_available) for r in riders))
    performance = db.session.query(Attempt.rider_id,Attempt.status,func.count(Attempt.id)).filter(Attempt.assigned_at>=today).group_by(Attempt.rider_id,Attempt.status).all()
    def ist(t): return (t+timedelta(hours=5,minutes=30)).strftime('%d %b %I:%M:%S %p') if t else '—'
    settings = DeliverySettings.query.first()
    return render_template('admin_delivery_assignments.html',pager=pager,history=history,counters=counters,names=names,stats=stats,performance=performance,ist=ist,q=q,scope=scope,enabled=bool(settings and settings.auto_assign_enabled),now=now)

@bp.post('/admin/delivery-assignments/<int:order_id>/retry')
def retry(order_id):
    order = db.session.get(Order,order_id)
    if not _eligible_order(order):
        flash('Only unassigned Ready delivery orders can be retried.','error')
    elif (order.payment_type or '').strip().lower()=='online' and not (order.payment_status=='Paid' and order.payment_verified):
        flash('Online payment must be verified before retry.','error')
    else:
        sent = auto_assign_order(order, source='admin', manual_retry=True)
        if sent:
            flash('Rider offer created. Waiting for rider response.', 'success')
        else:
            db.session.expire_all()
            order = db.session.get(Order, order_id)
            flash('No offer created. ' + retry_diagnostics(order), 'error')
    return redirect(url_for('assignment_center.index'))
