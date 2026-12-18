import os, secrets, hashlib
from datetime import datetime, timedelta, timezone
from flask import Blueprint, request, jsonify, current_app
from flask_login import current_user
from extensions import db, csrf
from models import Customer
from sqlalchemy import text
bp = Blueprint('together', __name__, url_prefix='/api/app/together')
csrf.exempt(bp)
def now(): return datetime.now(timezone.utc)
def digest(token): return hashlib.sha256(token.encode()).hexdigest()
def run(sql, **params): return db.session.execute(text(sql), params)
@bp.before_request
def guard():
    if os.getenv('RUCHIGO_TOGETHER_ENABLED') != '1': return jsonify(error='Together is not enabled'), 503
    if not current_user.is_authenticated or not isinstance(current_user._get_current_object(), Customer): return jsonify(error='Login required'), 401
    if request.method == 'POST' and (not request.is_json or request.headers.get('Origin')): return jsonify(error='Native app JSON request required'), 403
@bp.get('/status')
def status():
    uid=current_user.id
    rows=run("SELECT i.id, i.label, i.state, c.name AS partner, (i.owner_id=:u) AS owner FROM together_invite i JOIN customer c ON c.id=CASE WHEN i.owner_id=:u THEN i.joiner_id ELSE i.owner_id END WHERE (i.owner_id=:u OR i.joiner_id=:u) AND i.state IN ('pending','connected') ORDER BY i.id DESC",u=uid).mappings()
    return jsonify(connections=[dict(r) for r in rows])
@bp.post('/invite/create')
def create():
    uid=current_user.id; data=request.get_json(); label=data.get('label','Together') if isinstance(data,dict) else 'Together'
    if not isinstance(label,str) or not 1<=len(label.strip())<=40: return jsonify(error='Invalid connection name'),400
    run('SELECT id FROM customer WHERE id=:u FOR UPDATE',u=uid)
    if run("SELECT count(*) FROM together_invite WHERE owner_id=:u AND created_at>:t",u=uid,t=now()-timedelta(hours=24)).scalar()>=10: return jsonify(error='Daily invitation limit reached'),429
    token=secrets.token_urlsafe(24)
    run("INSERT INTO together_invite(owner_id,label,token_hash,state,created_at,expires_at) VALUES (:u,:l,:h,'open',:n,:e)",u=uid,l=label.strip(),h=digest(token),n=now(),e=now()+timedelta(days=2)); db.session.commit()
    return jsonify(code=token)
@bp.post('/invite/accept')
def accept():
    data=request.get_json(); token=data.get('code','') if isinstance(data,dict) else ''; uid=current_user.id
    if not isinstance(token,str) or len(token)!=32: return jsonify(error='Invalid invitation'),400
    row=run("UPDATE together_invite SET joiner_id=:u,state='pending' WHERE token_hash=:h AND state='open' AND expires_at>:n AND owner_id<>:u RETURNING id",u=uid,h=digest(token),n=now()).first()
    if not row: db.session.rollback(); return jsonify(error='Invitation unavailable'),404
    db.session.commit(); return jsonify(success=True)
@bp.post('/connection/<int:id>/approve')
def approve(id):
    row=run("UPDATE together_invite SET state='connected' WHERE id=:i AND owner_id=:u AND state='pending' AND expires_at>:n RETURNING id",i=id,u=current_user.id,n=now()).first()
    if not row: db.session.rollback(); return jsonify(error='Request unavailable'),404
    db.session.commit(); return jsonify(success=True)
@bp.post('/connection/<int:id>/disconnect')
def disconnect(id):
    row=run("UPDATE together_invite SET state='closed' WHERE id=:i AND (owner_id=:u OR joiner_id=:u) AND state IN ('pending','connected') RETURNING id",i=id,u=current_user.id).first()
    if not row: db.session.rollback(); return jsonify(error='Connection unavailable'),404
    run('DELETE FROM together_cart_item WHERE connection_id=:i',i=id)
    run('UPDATE together_payment_request SET cancelled=true WHERE connection_id=:i',i=id)
    db.session.commit(); return jsonify(success=True)



import json
@bp.post('/requests')
def create_request():
    data=request.get_json()
    if not isinstance(data,dict): return jsonify(error='Invalid request'),400
    cid=data.get('connection_id'); snapshot=data.get('snapshot'); note=data.get('note','')
    if type(cid) is not int or not isinstance(snapshot,dict) or not isinstance(note,str) or len(note)>200: return jsonify(error='Invalid request'),400
    if len(json.dumps(snapshot))>24000 or not isinstance(snapshot.get('items'),list) or not 1<=len(snapshot['items'])<=100: return jsonify(error='Invalid cart'),400
    uid=current_user.id
    row=run("SELECT owner_id,joiner_id FROM together_invite WHERE id=:i AND state='connected' AND (owner_id=:u OR joiner_id=:u) FOR UPDATE",i=cid,u=uid).first()
    if not row: return jsonify(error='Connection unavailable'),404
    partner=row.joiner_id if row.owner_id==uid else row.owner_id
    if run('SELECT count(*) FROM together_payment_request WHERE sender_id=:u AND created_at>:t',u=uid,t=now()-timedelta(hours=24)).scalar()>=20: return jsonify(error='Daily request limit reached'),429
    rid=run("INSERT INTO together_payment_request(connection_id,sender_id,recipient_id,snapshot,note,created_at,expires_at) VALUES (:c,:s,:r,CAST(:j AS jsonb),:n,:t,:e) RETURNING id",c=cid,s=uid,r=partner,j=json.dumps(snapshot),n=note,t=now(),e=now()+timedelta(minutes=30)).scalar()
    db.session.commit(); return jsonify(id=rid,success=True)

@bp.get('/requests')
def list_requests():
    rows=run("SELECT p.id,p.snapshot,p.note,p.sender_id=:u AS mine,c.name AS sender FROM together_payment_request p JOIN together_invite i ON i.id=p.connection_id JOIN customer c ON c.id=p.sender_id WHERE i.state='connected' AND (p.sender_id=:u OR p.recipient_id=:u) AND p.expires_at>:t AND p.cancelled=false ORDER BY p.id DESC LIMIT 30",u=current_user.id,t=now()).mappings()
    return jsonify(requests=[{**dict(r), 'snapshot': {k:v for k,v in r['snapshot'].items() if k != 'order_input'}} for r in rows])

@bp.post('/requests/<int:rid>/cancel')
def cancel_request(rid):
    row=run('UPDATE together_payment_request SET cancelled=true WHERE id=:i AND (sender_id=:u OR recipient_id=:u) RETURNING id',i=rid,u=current_user.id).first()
    if not row: return jsonify(error='Request unavailable'),404
    db.session.commit(); return jsonify(success=True)


# Quote only: no gateway calls, no order creation, no wallet mutation.
@bp.post('/requests/<int:rid>/quote')
def quote_request(rid):
    row=run("SELECT p.sender_id,p.snapshot FROM together_payment_request p JOIN together_invite i ON i.id=p.connection_id WHERE p.id=:r AND p.recipient_id=:u AND p.cancelled=false AND p.expires_at>:n AND i.state='connected' AND ((i.owner_id=p.sender_id AND i.joiner_id=p.recipient_id) OR (i.joiner_id=p.sender_id AND i.owner_id=p.recipient_id))",r=rid,u=current_user.id,n=now()).mappings().first()
    if not row: return jsonify(error='Request unavailable'),404
    data=row['snapshot'].get('order_input')
    if not isinstance(data,dict): return jsonify(error='Old request. Ask your partner to send a fresh request.'),409
    sender=db.session.get(Customer,row['sender_id'])
    if sender is None: return jsonify(error='Sender unavailable'),404
    data=dict(data)
    data.pop('wallet_redeem_paise',None)
    data.pop('coupon_code',None)
    data.pop('expected_coupon_discount',None)
    data.update(payment_type='Online',order_type='Delivery')
    try:
        response=current_app.make_response(current_app.view_functions['api_place_order'](together_quote_data=data,together_quote_customer=sender))
        payload=response.get_json() or {}
        if response.status_code!=200: return jsonify(error=payload.get('message','Order unavailable')),response.status_code
        return jsonify(quote=payload,payment_enabled=False)
    finally:
        db.session.rollback()
