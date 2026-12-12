"""Record externally completed cash refunds; never sends money."""
from datetime import datetime
from extensions import db
from models import CODCollection
from wallet_order_payment import _order, _reservation
from wallet_checkout import paise
from wallet_service import _lock
from wallet_refund_math import proportional_target
from wallet_refund_reconciliation import restore_target

class CashRefundConfirmation(db.Model):
    __tablename__ = 'wallet_cash_refund_confirmation'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, index=True)
    reference = db.Column(db.String(120), nullable=False, unique=True)
    amount_paise = db.Column(db.Integer, nullable=False)
    actor = db.Column(db.String(120), nullable=False)
    reason = db.Column(db.String(250), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (db.CheckConstraint('amount_paise > 0'),)

def has_cash_refund(order_id):
    return CashRefundConfirmation.query.filter_by(order_id=order_id).first() is not None

def confirm(order_id, amount, reference, actor, reason):
    if type(amount) is not int or amount <= 0 or not 1 <= len(reference) <= 120 or not 1 <= len(reason) <= 250 or not actor:
        raise ValueError('Invalid refund confirmation')
    o = _order(order_id)
    if o.payment_type != 'COD' or o.payment_id or o.payment_order_id or o.payment_review_required or o.status not in ('Delivered','Cancelled'):
        raise ValueError('Only reconciled physical cash orders qualify')
    collection = CODCollection.query.filter_by(order_id=o.id).with_for_update().one_or_none()
    cash = paise(o.final_total)
    if not collection or collection.status != 'reconciled' or paise(collection.collected_amount) != cash or paise(collection.expected_amount) != cash or cash != paise(o.get_final_total()):
        raise ValueError('Cash collection must be reconciled against order total')
    old = CashRefundConfirmation.query.filter_by(reference=reference).one_or_none()
    if old:
        if (old.order_id,old.amount_paise) != (order_id,amount):
            raise ValueError('Reference already used')
        return 0
    prior = sum(r.amount_paise for r in CashRefundConfirmation.query.filter_by(order_id=order_id).all())
    if prior + amount > cash:
        raise ValueError('Refund exceeds collected cash')
    db.session.add(CashRefundConfirmation(order_id=order_id,amount_paise=amount,reference=reference,actor=actor[:120],reason=reason))
    if o.wallet_reservation_id:
        row = _reservation(o)
        if row.status != 'captured':
            raise ValueError('Wallet capture required')
        _lock(o.customer_id)
        from rewards_models import WalletTransaction
        if WalletTransaction.query.filter_by(reference=f'codcancel:{row.id}').first():
            raise ValueError('Previously restored cancellation requires review')
        restore_target(o,row,proportional_target(row.amount_paise,cash,prior+amount))
    db.session.flush()
    return amount
