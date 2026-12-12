"""Delivered notification transport. PostgreSQL; independent transactions."""
import os
import logging
import re
import secrets
from decimal import Decimal
from urllib.parse import quote
import requests
from sqlalchemy import text, select
from sqlalchemy.orm import Session
from extensions import db
from models import Customer, Order
from rewards_models import ReferralCampaign, CustomerReferralCode
from rewards_activation import active

log = logging.getLogger(__name__)

def enabled():
    return os.getenv('RUCHIGO_WHATSAPP_DELIVERY_REWARDS_ENABLED') == '1'

def phone(value):
    digits = re.sub(r'\D', '', str(value or ''))
    return '91'+digits if len(digits)==10 else digits

def marketing_payload(session, order, utility):
    if not order.customer_id:
        return None
    customer = session.get(Customer, order.customer_id)
    recipient = phone(utility['to'])
    if not customer or phone(customer.mobile) != recipient or phone(order.phone) != recipient:
        return None
    consent = session.execute(text('SELECT opted_in FROM ruchigo_wa_marketing_consent WHERE customer_id=:cid AND phone=:phone'), {'cid':customer.id,'phone':recipient}).scalar()
    campaign = session.get(ReferralCampaign, 1)
    if consent is not True or not active(campaign,'referral') or campaign.referrer_paise <= 0:
        return None
    template_name = os.getenv('WHATSAPP_DELIVERED_REWARDS_TEMPLATE_NAME', 'ruchigo_order_delivered_rewards')
    if template_name == 'ruchigo_delivered_v2':
        import copy
        payload = copy.deepcopy(utility)
        template = payload['template']
        template['name'] = template_name
        template['language'] = {'code': os.getenv('WHATSAPP_DELIVERED_REWARDS_TEMPLATE_LANGUAGE', 'en_US')}
        amount = format(Decimal(campaign.referrer_paise) / 100, '.2f').rstrip('0').rstrip('.')
        template['components'][0]['parameters'].append({'type': 'text', 'text': amount})
        template['components'].append({
            'type': 'button', 'sub_type': 'url', 'index': '0',
            'parameters': [{'type': 'text', 'text': str(order.id)}],
        })
        # Button 1 (Refer & Earn) is static; no API parameter required.
        return payload
    # Same customer row lock and code format as referral_service.code_for,
    # using an independent session so order transaction is never committed here.
    session.execute(select(Customer.id).where(Customer.id==customer.id).with_for_update()).scalar_one()
    row = session.get(CustomerReferralCode, customer.id)
    if row is None:
        row = CustomerReferralCode(customer_id=customer.id, code='RG'+secrets.token_hex(12).upper())
        session.add(row)
        session.flush()
    import copy
    payload = copy.deepcopy(utility)
    template = payload['template']
    template['name'] = os.getenv('WHATSAPP_DELIVERED_REWARDS_TEMPLATE_NAME','ruchigo_order_delivered_rewards')
    template['language'] = {
        
        'code': os.getenv(
            'WHATSAPP_DELIVERED_REWARDS_TEMPLATE_LANGUAGE',
            'en_US'
        )
    }
    amount = format(Decimal(campaign.referrer_paise)/100, '.2f').rstrip('0').rstrip('.')
    template['components'][0]['parameters'].extend([
        {'type':'text','text':amount},
        {'type':'text','text':'https://www.ruchigo.in/refer/'+quote(row.code,safe='')},
    ])
    return payload

def send_delivered(order_id, utility, url, headers):
    """One durable claim per order; no automatic retry of uncertain sends."""
    try:
        with Session(db.engine) as s, s.begin():
            order = s.get(Order, order_id)
            if not order or order.status != 'Delivered':
                return False
            claimed = s.execute(text('''INSERT INTO ruchigo_wa_delivery_log(order_id,state,template_name)
                VALUES (:id,'sending',:name) ON CONFLICT(order_id) DO NOTHING RETURNING order_id'''),
                {'id':order_id,'name':utility['template']['name']}).scalar()
            if claimed is None:
                return s.execute(text('SELECT state FROM ruchigo_wa_delivery_log WHERE order_id=:id'),{'id':order_id}).scalar() == 'accepted'
            payload = utility
            try:
                with s.begin_nested():
                    payload = marketing_payload(s,order,utility) or utility
            except Exception:
                log.exception('Referral preparation failed; using utility template for order %s',order_id)
                payload = utility
            s.execute(text('UPDATE ruchigo_wa_delivery_log SET template_name=:name WHERE order_id=:id'),{'name':payload['template']['name'],'id':order_id})
    except Exception:
        log.exception('Cannot claim delivered notification for %s; no send',order_id)
        return False
    state, wamid, error = 'unknown', None, None
    try:
        response = requests.post(url,headers=headers,json=payload,timeout=(5,15))
        result = response.json()
        # Only explicit template/marketing rejection permits a utility fallback.
        code = (result.get('error') or {}).get('code')
        if payload is not utility and 400 <= response.status_code < 500 and response.status_code != 429 and code in (132001,132000,132012,131049):
            with db.engine.begin() as conn:
                conn.execute(text('UPDATE ruchigo_wa_delivery_log SET template_name=:name WHERE order_id=:id'),{'name':utility['template']['name'],'id':order_id})
            response = requests.post(url,headers=headers,json=utility,timeout=(5,15))
            result = response.json()
        if response.ok:
            wamid = (result.get('messages') or [{}])[0].get('id')
            state = 'accepted' if wamid else 'unknown'
        elif 400 <= response.status_code < 500 and response.status_code != 429 and result.get('error'):
            state = 'rejected'
        error = str((result.get('error') or {}).get('code') or response.status_code)
    except Exception as exc:
        error = type(exc).__name__
        log.warning('Uncertain WhatsApp delivery send for order %s: %s',order_id,error)
    try:
        with db.engine.begin() as conn:
            conn.execute(text('UPDATE ruchigo_wa_delivery_log SET state=:state,message_id=:mid,error_code=:error,updated_at=now() WHERE order_id=:id'),{'state':state,'mid':wamid,'error':error,'id':order_id})
    except Exception:
        log.exception('Could not persist WhatsApp result for %s; claim retained',order_id)
    return state == 'accepted'
