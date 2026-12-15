"""Optional experimental Home ETA. No writes to the order database.

Install as ai_ml/home_eta_service.py. The cache is per Python process and
contains only historical aggregate model data, never customer coordinates.
"""
import os
from math import asin, cos, isfinite, radians, sin, sqrt
from threading import RLock
from time import monotonic

_CACHE_TTL = 300
_RETRY_SECONDS = 30
_lock = RLock()
_cache_key = None
_cached_engine = None
_cached_at = 0.0
_retry_after = 0.0


def home_eta_enabled():
    return os.getenv('RUCHIGO_HOME_ETA_ENABLED', 'false').strip().lower() in {
        '1', 'true', 'yes', 'on'
    }


def home_eta_customer_visible():
    """Explicit rollout switch; estimates remain experimental."""
    return os.getenv('RUCHIGO_HOME_ETA_CUSTOMER_VISIBLE', 'false').strip().lower() in {
        '1', 'true', 'yes', 'on'
    }


def home_eta_typical_enabled():
    return os.getenv('RUCHIGO_HOME_ETA_TYPICAL_ENABLED', 'false').strip().lower() in {
        '1', 'true', 'yes', 'on'
    }


def _number(value):
    try:
        value = float(value)
        return value if isfinite(value) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _coordinates(lat, lng):
    lat, lng = _number(lat), _number(lng)
    if lat is None or lng is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


def _distance_km(origin, target):
    lat1, lon1, lat2, lon2 = map(radians, (*origin, *target))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * asin(sqrt(min(1.0, max(0.0, a))))


def _get_cached_engine(app):
    global _cache_key, _cached_engine, _cached_at, _retry_after
    from models import db
    from sqlalchemy.orm import Session
    from ai_ml.eta_engine import build_eta_engine

    # Do not use the request's scoped session: an optional model query failure
    # must not roll back or poison Home's other database work.
    bind = db.engine
    key = (app, bind)
    with _lock:
        now = monotonic()
        if _cache_key != key:
            _cache_key = key
            _cached_engine = None
            _cached_at = 0.0
            _retry_after = 0.0
        if _cached_engine is not None and now - _cached_at < _CACHE_TTL:
            return _cached_engine
        if now < _retry_after:
            return None
        _cached_engine = None
        try:
            with Session(bind=bind, autoflush=False) as read_session:
                model = build_eta_engine(session=read_session, use_time=False)
            _cached_engine = model
            _cached_at = monotonic()
            _retry_after = 0.0
            app.logger.info('HOME ETA model refreshed: %s candidate orders', model.train_count)
            return model
        except Exception:
            _retry_after = monotonic() + _RETRY_SECONDS
            app.logger.exception('HOME ETA model unavailable; hiding experimental ETA')
            return None


def get_home_store_eta(store, *, app, location_id, user_lat, user_lng):
    """Return an experimental ETA only for an eligible store and explicit address.

    Haversine is a straight-line proxy, NOT a measured road distance. The
    existing checkout remains responsible for actual delivery eligibility.
    """
    if not home_eta_enabled() or not location_id:
        return None
    if getattr(store, 'delivery_location_id', None) != location_id:
        return None
    if not all(bool(getattr(store, key, False)) for key in ('is_open', 'can_accept_orders', 'deliverable')):
        return None
    status = str(getattr(store, 'status', '') or '').strip().lower()
    if status and status != 'active':
        return None
    origin = _coordinates(user_lat, user_lng)
    target = _coordinates(getattr(store, 'latitude', None), getattr(store, 'longitude', None))
    radius = _number(getattr(store, 'delivery_radius_km', None))
    if origin is None or target is None or radius is None or radius <= 0:
        return None
    distance = _distance_km(origin, target)
    if distance > radius:
        return None
    model = _get_cached_engine(app)
    if model is None:
        return None
    # A zero straight-line distance belongs to the first distance slab.
    result = model.predict(int(store.id), distance_km=max(distance, 0.001))
    point = _number(result.get('eta_minutes'))
    low = _number(result.get('eta_min'))
    high = _number(result.get('eta_max'))
    if point is None or low is None or high is None or not (0 < low <= point <= high <= 1440):
        return None
    wide_low, wide_high = low, high
    range_kind = 'wide'
    if home_eta_typical_enabled():
        typical_low = _number(result.get('typical_eta_min'))
        typical_high = _number(result.get('typical_eta_max'))
        if (typical_low is not None and typical_high is not None
                and wide_low <= typical_low <= point <= typical_high <= wide_high
                and typical_low < typical_high):
            low, high = typical_low, typical_high
            range_kind = 'typical'
    return {
        'eta_minutes': round(point, 1),
        'eta_min': int(low),
        'eta_max': int(high),
        'eta_range_kind': range_kind,
        'eta_wide_min': int(wide_low),
        'eta_wide_max': int(wide_high),
        'restaurant_train_orders': int(result.get('restaurant_train_orders', 0)),
        'source': str(result.get('source', 'shared_baseline')),
        'model': str(result.get('model', 'restaurant_distance')),
        'calibration_method': str(result.get('calibration_method', 'unknown')),
        'distance_used': bool(result.get('distance_used', False)),
        'distance_km': round(distance, 2),
        'distance_basis': 'straight_line_proxy',
        'experimental': True,
        'customer_visible': home_eta_customer_visible(),
    }
