"""Internal primitives only. Caller owns transaction and must rollback on failure.
PostgreSQL row locking required. Never expose these directly to clients.
"""
from datetime import datetime
from models import Customer
from extensions import db
from rewards_models import CustomerWallet, WalletCreditLot, WalletTransaction, WalletReservation, WalletRedemptionAllocation

def _lock(customer_id):
    Customer.query.filter_by(id=customer_id).with_for_update().one()
    wallet = db.session.get(CustomerWallet, customer_id)
    if wallet is None:
        db.session.add(CustomerWallet(customer_id=customer_id))
        db.session.flush()

def _amount(value):
    if type(value) is not int or not 0 < value <= 100000000:
        raise ValueError('Invalid paise amount')

def _lots(customer_id):
    return WalletCreditLot.query.filter(WalletCreditLot.customer_id == customer_id, WalletCreditLot.expires_at > datetime.utcnow(), WalletCreditLot.revoked_at.is_(None), WalletCreditLot.remaining_paise > 0).order_by(WalletCreditLot.expires_at, WalletCreditLot.id).all()

def balance(customer_id):
    return sum(l.remaining_paise for l in _lots(customer_id))

def credit(customer_id, amount, reference, expires_at):
    _amount(amount)
    _lock(customer_id)
    old = WalletTransaction.query.filter_by(reference=reference).first()
    if old:
        if (old.customer_id, old.amount_paise, old.kind) != (customer_id, amount, 'credit'):
            raise ValueError('Reference conflict')
        return False
    if expires_at <= datetime.utcnow():
        raise ValueError('Invalid expiry')
    db.session.add(WalletCreditLot(customer_id=customer_id, credit_reference=reference, original_paise=amount, remaining_paise=amount, expires_at=expires_at))
    db.session.add(WalletTransaction(customer_id=customer_id, reference=reference, kind='credit', amount_paise=amount))
    db.session.flush()
    return True

def reserve(customer_id, amount, reference):
    _amount(amount)
    _lock(customer_id)
    old = WalletReservation.query.filter_by(reference=reference).first()
    if old:
        if (old.customer_id, old.amount_paise) != (customer_id, amount):
            raise ValueError('Reference conflict')
        return old
    lots = _lots(customer_id)
    if sum(l.remaining_paise for l in lots) < amount:
        raise ValueError('Insufficient credits')
    row = WalletReservation(customer_id=customer_id, amount_paise=amount, reference=reference)
    db.session.add(row)
    db.session.flush()
    left = amount
    for lot in lots:
        used = min(left, lot.remaining_paise)
        lot.remaining_paise -= used
        db.session.add(WalletRedemptionAllocation(reservation_id=row.id, lot_id=lot.id, amount_paise=used))
        left -= used
        if not left: break
    db.session.flush()
    return row

def resolve(customer_id, reference, capture):
    _lock(customer_id)
    row = WalletReservation.query.filter_by(customer_id=customer_id, reference=reference).one()
    target = 'captured' if capture else 'released'
    if row.status == target: return False
    if row.status != 'reserved': raise ValueError('Reservation already resolved')
    if capture:
        db.session.add(WalletTransaction(customer_id=customer_id, reference='capture:'+reference, kind='redemption', amount_paise=-row.amount_paise))
    else:
        for allocation in WalletRedemptionAllocation.query.filter_by(reservation_id=row.id):
            lot = db.session.get(WalletCreditLot, allocation.lot_id)
            if lot.revoked_at:
                raise ValueError("Revoked lot release requires manual review")
            lot.remaining_paise += allocation.amount_paise
    row.status = target
    db.session.flush()
    return True
