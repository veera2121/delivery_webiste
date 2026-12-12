from datetime import timedelta
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from customer_engagement_models import EngagementPreference as Pref, EngagementMessage as Message, EngagementDevice as Device
from extensions import db
from customer_engagement_content import notification_copy
from models import Order, Restaurant
from customer_engagement_smart import smart_candidates, eligible, offer_for, serviceable

MEALS = {8: ('Breakfast time!', 'Start your morning with something delicious.'), 12: ('Ready for lunch?', 'Explore delicious lunch options on RucHiGo.'), 17: ('Evening snack time!', 'Find something tasty for your evening break.'), 19: ('Dinner time!', 'Explore dinner options on RucHiGo.')}
ACTIVE = ['Pending Payment','Pending','Placed','Accepted','Preparing','Ready','Out for Delivery','Started']

def favourite_restaurant(cid, now, require_offer=False):
    p=db.session.get(Pref,cid)
    rows = db.session.query(Order.restaurant_id, func.count(Order.id)).filter(Order.customer_id == cid, Order.status == 'Delivered', Order.created_at >= now-timedelta(days=90), Order.restaurant_id.isnot(None)).group_by(Order.restaurant_id).order_by(func.count(Order.id).desc(), Order.restaurant_id).all()
    for rid, count in rows:
        restaurant = db.session.get(Restaurant, rid)
        if eligible(p,restaurant,now) and (not require_offer or offer_for(restaurant,now)):
            return restaurant
    return None

def enqueue_rules(settings, now, allowed):
    ist = now + timedelta(hours=5, minutes=30)
    q = Pref.query.filter_by(opted_in=True).filter(Device.query.filter(Device.customer_id == Pref.customer_id, Device.platform == 'android', Device.updated_at >= now-timedelta(days=30)).exists())
    if allowed is not None:
        q = q.filter(Pref.customer_id.in_(allowed))
    if not (settings.meal or settings.inactive or settings.wallet or settings.abandoned or settings.nearby or settings.offers):
        return
    for p in q.yield_per(100):
        if Order.query.filter(Order.customer_id == p.customer_id, Order.status.in_(ACTIVE)).first():
            continue
        candidates = list(smart_candidates(p,settings,now,lambda cid, when: favourite_restaurant(cid,when,require_offer=True)))
        if settings.wallet:
            from rewards_models import WalletCreditLot as Lot
            lot = Lot.query.filter(Lot.customer_id == p.customer_id, Lot.remaining_paise > 0, Lot.revoked_at.is_(None), Lot.expires_at > now, Lot.expires_at <= now+timedelta(days=2)).order_by(Lot.expires_at, Lot.id).first()
            if lot:
                candidates.append((f'wallet-expiry:lot:{lot.id}', 'RucHiGo Cash expiry reminder', 'Check your rewards for credits expiring soon.',None))
        if settings.inactive and serviceable(p,now):
            days = (now-p.last_active).days
            if days in (3,7,15,30):
                candidates.append((f'inactive:{p.last_active.date()}:{days}', 'We miss you!', 'Explore what is available on RucHiGo today.',None))
        if settings.meal and ist.hour in MEALS and serviceable(p,now):
            title, body = MEALS[ist.hour]
            restaurant = favourite_restaurant(p.customer_id, now)
            if restaurant:
                body = f'Explore the menu at {restaurant.name} or discover something new on RucHiGo.'[:500]
            candidates.append((f'meal:{ist.date()}:{ist.hour}', title, body,None))
        for key, title, body, target in candidates:
            title, body = notification_copy(key, now, title, body)
            db.session.execute(insert(Message).values(customer_id=p.customer_id,key=key,title=title,body=body,state='queued',created_at=now,scheduled_at=now,platform='android',target_restaurant_id=target).on_conflict_do_nothing(index_elements=['customer_id','key']))
