"""Restore a cancelled, unpaid COD order. Caller owns transaction.
Never use for paid orders or initiated gateway payments.
"""
from extensions import db
from rewards_models import WalletTransaction, WalletCreditLot, WalletRedemptionAllocation
from wallet_order_payment import _order, _reservation
from wallet_service import _lock, resolve


def restore_cancelled_cod(order_id):
    order = _order(order_id)
    if not order.wallet_reservation_id:
        return 0
    if (order.status != 'Cancelled' or order.payment_type != 'COD'
            or order.payment_status not in (None, 'Pending', 'Failed')
            or order.payment_verified or order.payment_id or order.payment_order_id):
        raise ValueError('Only cancelled unpaid COD orders without gateway payments qualify')
    from models import CODCollection
    if CODCollection.query.filter_by(order_id=order.id).first():
        raise ValueError("Cash collection exists; confirm refund instead")
    _lock(order.customer_id)
    row = _reservation(order)
    if row.status == 'released':
        return 0
    if row.status == 'reserved':
        resolve(order.customer_id, row.reference, False)
        return row.amount_paise
    if row.status != 'captured':
        raise ValueError('Unexpected reservation status')
    ref = f'codcancel:{row.id}'
    old = WalletTransaction.query.filter_by(reference=ref).one_or_none()
    if old:
        if (old.customer_id, old.kind, old.amount_paise) != (order.customer_id, 'restoration', row.amount_paise):
            raise ValueError('Restoration reference conflict')
        return 0
    allocations = WalletRedemptionAllocation.query.filter_by(reservation_id=row.id).all()
    if sum(a.amount_paise for a in allocations) != row.amount_paise:
        raise ValueError('Allocation mismatch')
    for a in allocations:
        lot = db.session.get(WalletCreditLot, a.lot_id)
        if not lot or lot.customer_id != order.customer_id or lot.remaining_paise + a.amount_paise > lot.original_paise:
            raise ValueError('Credit lot mismatch')
        if lot.revoked_at:
            raise ValueError("Revoked lot restoration requires manual review")
        lot.remaining_paise += a.amount_paise
    db.session.add(WalletTransaction(customer_id=order.customer_id, reference=ref, kind='restoration', amount_paise=row.amount_paise))
    db.session.flush()
    return row.amount_paise
