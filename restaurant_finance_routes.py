from uuid import uuid4
import csv
import io
from datetime import date, datetime, timedelta

from flask import request, redirect, url_for, render_template, flash, Response, session
from sqlalchemy import func, text
from decimal import Decimal

from settlement_service import (
    generate_weekly_drafts,
    approve_settlement,
    record_payout,
    reconcile_cod,
    money,
    is_delivered,
    is_online,
    get_restaurant_commission_percent,
)


from flask import Blueprint

def register_restaurant_finance(app, db, Order, OrderItem, Restaurant):
    from models import SettlementLine, RestaurantSettlement, SettlementPayout, RestaurantSettlementTerms
    bp = Blueprint('restaurant_finance', __name__)
    def _require_admin():
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
    def _admin_name():
        return str(session.get('admin_username') or session.get('admin_name') or 'admin')[:120]
    @bp.route('/admin/restaurant-finance')
    def dashboard():
        guard = _require_admin()
        if guard: return guard
        restaurants = Restaurant.query.order_by(Restaurant.name).all()
        return render_template('restaurant_finance_dashboard.html', restaurants=restaurants)
    @bp.route("/admin/restaurant-finance/account/<int:restaurant_id>", methods=["GET", "POST"])
    def admin_restaurant_finance(restaurant_id):
        guard = _require_admin()
        if guard:
            return guard
        from settlement_service import _lock_settlement_generation, calculate_line
        from wallet_settlement_guard import validate_lines
        from decimal import Decimal
        restaurant = Restaurant.query.get_or_404(restaurant_id)
        today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()
        def day(o):
            dt = o.delivered_time or o.not_delivered_time or o.updated_at
            return (dt + timedelta(hours=5, minutes=30)).date() if dt else None
        def inspect(o):
            items = OrderItem.query.filter_by(order_id=o.id, is_removed=False).all()
            lines = SettlementLine.query.filter_by(order_id=o.id).all()
            if not is_delivered(o) or not day(o) or getattr(o, 'payment_review_required', False):
                return items, lines, 'Order requires review'
            if not items or len(items) != len(lines) or {i.id for i in items} != {l.order_item_id for l in lines}:
                return items, lines, 'Missing snapshots'
            by_id = {i.id:i for i in items}
            try:
                for l in lines:
                    i = by_id[l.order_item_id]
                    if l.restaurant_id != restaurant_id or l.quantity != i.quantity or money(l.customer_unit_price) != money(i.price):
                        raise ValueError('Item mismatch')
                    expected = calculate_line(l.restaurant_unit_price, i.price, i.quantity, l.commission_percent)
                    if any(money(getattr(l,k)) != money(expected[k]) for k in ('restaurant_gross','commission_amount','restaurant_payable','markup_amount','customer_item_value')):
                        raise ValueError('Legacy calculation requires review')
                validate_lines(o, lines, items)
            except ValueError as exc:
                return items, lines, str(exc)
            return items, lines, None
        def payment_details():
            method = request.form.get('payment_method','').lower()
            if method not in ('upi','cash','bank_transfer'):
                raise ValueError('Select a valid payment method.')
            paid_on = date.fromisoformat(request.form.get('paid_on',''))
            if paid_on > today:
                raise ValueError('Payment date cannot be in the future.')
            reference = request.form.get('payment_reference','').strip()
            if method == 'cash':
                reference = 'CASH-' + uuid4().hex.upper()
            elif not reference:
                raise ValueError('Enter the unique bank transaction ID / UTR, not the receiver mobile number.')
            receiver = request.form.get('receiver','').strip()[:160]
            notes = request.form.get('notes','').strip()
            receipt = 'RG-' + uuid4().hex.upper()
            notes = f'Receipt: {receipt}\nReceiver: {receiver}\n{notes}'
            return reference, paid_on, method, notes
        if request.method == 'POST':
            action = request.form.get('action')
            try:
                _lock_settlement_generation(db)
                action = request.form.get('action')
                if action == 'review':
                    o = Order.query.filter_by(id=int(request.form['order_id']), restaurant_id=restaurant_id).with_for_update().one()
                    items, lines, issue = inspect(o)
                    if not is_delivered(o) or not day(o) or getattr(o,'payment_review_required',False) or not items or any(l.settlement_id is not None for l in lines):
                        raise ValueError('Only eligible unassigned orders can be corrected here.')
                    if not request.form.get('confirmed') or not request.form.get('reason','').strip():
                        raise ValueError('Confirm historical prices and enter evidence.')
                    old = {l.order_item_id:l for l in lines}
                    if set(old) - {i.id for i in items}:
                        raise ValueError('Removed item snapshots require manual review.')
                    for i in items:
                        base = Decimal(request.form['base_'+str(i.id)])
                        rate = Decimal(request.form['rate_'+str(i.id)])
                        if not base.is_finite() or not rate.is_finite():
                            raise ValueError('Invalid price or rate')
                        values = calculate_line(base,i.price,i.quantity,rate)
                        l = old.get(i.id)
                        if l is None:
                            l = SettlementLine(order_id=o.id,order_item_id=i.id,restaurant_id=restaurant_id)
                            db.session.add(l)
                        for k,v in values.items(): setattr(l,k,v)
                    db.session.flush()
                    _,_,issue = inspect(o)
                    if issue: raise ValueError(issue)
                    app.logger.warning('Finance price review order=%s admin=%s evidence=%s',o.id,_admin_name(),request.form['reason'][:500])
                    db.session.commit()
                    flash('Historical prices confirmed. Order ready for payment.','success')
                elif action == 'bulk_review':
                    if not request.form.get('confirmed') or not request.form.get('reason','').strip():
                        raise ValueError('Historical confirmation and evidence required.')
                    start_b=date.fromisoformat(request.args['start']); end_b=date.fromisoformat(request.args['end'])
                    rate=Decimal(request.form['rate']); count=0
                    if not rate.is_finite() or not 0 <= rate <= 100: raise ValueError('Invalid historical commission rate.')
                    for o in Order.query.filter_by(restaurant_id=restaurant_id).order_by(Order.id).with_for_update().all():
                        if not day(o) or not start_b<=day(o)<=end_b or not is_delivered(o) or getattr(o,'payment_review_required',False): continue
                        items,lines,issue=inspect(o)
                        if not issue or not items or any(l.settlement_id is not None for l in lines): continue
                        old={l.order_item_id:l for l in lines}
                        if set(old)-{i.id for i in items}: continue
                        for i in items:
                            l=old.get(i.id)
                            base=getattr(i,'original_unit_price',None)
                            if base is None: base=l.restaurant_unit_price if l is not None else i.price
                            values=calculate_line(base,i.price,i.quantity,l.commission_percent if l is not None else rate)
                            if l is None:
                                l=SettlementLine(order_id=o.id,order_item_id=i.id,restaurant_id=restaurant_id); db.session.add(l)
                            for k,v in values.items(): setattr(l,k,v)
                        db.session.flush()
                        _,_,issue=inspect(o)
                        if issue: raise ValueError(issue)
                        count+=1
                    app.logger.warning('Bulk finance review restaurant=%s admin=%s evidence=%s',restaurant_id,_admin_name(),request.form['reason'][:500])
                    db.session.commit(); flash(f'{count} orders verified.','success')
                elif action == 'pay_existing':
                    reference, paid_on, method, notes = payment_details()
                    st = RestaurantSettlement.query.filter_by(id=int(request.form['settlement_id']), restaurant_id=restaurant_id).one()
                    record_payout(db,RestaurantSettlement,SettlementPayout,st.id,request.form.get('amount'),reference,paid_on,method,notes,_admin_name())
                    flash('Payment recorded.','success')
                elif action == 'pay':
                    reference, paid_on, method, notes = payment_details()
                    ids = sorted(set(int(x) for x in request.form.getlist('order_ids')))
                    if not ids: raise ValueError('Select verified unpaid orders.')
                    orders = Order.query.filter(Order.id.in_(ids),Order.restaurant_id==restaurant_id).order_by(Order.id).with_for_update().all()
                    if len(orders)!=len(ids): raise ValueError('Invalid order selection')
                    lines=[]
                    for o in orders:
                        _, ls, issue=inspect(o)
                        if issue or any(l.settlement_id is not None for l in ls): raise ValueError('Order already assigned or requires review')
                        lines.extend(ls)
                    total=lambda k: sum((money(getattr(l,k)) for l in lines),money(0))
                    st=RestaurantSettlement(restaurant_id=restaurant_id,period_start=min(day(o) for o in orders),period_end=max(day(o) for o in orders),status='approved',order_count=len(orders),food_gross=total('restaurant_gross'),customer_item_value=total('customer_item_value'),markup_total=total('markup_amount'),commission_total=total('commission_amount'),adjustment_total=money(0),payout_total=total('restaurant_payable'),missing_snapshot_count=0,approved_at=datetime.utcnow(),approved_by=_admin_name(),notes='Direct payment: verified selected orders')
                    db.session.add(st); db.session.flush()
                    for l in lines: l.settlement_id=st.id
                    db.session.flush()
                    record_payout(db,RestaurantSettlement,SettlementPayout,st.id,request.form.get('amount'),reference,paid_on,method,notes,_admin_name())
                    flash('Payment recorded.','success')
                else: raise ValueError('Unknown action')
            except Exception as exc:
                db.session.rollback(); app.logger.exception('Restaurant finance action failed'); flash(str(exc) if isinstance(exc, ValueError) else 'Payment or recovery failed. No changes committed; check server logs.', 'danger')
                if action in ('pay','pay_existing'):
                    return redirect(url_for('restaurant_finance.admin_restaurant_finance',restaurant_id=restaurant_id,start=request.args.get('start','2000-01-01'),end=request.args.get('end',today.isoformat()),view='pay'))
            return redirect(url_for('restaurant_finance.admin_restaurant_finance',restaurant_id=restaurant_id,start=request.args.get('start','2000-01-01'),end=request.args.get('end',today.isoformat())))
        try:
            start=date.fromisoformat(request.args.get('start','2000-01-01')); end=date.fromisoformat(request.args.get('end',today.isoformat()))
            if end<start: raise ValueError()
        except ValueError: start,end=date(2000,1,1),today
        rows=[]
        for o in Order.query.filter_by(restaurant_id=restaurant_id).order_by(Order.id.desc()).all():
            if not is_delivered(o) or (day(o) and not start<=day(o)<=end): continue
            items,lines,issue=inspect(o)
            assigned=any(l.settlement_id is not None for l in lines)
            rows.append(dict(order=o,items=items,lines=lines,issue=issue,assigned=assigned,payable=sum((money(l.restaurant_payable) for l in lines),money(0)),day=day(o)))
        statements=RestaurantSettlement.query.filter_by(restaurant_id=restaurant_id).order_by(RestaurantSettlement.id.desc()).all()
        payments=SettlementPayout.query.join(RestaurantSettlement, SettlementPayout.settlement_id==RestaurantSettlement.id).filter(RestaurantSettlement.restaurant_id==restaurant_id).order_by(SettlementPayout.id.desc()).all()
        paid_by={}
        for p in payments: paid_by[p.settlement_id]=paid_by.get(p.settlement_id,money(0))+money(p.amount)
        ready=[r for r in rows if not r['assigned'] and not r['issue']]
        total_ready=sum((r['payable'] for r in ready),money(0))
        balances=[(st,money(st.payout_total)-paid_by.get(st.id,money(0))) for st in statements if st.status=='approved' and money(st.payout_total)>paid_by.get(st.id,money(0))]
        return render_template('restaurant_finance_payment.html' if request.args.get('view')=='pay' else 'restaurant_finance_orders.html',restaurant=restaurant,rows=rows,statements=statements,payments=payments,paid_by=paid_by,today=today,start=start,end=end,yesterday=today-timedelta(days=1),rate=get_restaurant_commission_percent(RestaurantSettlementTerms,restaurant_id),ready=ready,total_ready=total_ready,balances=balances)

    app.register_blueprint(bp)
