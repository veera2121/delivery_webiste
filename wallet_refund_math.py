def proportional_target(wallet, cash, refunded):
    if any(type(x) is not int for x in (wallet, cash, refunded)) or wallet < 0 or cash <= 0 or not 0 <= refunded <= cash:
        raise ValueError('Invalid refund amounts')
    return wallet * refunded // cash


