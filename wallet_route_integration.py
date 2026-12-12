"""Checkout route adapter. Live redemption is deliberately hard-disabled."""
class WalletRouteError(ValueError):
    pass

LIVE_REDEMPTION_READY = False


def redemption_ready():
    from rewards_activation import ready
    if not ready('redemption'):
        return False
    from rewards_activation import active
    from extensions import db
    from rewards_models import ReferralCampaign
    return active(db.session.get(ReferralCampaign,1),'redemption')


def parse_request(data):
    aliases = ('use_wallet', 'use_ruchigo_cash', 'wallet_amount',
               'wallet_amount_paise', 'wallet_discount', 'wallet_discount_paise')
    if any(data.get(key) for key in aliases):
        raise WalletRouteError('Use wallet_redeem_paise only')
    amount = data.get('wallet_redeem_paise', 0)
    if type(amount) is not int or not 0 <= amount <= 100000000:
        raise WalletRouteError('Invalid wallet amount in paise')
    if amount and not redemption_ready():
        raise WalletRouteError('RucHiGo Cash redemption is not enabled')
    return amount


def prepare_checkout(order, customer_id, amount):
    if not redemption_ready():
        raise WalletRouteError('RucHiGo Cash redemption is not enabled')
    from wallet_order_payment import reserve_order, capture_order
    from rewards_models import ReferralCampaign
    from rewards_activation import active
    campaign = ReferralCampaign.query.filter_by(id=1).populate_existing().with_for_update().one()
    if not active(campaign, "redemption"):
        raise WalletRouteError("Redemption paused")
    try:
        reserve_order(order.id, customer_id, amount)
        if order.payment_type == 'COD':
            capture_order(order.id)
        return order.final_total
    except ValueError as exc:
        raise WalletRouteError(str(exc)) from exc
