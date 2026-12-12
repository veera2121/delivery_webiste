from datetime import datetime
from flask import Blueprint, request, jsonify, abort, render_template, session, redirect
from flask_login import current_user
from flask_wtf.csrf import generate_csrf
from hmac import compare_digest
from extensions import db
from models import Customer
from customer_engagement_models import EngagementPreference as Pref, EngagementDevice as Device, EngagementMessage as Message
bp = Blueprint('customer_engagement', __name__)

@bp.before_request
def guard():
    if request.path.startswith('/admin/'):
        if not session.get('admin_logged_in'): abort(403)
    elif not current_user.is_authenticated or not isinstance(current_user._get_current_object(), Customer):
        abort(401)
    # Explicit session-bound CSRF check even when legacy global protection is disabled.
    if request.method == 'POST':
        expected = session.get('_engagement_csrf', '')
        supplied = request.headers.get('X-Engagement-CSRF') or request.form.get('engagement_csrf','')
        if not expected or not compare_digest(expected, supplied): abort(403)

def csrf_token():
    import secrets
    if not session.get('_engagement_csrf'): session['_engagement_csrf'] = secrets.token_urlsafe(32)
    return session['_engagement_csrf']

@bp.get('/api/engagement/session')
def info():
    p = db.session.get(Pref,current_user.id)
    return jsonify(success=True, csrf=csrf_token(), flask_csrf=generate_csrf(), opted_in=bool(p and p.opted_in))

@bp.post('/api/engagement/preferences')
def preferences():
    data = request.get_json(silent=True) or {}
    if type(data.get('opted_in')) is not bool: abort(400)
    p = db.session.get(Pref,current_user.id)
    if not p: p=Pref(customer_id=current_user.id); db.session.add(p)
    p.opted_in=data['opted_in']; p.last_active=datetime.utcnow()
    if not p.opted_in:
        Device.query.filter_by(customer_id=current_user.id).delete()
        p.latitude=p.longitude=p.city=p.context_at=p.cart_hash=p.cart_restaurant_id=p.cart_changed_at=None
    db.session.commit(); return jsonify(success=True)

@bp.post('/api/engagement/device')
def device():
    data=request.get_json(silent=True) or {}; token=data.get('token'); platform=data.get('platform')
    if not isinstance(token,str) or not 1<=len(token)<=512 or platform not in ('android','web'): abort(400)
    p=db.session.get(Pref,current_user.id)
    if not p or not p.opted_in: abort(403)
    from sqlalchemy.dialects.postgresql import insert
    stmt=insert(Device).values(token=token,customer_id=current_user.id,platform=platform,updated_at=datetime.utcnow())
    db.session.execute(stmt.on_conflict_do_update(index_elements=['token'],set_={'customer_id':current_user.id,'platform':platform,'updated_at':datetime.utcnow()}))
    p.last_active=datetime.utcnow()
    if platform == "web": session["_engagement_web_token"] = token
    db.session.commit(); return jsonify(success=True)

@bp.post('/api/engagement/device/remove')
def remove():
    token=(request.get_json(silent=True) or {}).get('token')
    if not isinstance(token,str): abort(400)
    d=Device.query.filter_by(token=token,customer_id=current_user.id).first()
    if d and d.platform=='android':
        p=db.session.get(Pref,current_user.id)
        if p: p.latitude=p.longitude=p.city=p.context_at=p.cart_hash=p.cart_restaurant_id=p.cart_changed_at=None
    if d: db.session.delete(d)
    db.session.commit(); return jsonify(success=True)

@bp.get('/api/engagement/inbox')
def inbox():
    q=Message.query.filter_by(customer_id=current_user.id).filter(Message.state.in_(['accepted','inbox_only','uncertain','sending']))
    page=q.order_by(Message.id.desc()).paginate(page=max(1,request.args.get('page',1,type=int)),per_page=30,error_out=False)
    return jsonify(success=True, unread=q.filter(Message.read_at.is_(None)).count(), has_next=page.has_next, items=[dict(id=m.id,title=m.title,body=m.body,read=bool(m.read_at),created_at=m.created_at.isoformat()+'Z') for m in page.items])

@bp.post('/api/engagement/inbox/<int:mid>/read')
def read(mid):
    m=Message.query.filter_by(id=mid,customer_id=current_user.id).first_or_404(); m.read_at=datetime.utcnow(); db.session.commit(); return jsonify(success=True)

@bp.route('/admin/customer-engagement',methods=['GET','POST'])
def admin():
    from customer_engagement_models import EngagementSettings as Settings
    from datetime import timedelta
    from sqlalchemy import or_, func
    import uuid
    settings=db.session.get(Settings,1)
    if request.method=='POST':
        action=request.form.get('action')
        if action=='settings':
            if not settings: settings=Settings(id=1); db.session.add(settings)
            for name in ('paused','meal','inactive','wallet','abandoned','nearby','offers'):
                setattr(settings,name,request.form.get(name)=='1')
        elif action=='queue':
            title=request.form.get('title','').strip(); body=request.form.get('body','').strip()
            platform=request.form.get('platform','both'); cid=request.form.get('customer_id',type=int)
            if not 1<=len(title)<=120 or not 1<=len(body)<=500 or platform not in ('both','android','web'): abort(400)
            try:
                raw=request.form.get('scheduled_at','')
                due=datetime.fromisoformat(raw)-timedelta(hours=5,minutes=30) if raw else datetime.utcnow()
                if due.tzinfo or due>datetime.utcnow()+timedelta(days=30): abort(400)
            except ValueError: abort(400)
            q=Pref.query.filter_by(opted_in=True)
            if request.form.get('audience')=='all':
                if request.form.get('confirm_all')!='1': abort(400)
            elif cid: q=q.filter_by(customer_id=cid)
            else: abort(400)
            recipients=q.limit(501).all()
            if not recipients or len(recipients)>500: abort(400,description='Select 1â€“500 opted-in customers.')
            key='manual:'+uuid.uuid4().hex
            for p in recipients: db.session.add(Message(customer_id=p.customer_id,key=key,title=title,body=body,platform=platform,scheduled_at=due))
        else: abort(400)
        db.session.commit(); return redirect('/admin/customer-engagement')
    search=request.args.get('q','').strip()[:100]
    q=db.session.query(Customer).join(Pref,Pref.customer_id==Customer.id).filter(Pref.opted_in.is_(True))
    if search: q=q.filter(or_(Customer.name.ilike('%'+search+'%'),Customer.mobile.ilike('%'+search+'%')))
    counts=dict(db.session.query(Message.state,func.count(Message.id)).group_by(Message.state).all())
    from customer_engagement_analytics import analytics
    return render_template('admin_customer_engagement.html',analytics=analytics(),token=csrf_token(),flask_token=generate_csrf(),rows=Message.query.order_by(Message.id.desc()).limit(100).all(),settings=settings,customers=q.order_by(Customer.id.desc()).limit(50).all(),search=search,counts=counts,read_count=Message.query.filter(Message.read_at.isnot(None),Message.state.in_(["accepted","inbox_only","uncertain","sending"])).count(),devices=Device.query.count(),opted=Pref.query.filter_by(opted_in=True).count())

@bp.get('/notifications')
def web_inbox():
    return render_template('customer_engagement_inbox.html',token=csrf_token(),flask_token=generate_csrf())


@bp.post('/api/engagement/android/context')
def android_context():
    from hashlib import sha256
    from customer_engagement_smart import coordinates
    from models import Restaurant
    p=db.session.get(Pref,current_user.id)
    if not p or not p.opted_in: return jsonify(success=True)
    data=request.get_json(silent=True) or {}
    lat,lng,city=data.get('latitude'),data.get('longitude'),data.get('city')
    now=datetime.utcnow()
    if coordinates(lat,lng) and isinstance(city,str) and 0<len(city.strip())<=100:
        p.latitude,p.longitude,p.city=lat,lng,city.strip()
    else: p.latitude=p.longitude=p.city=None
    p.context_at=p.last_active=now
    rid,signature=data.get('restaurant_id'),data.get('cart_signature')
    if type(rid) is int and isinstance(signature,str) and 0<len(signature)<=100000 and db.session.get(Restaurant,rid):
        digest=sha256(signature.encode()).hexdigest()
        if p.cart_hash!=digest or p.cart_restaurant_id!=rid:
            p.cart_hash,p.cart_restaurant_id,p.cart_changed_at=digest,rid,now
    else: p.cart_hash=p.cart_restaurant_id=p.cart_changed_at=None
    db.session.commit()
    return jsonify(success=True)

@bp.post('/api/engagement/android/open/<int:mid>')
def android_open(mid):
    from models import Restaurant, Order
    from datetime import timedelta
    from customer_engagement_smart import eligible,offer_for
    m=Message.query.filter_by(id=mid,customer_id=current_user.id).filter(Message.state.in_(['accepted','inbox_only','uncertain','sending'])).first_or_404()
    now=datetime.utcnow()
    m.read_at=m.read_at or now
    if m.platform=='android': m.opened_at=m.opened_at or now
    p=db.session.get(Pref,current_user.id)
    kind=m.key.split(':',1)[0]
    result={'success':True,'route':'inbox'}
    if kind in ('wallet','wallet-expiry'): result['route']='rewards'
    elif kind=='abandoned':
        result['route']='cart' if p and p.opted_in and p.cart_hash and p.cart_changed_at and now-timedelta(hours=24)<=p.cart_changed_at<=now and eligible(p,db.session.get(Restaurant,p.cart_restaurant_id),now) and m.key=='abandoned:'+p.cart_changed_at.isoformat() and not Order.query.filter(Order.customer_id==p.customer_id,Order.created_at>=p.cart_changed_at).first() else 'home'
    elif kind=='offers':
        r=db.session.get(Restaurant,m.target_restaurant_id)
        if p and p.opted_in and eligible(p,r,now) and offer_for(r,now) and m.key.split(':')[1]==str(offer_for(r,now).id): result.update(route='restaurant',restaurant_id=r.id,restaurant_name=r.name,delivery_charge=r.delivery_charge,location_id=r.delivery_location_id)
        else: result['route']='home'
    elif kind in ('meal','inactive','nearby'): result['route']='home'
    db.session.commit()
    return jsonify(result)
