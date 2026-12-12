"""Internal staging reconciliation. Caller owns transaction; never auto-commit.
Only confirmed gateway refunds recorded by trusted refund reconciliation qualify.
"""
from extensions import db
from models import OrderRefund
from rewards_models import WalletTransaction, WalletCreditLot, WalletRedemptionAllocation
from wallet_order_payment import _order, _reservation
from wallet_service import _lock
from wallet_checkout import paise


from wallet_refund_math import proportional_target

def reconcile_processed_refunds(order_id):
    """Restore cumulative proportional credits; original expiry is retained.
    Use only after authoritative gateway refund synchronization. No gateway calls.
    """
    order = _order(order_id)
    if not order.wallet_reservation_id:
        return 0
    row = _reservation(order)
    if row.status != 'captured' or not order.payment_verified or not order.payment_id or order.payment_status != 'Paid':
        raise ValueError('Captured wallet and verified gateway payment required')
    _lock(order.customer_id)
    cash = paise(order.final_total)
    if cash != paise(order.get_final_total()):
        raise ValueError('Order total mismatch')
    refunds = OrderRefund.query.filter_by(order_pk=order.id, status='processed').all()
    if any(r.payment_id != order.payment_id or r.captured_paise != cash for r in refunds):
        raise ValueError('Refund payment mismatch')
    target = proportional_target(row.amount_paise, cash, sum(r.amount_paise for r in refunds))
    return restore_target(order, row, target)

def restore_target(order, row, target):
    prefix = f'walletrestore:{row.id}:'
    entries = WalletTransaction.query.filter(WalletTransaction.reference.startswith(prefix)).all()
    if any(e.customer_id != order.customer_id or e.kind != 'restoration' or e.amount_paise <= 0 for e in entries):
        raise ValueError('Invalid restoration ledger')
    prior = sum(e.amount_paise for e in entries)
    if prior > target:
        raise ValueError('Refund ledger regressed; manual review required')
    delta = target - prior
    if not delta:
        return 0
    allocations = WalletRedemptionAllocation.query.filter_by(reservation_id=row.id).order_by(WalletRedemptionAllocation.lot_id).all()
    if sum(a.amount_paise for a in allocations) != row.amount_paise:
        raise ValueError('Allocation mismatch')
    offset = 0
    for a in allocations:
        end = offset + a.amount_paise
        restored = max(0, min(target, end) - max(prior, offset))
        if restored:
            lot = db.session.get(WalletCreditLot, a.lot_id)
            if not lot or lot.customer_id != order.customer_id or lot.remaining_paise + restored > lot.original_paise:
                raise ValueError('Credit lot mismatch')
            if lot.revoked_at:
                raise ValueError("Revoked lot restoration requires manual review")
            lot.remaining_paise += restored
        offset = end
    db.session.add(WalletTransaction(customer_id=order.customer_id, reference=prefix+str(target), kind='restoration', amount_paise=delta))
    db.session.flush()
    return delta
