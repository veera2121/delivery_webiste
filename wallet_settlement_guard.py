"""Wallet discounts are platform funded; validate immutable item snapshots."""
from decimal import Decimal, ROUND_HALF_UP

def money(v):
    return Decimal(str(v)).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)

def validate_lines(order, lines, items):
    if not order.wallet_reservation_id and not order.wallet_discount_paise:
        return
    if not order.wallet_reservation_id or not order.wallet_discount_paise:
        raise ValueError('Wallet snapshot incomplete')
    from wallet_order_payment import _reservation
    if _reservation(order).status != 'captured':
        raise ValueError('Wallet not captured')
    by_id = {i.id:i for i in items if not i.is_removed}
    if not by_id or set(by_id) != {l.order_item_id for l in lines} or len(lines) != len(by_id):
        raise ValueError('Wallet order item snapshots incomplete')
    for l in lines:
        i = by_id[l.order_item_id]
        gross = money(Decimal(str(i.price))*i.quantity)
        from settlement_service import calculate_line
        expected = calculate_line(l.restaurant_unit_price, i.price, i.quantity, l.commission_percent)
        commission = expected["commission_amount"]
        gross = expected["restaurant_gross"]
        if l.restaurant_id != order.restaurant_id or l.quantity != i.quantity or money(l.restaurant_gross) != gross or money(l.commission_amount) != commission or money(l.restaurant_payable) != gross-commission:
            raise ValueError('Wallet order restaurant payout mismatch')
