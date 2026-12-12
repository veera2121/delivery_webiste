"""Explicit, phone-bound WhatsApp promotional consent."""
from flask import Blueprint, request, jsonify, session
from flask_login import current_user
from sqlalchemy import text
from extensions import db, csrf
from models import Customer
from whatsapp_delivery_rewards import phone

bp = Blueprint('whatsapp_consent', __name__)

def save_consent(customer, opted_in, source):
    recipient = phone(customer.mobile)
    if len(recipient) != 12 or not recipient.startswith('91'):
        raise ValueError('Invalid customer phone')
    db.session.execute(text('''INSERT INTO ruchigo_wa_marketing_consent
        (customer_id,phone,opted_in,source) VALUES (:id,:phone,:opt,:source)
        ON CONFLICT(customer_id) DO UPDATE SET phone=EXCLUDED.phone,
        opted_in=EXCLUDED.opted_in,source=EXCLUDED.source,updated_at=now()'''),
        dict(id=customer.id,phone=recipient,opt=opted_in,source=source))

@bp.route('/api/app/customer/whatsapp-consent', methods=['GET','POST'])
@csrf.exempt
def consent():
    if not current_user.is_authenticated or not isinstance(current_user._get_current_object(), Customer):
        return jsonify(success=False,message='Please login.'),401
    recipient = phone(current_user.mobile)
    verified = session.get('wa_verified_customer') == [current_user.id,recipient]
    try:
        if request.method == 'POST':
            # Non-simple JSON request with custom header prevents cross-site form writes.
            if request.headers.get('X-RucHiGo-Consent') != '1' or not request.is_json:
                return jsonify(success=False,message='Invalid request.'),400
            data = request.get_json(silent=True)
            if not isinstance(data,dict) or type(data.get('opted_in')) is not bool:
                return jsonify(success=False,message='Explicit consent required.'),400
            if data['opted_in'] and not verified:
                return jsonify(success=False,message='Sign out and sign in with WhatsApp OTP before enabling offers.'),403
            save_consent(current_user,data['opted_in'],'profile_explicit_v1')
            db.session.commit()
        value = db.session.execute(text('SELECT opted_in FROM ruchigo_wa_marketing_consent WHERE customer_id=:id AND phone=:phone'),dict(id=current_user.id,phone=recipient)).scalar()
        response = jsonify(success=True,opted_in=value is True,verified=verified)
        response.headers['Cache-Control']='no-store'
        return response
    except Exception:
        db.session.rollback()
        return jsonify(success=False,message='Unable to load or save WhatsApp preference.'),503
