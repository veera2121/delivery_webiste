from decimal import Decimal, InvalidOperation
from flask import Blueprint, abort, session, render_template, request, redirect, url_for, flash, current_app
from extensions import db
from models import Customer
from rewards_models import ReferralCampaign, CustomerReferral, WalletTransaction, CustomerWallet, WalletCreditLot, WalletReservation
from datetime import datetime
bp = Blueprint('customer_rewards', __name__)

@bp.before_request
def admin_only():
    if request.path.startswith('/refer/'):
        return
    if request.endpoint in {'customer_rewards.web_rewards', 'customer_rewards.web_summary'}:
        return
    if request.path.startswith('/api/app/'):
        if not current_user.is_authenticated or not isinstance(current_user._get_current_object(), Customer):
            abort(401)
        return
    if not session.get('admin_logged_in'):
        abort(403)
    if request.method == 'POST':
        from flask_wtf.csrf import validate_csrf
        from wtforms.validators import ValidationError
        try:
            validate_csrf(request.form.get('csrf_token'))
        except ValidationError:
            abort(400)

def campaign():
    row = db.session.get(ReferralCampaign, 1)
    if row is None:
        abort(503, description='Run python init_rewards.py first.')
    return row

def money(name, minimum=0):
    raw = request.form.get(name, '')
    if len(raw)>20: raise ValueError('Invalid amount')
    try:
        value = Decimal(raw)
        if not value.is_finite() or not minimum <= value <= 1000000 or value*100 != (value*100).to_integral_value():
            raise ValueError('Invalid amount')
        return int(value*100)
    except InvalidOperation:
        raise ValueError('Invalid amount')

@bp.route('/admin/referral-management', methods=['GET','POST'])
def dashboard():
    c = campaign()
    if request.method == 'POST':
        try:
            values = dict(referrer_paise=money('referrer'), friend_paise=money('friend'), minimum_paise=money('minimum',1), budget_paise=money('budget',1), validity_days=int(request.form.get('validity','')))
            if not 1 <= values['validity_days'] <= 365 or not 0 < values['referrer_paise']+values['friend_paise'] <= values['budget_paise']:
                raise ValueError('Check validity, rewards and budget.')
            for key, low, high in [('monthly_limit',1,10000),('redemption_percent',0,100)]:
                value = int(request.form.get(key,''))
                if not low <= value <= high: raise ValueError('Invalid limit: '+key)
                values[key] = value
            values['redemption_max_paise'] = money('redemption_max')
            values['redemption_min_paise'] = money('redemption_min')
            for key in ['allow_food', 'allow_grocery', 'allow_bakery', 'allow_cod', 'allow_online', 'allow_coupons', 'allow_coins', 'referral_requested', 'redemption_requested']:
                values[key] = request.form.get(key) == '1'
            for key in ('starts_at','ends_at'):
                raw = request.form.get(key,'')
                values[key] = datetime.fromisoformat(raw) if raw else None
                if values[key] and values[key].tzinfo is not None: raise ValueError('Use UTC without offset')
            if values['starts_at'] and values['ends_at'] and values['starts_at'] >= values['ends_at']:
                raise ValueError('End must follow start')
            c = ReferralCampaign.query.filter_by(id=1).populate_existing().with_for_update().one()
            if c.enabled:
                db.session.rollback(); abort(409, description='Pause live campaign before editing.')
            for key,value in values.items(): setattr(c,key,value)
            db.session.commit()
            current_app.logger.info('Rewards draft settings updated by admin %s', session.get('admin_id','unknown'))
            flash('Draft settings saved. Campaign remains disabled.','success')
        except ValueError as exc:
            db.session.rollback(); flash(str(exc),'error')
        return redirect(url_for('.dashboard'))
    return render_template('admin_rewards_phase2.html', view='dashboard', c=c, referrals=CustomerReferral.query.count(), wallets=CustomerWallet.query.count(), transactions=WalletTransaction.query.count())

@bp.get('/admin/referral-management/referrals')
def referrals():
    rows=CustomerReferral.query.order_by(CustomerReferral.id.desc()).paginate(page=request.args.get('page',1,type=int),per_page=30,error_out=False)
    return render_template('admin_rewards_phase2.html',view='referrals',rows=rows)

@bp.get('/admin/referral-management/wallets')
def wallets():
    q=Customer.query
    search=request.args.get('q','').strip()[:100]
    if search:
        q=q.filter(db.or_(Customer.name.ilike('%'+search+'%'),Customer.mobile==search))
    rows=q.order_by(Customer.id.desc()).paginate(page=request.args.get('page',1,type=int),per_page=30,error_out=False)
    return render_template('admin_rewards_phase2.html',view='wallets',rows=rows,search=search)

@bp.get('/admin/referral-management/wallets/<int:customer_id>')
def wallet(customer_id):
    customer=db.get_or_404(Customer,customer_id)
    available=db.session.query(db.func.coalesce(db.func.sum(WalletCreditLot.remaining_paise),0)).filter(WalletCreditLot.customer_id==customer_id,WalletCreditLot.expires_at>datetime.utcnow(),WalletCreditLot.revoked_at.is_(None)).scalar()
    reserved=db.session.query(db.func.coalesce(db.func.sum(WalletReservation.amount_paise),0)).filter_by(customer_id=customer_id,status='reserved').scalar()
    rows=WalletTransaction.query.filter_by(customer_id=customer_id).order_by(WalletTransaction.id.desc()).paginate(page=request.args.get('page',1,type=int),per_page=30,error_out=False)
    return render_template('admin_rewards_phase2.html',view='wallet',customer=customer,available=available,reserved=reserved,rows=rows)

@bp.get('/admin/referral-management/transactions')
def transactions():
    rows=WalletTransaction.query.order_by(WalletTransaction.id.desc()).paginate(page=request.args.get('page',1,type=int),per_page=30,error_out=False)
    return render_template('admin_rewards_phase2.html',view='transactions',rows=rows)

# Customer endpoints use the same authenticated Flask-Login session as profile.
from flask_login import current_user
from flask import jsonify
from referral_service import code_for
from wallet_service import balance

@bp.get('/api/app/referral/dashboard')
def customer_referral_dashboard():

    code = code_for(current_user.id)

    c = campaign()

    rows = CustomerReferral.query.filter_by(
        referrer_id=current_user.id
    ).order_by(
        CustomerReferral.id.desc()
    ).limit(100).all()

    response = dict(
        success=True,
        code=code,
        share_url='https://www.ruchigo.in/refer/' + code,
        enabled=bool(c.enabled),

        campaign=dict(
            referrer_paise=c.referrer_paise,
            friend_paise=c.friend_paise,
            minimum_paise=c.minimum_paise,
            validity_days=c.validity_days
        ),

        referrals=[
            dict(
                id=r.id,
                status=r.status
            )
            for r in rows
        ]
    )

    db.session.commit()

    return jsonify(response)
@bp.get('/api/app/wallet')
def customer_wallet():
    from extensions import db
    from wallet_route_integration import redemption_ready

    c = campaign()
    available = balance(current_user.id)
    enabled = redemption_ready()

    print("===== LIVE WALLET API =====", flush=True)
    print("Database:", db.engine.url.database, flush=True)
    print("Customer ID:", current_user.id, flush=True)
    print("Wallet Balance:", available / 100, flush=True)
    print("Redemption Enabled:", enabled, flush=True)
    print("===========================", flush=True)

    return jsonify(
        success=True,
        available_paise=available,
        redemption_enabled=enabled,
        redemption_min_paise=c.redemption_min_paise,
        redemption_max_paise=c.redemption_max_paise,
        redemption_percent=c.redemption_percent
    )
@bp.get('/api/app/wallet/transactions')
def customer_wallet_transactions():
    rows=WalletTransaction.query.filter_by(customer_id=current_user.id).order_by(WalletTransaction.id.desc()).paginate(page=max(1,request.args.get('page',1,type=int)),per_page=30,error_out=False)
    return jsonify(success=True, transactions=[dict(id=r.id,kind=r.kind,amount_paise=r.amount_paise,created_at=r.created_at.isoformat()+'Z') for r in rows.items], has_next=rows.has_next)

@bp.get('/refer/<code>')
def referral_landing(code):
    from rewards_models import CustomerReferralCode
    if not CustomerReferralCode.query.filter_by(code=code.upper()).first():
        abort(404)
    return render_template('referral_landing.html',code=code.upper())


@bp.post('/admin/referral-management/activation')
def activation():
    from rewards_activation import configure
    try:
        c = ReferralCampaign.query.filter_by(id=1).populate_existing().with_for_update().one()
        configure(c, request.form.get('action'))
        db.session.commit()
        current_app.logger.warning('Rewards activation action=%s admin=%s',request.form.get('action'),session.get('admin_id'))
        flash('Activation settings updated','success')
    except ValueError as exc:
        db.session.rollback(); flash(str(exc),'error')
    return redirect(url_for('.dashboard'))

@bp.post('/admin/referral-management/cash-refund')
def cash_refund():
    from wallet_cod_refunds import confirm
    try:
        if request.form.get('confirmed') != '1':
            raise ValueError('Confirm cash was already returned to customer')
        actor = str(session.get('admin_id') or session.get('admin_username') or '')
        confirm(int(request.form.get('order_id','')),money('amount'),request.form.get('reference','').strip(),actor,request.form.get('reason','').strip())
        db.session.commit(); flash('Cash refund recorded','success')
    except (ValueError, TypeError, __import__('sqlalchemy').exc.IntegrityError, __import__('sqlalchemy').exc.NoResultFound) as exc:
        db.session.rollback(); flash(str(exc),'error')
    return redirect(url_for('.dashboard'))


# Website rewards are app-only. Preserve the endpoint for existing links.
@bp.get('/customer/rewards')
def web_rewards():
    session.pop('web_referral_code', None)
    response = current_app.make_response(render_template('whatsapp_app_link.html', action='rewards'))
    response.cache_control.no_store = True
    return response

@bp.get('/api/web/rewards/summary')
def web_summary():
    response = jsonify(success=False, message='Rewards are available in the RucHiGo Android app.')
    response.status_code = 403
    response.cache_control.no_store = True
    return response
