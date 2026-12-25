from decimal import Decimal, InvalidOperation
from flask import Blueprint, abort, session, render_template, request, redirect, url_for, flash, current_app
from extensions import db
from models import Customer
from rewards_models import ReferralCampaign, CustomerReferral, WalletTransaction, CustomerWallet, WalletCreditLot, WalletReservation
from datetime import datetime
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import SQLAlchemyError
from flask_wtf.csrf import CSRFError, validate_csrf
from wtforms.validators import ValidationError
bp = Blueprint('customer_rewards', __name__)

def _admin_post_csrf_error():
    # Never accept an expired/missing CSRF token. Give an authenticated admin
    # useful feedback rather than silently failing or bypassing protection.
    if session.get('admin_logged_in'):
        flash(
            'Not saved: your security token expired or was invalid. '
            'Reload the page and try again.',
            'error',
        )
        return redirect(url_for('.dashboard', _anchor='feedback'), code=303)
    abort(403)


@bp.errorhandler(CSRFError)
def _handle_rewards_csrf_error(error):
    # Also handle Flask-WTF's app-wide CSRF protection, if it rejects
    # the request before the blueprint before_request hook runs.
    if request.method == 'POST' and request.endpoint in {
        'customer_rewards.dashboard',
        'customer_rewards.activation',
        'customer_rewards.cash_refund',
    }:
        return _admin_post_csrf_error()
    return 'Invalid or expired security token. Reload the page and try again.', 400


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
        try:
            validate_csrf(request.form.get('csrf_token'))
        except ValidationError:
            return _admin_post_csrf_error()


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

class DraftValidationError(ValueError):
    def __init__(self, messages):
        self.messages = messages
        super().__init__('; '.join(messages))


def _parse_draft_settings():
    """Validate every field before changing any persistent campaign setting."""
    values = {}
    errors = []

    amounts = (
        ('referrer', 'referrer_paise', 'Referrer reward', 0),
        ('friend', 'friend_paise', 'Friend reward', 0),
        ('minimum', 'minimum_paise', 'Minimum order', 1),
        ('budget', 'budget_paise', 'Campaign budget', 1),
        ('redemption_max', 'redemption_max_paise', 'Maximum redemption amount', 0),
        ('redemption_min', 'redemption_min_paise', 'Minimum redemption order', 0),
    )
    for field, key, label, minimum in amounts:
        try:
            values[key] = money(field, minimum)
        except ValueError:
            errors.append(
                f'{label}: enter a valid amount from ₹{minimum:,} to '
                '₹10,00,000, with at most two decimal places.'
            )

    integers = (
        ('validity', 'validity_days', 'Validity days', 1, 365),
        ('monthly_limit', 'monthly_limit', 'Monthly referrals', 1, 10000),
        ('redemption_percent', 'redemption_percent', 'Maximum redemption percentage', 0, 100),
    )
    for field, key, label, minimum, maximum in integers:
        raw = request.form.get(field, '').strip()
        try:
            if not raw or len(raw) > 20:
                raise ValueError()
            value = Decimal(raw)
            if (
                not value.is_finite()
                or not minimum <= value <= maximum
                or value != value.to_integral_value()
            ):
                raise ValueError()
            values[key] = int(value)
        except (InvalidOperation, ValueError):
            errors.append(f'{label}: enter a whole number from {minimum} to {maximum}.')

    # Unchecked browser checkboxes are intentionally absent from POST.
    for key in (
        'allow_food', 'allow_grocery', 'allow_bakery', 'allow_cod',
        'allow_online', 'allow_coupons', 'allow_coins',
        'referral_requested', 'redemption_requested',
    ):
        raw = request.form.get(key)
        if raw not in (None, '1'):
            errors.append(f'Invalid value for {key.replace("_", " ")}.')
        values[key] = raw == '1'

    for key, label in (('starts_at', 'Start UTC'), ('ends_at', 'End UTC')):
        raw = request.form.get(key, '').strip()
        try:
            if len(raw) > 40:
                raise ValueError()
            value = datetime.fromisoformat(raw) if raw else None
            if value is not None and value.tzinfo is not None:
                raise ValueError()
            values[key] = value
        except ValueError:
            errors.append(f'{label}: enter a valid UTC date and time without a time-zone offset.')

    if all(key in values for key in ('referrer_paise', 'friend_paise', 'budget_paise')):
        combined = values['referrer_paise'] + values['friend_paise']
        if combined <= 0:
            errors.append('Referrer reward and friend reward cannot both be zero.')
        elif combined > values['budget_paise']:
            errors.append('The combined referral rewards cannot exceed the campaign budget.')

    if (
        values.get('starts_at') is not None
        and values.get('ends_at') is not None
        and values['starts_at'] >= values['ends_at']
    ):
        errors.append('End UTC must be later than Start UTC.')

    if errors:
        raise DraftValidationError(errors)
    return values


def _render_dashboard(c, form_data=None, status=200):
    return render_template(
        'admin_rewards_phase2.html',
        view='dashboard',
        c=c,
        form_data=form_data,
        referrals=CustomerReferral.query.count(),
        wallets=CustomerWallet.query.count(),
        transactions=WalletTransaction.query.count(),
    ), status


@bp.route('/admin/referral-management', methods=['GET', 'POST'])
def dashboard():
    if request.method != 'POST':
        return _render_dashboard(campaign())

    try:
        values = _parse_draft_settings()
    except DraftValidationError as exc:
        flash('No draft settings were saved. Please correct the following:', 'error')
        for message in exc.messages:
            flash(message, 'error')
        # Preserve the submitted values, including unchecked boxes, for correction.
        return _render_dashboard(campaign(), form_data=request.form, status=422)

    try:
        # SQLAlchemy will otherwise accept setattr() on an unmapped name as
        # a transient Python attribute, which appears to work but is not stored.
        mapped = set(sa_inspect(ReferralCampaign).column_attrs.keys())
        missing = sorted(set(values) - mapped)
        if missing:
            current_app.logger.error('Rewards campaign fields not mapped: %s', ', '.join(missing))
            flash(
                'Not saved: the rewards model does not map these settings: '
                + ', '.join(missing)
                + '. Update the model and apply the matching database migration.',
                'error',
            )
            db.session.rollback()
            return redirect(url_for('.dashboard', _anchor='feedback'), code=303)

        # Preserve the existing lock and deployment safeguards.
        c = ReferralCampaign.query.filter_by(id=1).populate_existing().with_for_update().one()
        if c.enabled:
            db.session.rollback()
            flash('Not saved: pause the live campaign before editing draft settings.', 'error')
            return redirect(url_for('.dashboard', _anchor='feedback'), code=303)

        for key, value in values.items():
            setattr(c, key, value)

        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Rewards draft database save failed')
        flash(
            'Save could not be confirmed because of a database error. '
            'Reload to check the stored settings before retrying. '
            'Check the rewards model, pending migrations and server logs.',
            'error',
        )
        return redirect(url_for('.dashboard', _anchor='feedback'), code=303)
    except ValueError as exc:
        db.session.rollback()
        current_app.logger.warning('Rewards draft rejected by model validation: %s', exc)
        flash('Not saved: ' + str(exc), 'error')
        return redirect(url_for('.dashboard', _anchor='feedback'), code=303)

    current_app.logger.info(
        'Rewards draft settings updated by admin %s', session.get('admin_id', 'unknown')
    )
    flash(
        'Draft settings saved successfully. Referral/redemption requests are draft '
        'preferences only; live activation is controlled separately.',
        'success',
    )
    return redirect(url_for('.dashboard', _anchor='feedback'), code=303)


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
        db.session.rollback()
        flash('Activation not changed: ' + str(exc), 'error')
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Rewards activation database error')
        flash('Activation not changed: a database error occurred. Check server logs.', 'error')
    return redirect(url_for('.dashboard', _anchor='feedback'), code=303)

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
