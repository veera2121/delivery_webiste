"""Experimental historical ETA V1. Read-only; no customer-facing integration.
Uses existing Order columns only, so the new milestone migration is not needed
for historical analysis. All naive datetimes are assumed to be UTC.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil, floor, isfinite, sqrt
from statistics import median


@dataclass(frozen=True)
class Record:
    restaurant_id: int
    created: datetime
    delivered: datetime
    distance: float | None
    minutes: float


def _utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _distance(value):
    try:
        v = float(value)
        return v if isfinite(v) and v > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _slab(value):
    value = _distance(value)
    if value is None:
        return None
    for cap in (3, 6, 9, 12):
        if value <= cap:
            return cap
    return 13


def _period(value):
    hour = (_utc(value) + timedelta(hours=5, minutes=30)).hour
    return 'Lunch' if 11 <= hour < 15 else 'Dinner' if 18 <= hour < 22 else 'Other'


def _screen(r):
    return 5 <= r.minutes <= 180


def _quantile(values, p):
    a = sorted(values)
    if not a:
        raise ValueError('No calibration data')
    i = (len(a) - 1) * p
    lo, hi = floor(i), ceil(i)
    return a[lo] + (a[hi] - a[lo]) * (i - lo)


def load_records(session=None):
    from models import Order
    if session is None:
        from models import db
        session = db.session
    rows = session.query(Order.restaurant_id, Order.created_at,
                         Order.delivered_time, Order.distance_km).filter(
        Order.status == 'Delivered', Order.created_at.isnot(None),
        Order.delivered_time.isnot(None)).order_by(Order.created_at, Order.id).all()
    records = []
    for rid, created, delivered, distance in rows:
        created, delivered = _utc(created), _utc(delivered)
        duration = (delivered - created).total_seconds() / 60
        if duration > 0 and rid is not None:
            records.append(Record(rid, created, delivered, _distance(distance), duration))
    return records


class ETAEngine:
    def __init__(self, train, calibration, use_time=False):
        calibration = [r for r in calibration if _screen(r)]
        if len(calibration) < 30:
            raise ValueError('Insufficient screened calibration records')
        self._fit(train, use_time)
        residuals = [r.minutes - self.point(r.restaurant_id, r.distance, r.created) for r in calibration]
        self._set_calibration(residuals)

    def _fit(self, train, use_time):
        train = [r for r in train if _screen(r)]
        if len(train) < 50:
            raise ValueError('Insufficient screened training records')
        self.use_time = use_time
        self.train_count = len(train)
        self.global_eta = median([r.minutes for r in train])
        groups = [defaultdict(list) for _ in range(5)]
        for r in train:
            rid, slab, period = r.restaurant_id, _slab(r.distance), _period(r.created)
            groups[0][rid].append(r.minutes)
            groups[3][(rid, period)].append(r.minutes)
            if slab is not None:
                groups[1][slab].append(r.minutes)
                groups[2][(rid, slab)].append(r.minutes)
                groups[4][(rid, slab, period)].append(r.minutes)
        self.groups = [{k: (len(v), median(v)) for k, v in g.items()} for g in groups]

    def _set_calibration(self, residuals):
        if len(residuals) < 30:
            raise ValueError('Insufficient out-of-sample calibration residuals')
        self.calibration_count = len(residuals)
        self.residual_low = _quantile(residuals, .10)
        self.residual_high = _quantile(residuals, .90)

    @classmethod
    def _point_model(cls, train, use_time=False):
        engine = cls.__new__(cls)
        engine._fit(train, use_time)
        return engine

    def _estimate(self, index, key, fallback):
        n, med = self.groups[index].get(key, (0, 0))
        if n < 10:
            return fallback
        w = n / (n + 15)
        return w * med + (1 - w) * fallback

    def point(self, restaurant_id, distance_km=None, at=None):
        at = at or datetime.now(timezone.utc)
        slab, period = _slab(distance_km), _period(at)
        rid = restaurant_id
        base = self._estimate(0, rid, self.global_eta)
        eta = base
        if slab is not None:
            shared = self._estimate(1, slab, self.global_eta)
            eta = self._estimate(2, (rid, slab), base + shared - self.global_eta)
        if self.use_time:
            eta += self._estimate(3, (rid, period), base) - base
            if slab is not None:
                eta = self._estimate(4, (rid, slab, period), eta)
        return max(5, eta)

    def predict(self, restaurant_id, distance_km=None, at=None):
        point = self.point(restaurant_id, distance_km, at)
        low = max(5, 5 * floor(min(point, point + self.residual_low) / 5))
        high = max(low + 5, 5 * ceil(max(point, point + self.residual_high) / 5))
        count = self.groups[0].get(restaurant_id, (0, 0))[0]
        return {'restaurant_id': restaurant_id, 'eta_minutes': round(point, 1),
                'eta_min': low, 'eta_max': high, 'restaurant_train_orders': count,
                'distance_used': _slab(distance_km) is not None,
                'source': 'restaurant' if count >= 10 else 'shared_baseline',
                'model': 'restaurant_distance_time' if self.use_time else 'restaurant_distance',
                'experimental': True,
                'calibration_method': getattr(self, 'calibration_method', 'held_out_split')}


def _split(records, fractions):
    records = sorted(records, key=lambda r: r.created)
    if len(records) < 100:
        raise ValueError('Insufficient history')
    cutoffs = [records[int(len(records) * f)].created for f in fractions]
    return records, cutoffs


def build_eta_engine(session=None, use_time=False, as_of=None):
    """Final internal model: all screened history completed by as_of.

    Use rolling, chronological weekly predictions over the latest 90 days to
    estimate residual quantiles. Each weekly point model only sees orders
    completed before that week's cutoff. Fall back to chronological 80/20
    calibration if fewer than 30 recent residuals are available. Final refit
    includes the calibration-era orders; interval transfer is approximate,
    not a guarantee of coverage for the refitted model or live orders.
    """
    as_of = _utc(as_of or datetime.now(timezone.utc))
    records = [r for r in load_records(session)
               if r.created < as_of and r.delivered <= as_of]
    screened = [r for r in records if _screen(r)]
    residuals = []
    start = as_of - timedelta(days=90)
    while start < as_of:
        end = min(start + timedelta(days=7), as_of)
        train = [r for r in screened if r.created < start and r.delivered < start]
        test = [r for r in screened if start <= r.created < end]
        if len(train) >= 50 and test:
            point_model = ETAEngine._point_model(train, use_time)
            residuals.extend(r.minutes - point_model.point(r.restaurant_id, r.distance, r.created)
                             for r in test)
        start = end
    method = 'rolling_90_day_weekly'
    if len(residuals) < 30:
        records, (cutoff,) = _split(records, (.8,))
        train = [r for r in screened if r.created < cutoff and r.delivered < cutoff]
        calibration = [r for r in screened if r.created >= cutoff]
        point_model = ETAEngine._point_model(train, use_time)
        residuals = [r.minutes - point_model.point(r.restaurant_id, r.distance, r.created)
                     for r in calibration]
        method = 'chronological_80_20_fallback'
    engine = ETAEngine._point_model(screened, use_time)
    engine._set_calibration(residuals)
    engine.calibration_method = method
    engine.as_of = as_of
    return engine


def evaluate_eta_engine(session=None):
    """60/20/20 time split; completed-before-cutoff training/calibration.
    Candidate filtering is conditional and not a guarantee of clean data.
    Previously examined latest test period is not a fresh external holdout.
    """
    records, (a, b) = _split(load_records(session), (.6, .8))
    train = [r for r in records if r.created < a and r.delivered < a]
    calibration = [r for r in records if a <= r.created < b and r.delivered < b]
    all_test = [r for r in records if r.created >= b]
    screened_test = [r for r in all_test if _screen(r)]
    if not screened_test:
        raise ValueError('No screened testing records')
    print('\n========== ETA V1 RANGE EVALUATION ==========')
    print('Train:', sum(_screen(r) for r in train), '| Calibration:', sum(_screen(r) for r in calibration))
    print('Test screened:', len(screened_test), '| All positive test:', len(all_test))
    results = {}
    for use_time in (False, True):
        engine = ETAEngine(train, calibration, use_time)
        name = 'Restaurant + Distance' + (' + Time' if use_time else '')
        print('\nModel:', name)
        results[name] = {}
        for label, dataset in [('Screened', screened_test), ('All positive', all_test)]:
            errors, widths, covered = [], [], []
            for r in dataset:
                p = engine.predict(r.restaurant_id, r.distance, r.created)
                errors.append(p['eta_minutes'] - r.minutes)
                widths.append(p['eta_max'] - p['eta_min'])
                covered.append(p['eta_min'] <= r.minutes <= p['eta_max'])
            stats = {'mae': round(sum(abs(e) for e in errors)/len(errors), 2),
                     'bias': round(sum(errors)/len(errors), 2),
                     'rmse': round(sqrt(sum(e*e for e in errors)/len(errors)), 2),
                     'coverage_pct': round(100*sum(covered)/len(covered), 2),
                     'median_range_width': median(widths)}
            results[name][label] = stats
            print(label, stats)
    print('Experimental intervals: empirical residuals on screened calibration data, not guaranteed coverage.')
    return results


def preview_restaurant_etas(session=None, distance_km=3, use_time=False):
    from models import Restaurant
    if session is None:
        from models import db
        session = db.session
    engine = build_eta_engine(session, use_time)
    names = dict(session.query(Restaurant.id, Restaurant.name).all())
    print('\n========== INTERNAL ETA V1 PREVIEW ==========')
    print('Example customer distance:', distance_km, 'km | Train:', engine.train_count,
          '| Calibration:', engine.calibration_count)
    output = []
    for rid, name in sorted(names.items()):
        p = engine.predict(rid, distance_km)
        output.append(dict(p, restaurant_name=name))
        print(f"{name}: {p['eta_min']}–{p['eta_max']} min | point {p['eta_minutes']} | n={p['restaurant_train_orders']} | {p['source']}")
    print('Calibration:', engine.calibration_method)
    print('Internal preview only; not a customer-facing ETA.')
    return output
