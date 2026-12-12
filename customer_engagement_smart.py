from datetime import timedelta
from math import radians, sin, cos, asin, sqrt, isfinite
from models import Order, Restaurant, DeliveryLocationSettings, PlatformControl
from extensions import db
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from customer_engagement_models import EngagementMessage as Message


def coordinates(lat, lng):
    return all(isinstance(x, (int,float)) and not isinstance(x,bool) and isfinite(x) for x in (lat,lng)) and abs(lat)<=90 and abs(lng)<=180 and (lat,lng)!=(0,0)


def distance(lat,lng,a,b):
    if not coordinates(lat,lng) or not coordinates(a,b): return float('inf')
    x,y,z = radians(a-lat),radians(b-lng),radians(lat)
    return 6371*2*asin(sqrt(min(1,sin(x/2)**2+cos(z)*cos(radians(a))*sin(y/2)**2)))


def platform_available():
    control = PlatformControl.query.first()
    return bool(control and control.platform_enabled and not control.maintenance_mode
                and control.restaurant_ordering_enabled and control.delivery_enabled)


def service_location(p, now):
    if not p or not p.context_at or p.context_at < now-timedelta(days=7) or not coordinates(p.latitude,p.longitude) or not p.city or not platform_available():
        return None
    return DeliveryLocationSettings.query.filter(
        func.lower(func.trim(DeliveryLocationSettings.location)) == p.city.strip().lower(),
        DeliveryLocationSettings.is_active.is_(True),
        DeliveryLocationSettings.delivery_enabled.is_(True),
        DeliveryLocationSettings.restaurant_ordering_enabled.is_(True)).first()


def serviceable(p, now):
    loc = service_location(p, now)
    return bool(loc and any(eligible(p,r,now) for r in Restaurant.query.filter_by(delivery_location_id=loc.id, category_type='restaurant').all()))


def eligible(p,r,now):
    if not p or not r or not p.context_at or p.context_at < now-timedelta(days=7): return False
    if r.category_type!='restaurant' or (r.status or '').lower()!='active' or not r.can_accept_orders or r.sold_out: return False
    if not platform_available(): return False
    loc=r.delivery_location_settings
    if not loc or not loc.is_active or not loc.delivery_enabled or not loc.restaurant_ordering_enabled: return False
    if (p.city or '').strip().casefold()!=loc.location.strip().casefold(): return False
    return distance(p.latitude,p.longitude,r.latitude,r.longitude)<=float(r.delivery_radius_km or 0)


def offer_for(r,now):
    if not r: return None
    for o in r.offers:
        if not (o.is_active and o.start_date and o.end_date and o.start_date<=now<=o.end_date and o.offer_type in ('percent','flat') and (o.offer_value or 0)>0): continue
        items=r.menu_items if o.offer_scope=='all_items' else o.selected_items
        if any(i.restaurant_id==r.id and (i.availability or '').lower()=='yes' and (i.price or 0)>0 and str((i.extra_data or {}).get('is_addon','')).lower()!='yes' for i in items): return o
    return None


def cart_delay_minutes(p):
    import os

    if (
        os.getenv('RUCHIGO_ENGAGEMENT_TEST_MODE') == '1'
        and os.getenv('RUCHIGO_ENGAGEMENT_LIVE') == '0'
        and os.getenv('RUCHIGO_ENGAGEMENT_TEST_IDS', '').strip() == '34'
        and p.customer_id == 34
        and db.engine.url.host in ('localhost', '127.0.0.1')
        and db.engine.url.database == 'ruchigo_concurrency_test'
    ):
        return 1

    return 45


def cart_valid(p,now):
    return bool(p.cart_hash and p.cart_changed_at and now-timedelta(hours=24)<=p.cart_changed_at<=now-timedelta(minutes=cart_delay_minutes(p)) and eligible(p,db.session.get(Restaurant,p.cart_restaurant_id),now) and not Order.query.filter(Order.customer_id==p.customer_id,Order.created_at>=p.cart_changed_at).first())


def nearby_count(p,now):
    if not p or not p.context_at or p.context_at<now-timedelta(days=7) or not coordinates(p.latitude,p.longitude): return 0
    loc=service_location(p,now)
    if not loc: return 0
    rows=Order.query.filter(Order.delivery_location_id==loc.id,Order.created_at>=now-timedelta(hours=1),Order.created_at<=now,Order.status.in_(['Accepted','Preparing','Ready','Out for Delivery','Started','Delivered']),Order.customer_id.isnot(None),Order.customer_id!=p.customer_id).all()
    return len({o.customer_id for o in rows if distance(p.latitude,p.longitude,o.latitude,o.longitude)<=2})


def smart_candidates(p,settings,now,favourite):
    if settings.abandoned and cart_valid(p,now):
        yield ('abandoned:'+p.cart_changed_at.isoformat(), 'Still hungry?', 'Your saved cart is waiting. Review it before ordering.',p.cart_restaurant_id)
    if settings.offers:
        r=favourite(p.customer_id,now)
        title = 'An offer from your favourite restaurant'
        if not eligible(p,r,now) or not offer_for(r,now):
            title = 'Restaurant offers near you'
            loc = service_location(p,now)
            choices = Restaurant.query.filter_by(delivery_location_id=loc.id,category_type='restaurant').order_by(Restaurant.id).all() if loc else []
            choices = [x for x in choices if eligible(p,x,now) and offer_for(x,now)]
            r = min(choices,key=lambda x: (distance(p.latitude,p.longitude,x.latitude,x.longitude),x.id)) if choices else None
        if r:
            o=offer_for(r,now)
            if o: yield (f'offers:{o.id}:{now.date()}', title, f'Explore current offers at {r.name}. Terms and availability apply.'[:500],r.id)
    if settings.nearby and nearby_count(p,now)>=3 and serviceable(p,now):
        yield (f'nearby:{now.date()}', 'Food orders near you', 'People in your area have been ordering recently. Explore RucHiGo.',None)


def still_valid(m,p,settings,now):
    kind=m.key.split(':',1)[0]
    if kind=='wallet-expiry': kind='wallet'
    if kind in ('meal','inactive','wallet','abandoned','nearby','offers') and not getattr(settings,kind): return False
    if kind=='abandoned': return cart_valid(p,now) and m.key=='abandoned:'+p.cart_changed_at.isoformat()
    if kind=='nearby': return nearby_count(p,now)>=3 and serviceable(p,now)
    if kind=='meal':
        ist=now+timedelta(hours=5,minutes=30)
        return m.key==f'meal:{ist.date()}:{ist.hour}' and serviceable(p,now)
    if kind=='inactive':
        days=(now-p.last_active).days
        return days in (3,7,15,30) and m.key==f'inactive:{p.last_active.date()}:{days}' and serviceable(p,now)
    if kind=='wallet':
        from rewards_models import WalletCreditLot as Lot
        try: lid=int(m.key.rsplit(':',1)[1])
        except ValueError: return False
        return bool(Lot.query.filter(Lot.id==lid,Lot.customer_id==p.customer_id,Lot.remaining_paise>0,Lot.revoked_at.is_(None),Lot.expires_at>now,Lot.expires_at<=now+timedelta(days=2)).first())
    if kind=='offers':
        r=db.session.get(Restaurant,m.target_restaurant_id)
        o=offer_for(r,now) if eligible(p,r,now) else None
        return bool(o and m.key.split(':')[1]==str(o.id))
    return True
