"""Admin pause and explicit deployment readiness gates."""
import os
from datetime import datetime

def ready(feature):
    return os.getenv('RUCHIGO_REWARDS_VALIDATED') == '1' and os.getenv('RUCHIGO_'+feature.upper()+'_READY') == '1' and os.getenv('RUCHIGO_LIFECYCLE_COMMIT') == '1'

def active(campaign, feature):
    now = datetime.utcnow()
    return bool(campaign and campaign.enabled and getattr(campaign,feature+'_requested') and ready(feature) and (not campaign.starts_at or campaign.starts_at <= now) and (not campaign.ends_at or now < campaign.ends_at))

def configure(campaign, action):
    if action == 'pause':
        campaign.enabled = False
        return
    if action not in ('referral','redemption'):
        raise ValueError('Unknown activation action')
    if not ready(action):
        raise ValueError('Deployment readiness gates are disabled')
    if action == 'redemption' and not (campaign.redemption_percent > 0 and campaign.redemption_max_paise > 0):
        raise ValueError('Configure redemption limits first')
    if action == 'referral' and not 0 < campaign.referrer_paise + campaign.friend_paise <= campaign.budget_paise:
        raise ValueError('Configure reward budget first')
    # Do not accidentally enable the other draft switch.
    if not campaign.enabled:
        campaign.referral_requested = False
        campaign.redemption_requested = False
    setattr(campaign,action+'_requested',True)
    campaign.enabled = True
