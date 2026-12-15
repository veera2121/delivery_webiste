"""Historical ETA V2 with clean-data live training. Read-only.
Suspicious history is excluded from live fitting and calibration, never deleted.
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
    # Original duration-only screen, retained for historical comparisons.
    return 5 <= r.minutes <= 180


# Provisional training-data screen established by the production audit.
# This is NOT the restaurant delivery radius or a promised delivery time.
MAX_TRAINING_DISTANCE_KM = 20.0


def _clean_training_record(r):
    distance = _distance(r.distance)
    return (_screen(r) and distance is not None
            and distance <= MAX_TRAINING_DISTANCE_KM)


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
        # Central residual interval; a typical range, not a delivery promise.
        # Keep the existing wider interval unchanged.
        self.typical_residual_low = _quantile(residuals, .25) if len(residuals) >= 50 else None
        self.typical_residual_high = _quantile(residuals, .75) if len(residuals) >= 50 else None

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
        result = {'restaurant_id': restaurant_id, 'eta_minutes': round(point, 1),
                'eta_min': low, 'eta_max': high, 'restaurant_train_orders': count,
                'distance_used': _slab(distance_km) is not None,
                'source': 'restaurant' if count >= 10 else 'shared_baseline',
                'model': 'restaurant_distance_time' if self.use_time else 'restaurant_distance',
                'experimental': True,
                'calibration_method': getattr(self, 'calibration_method', 'held_out_split'),
                'training_quality_filter': getattr(self, 'training_quality_filter', 'duration_only_baseline')}
        distance = _distance(distance_km)
        if (getattr(self, 'training_quality_filter', None) == 'duration_5_180_min_distance_gt0_le20_km'
                and distance is not None and distance <= MAX_TRAINING_DISTANCE_KM
                and self.typical_residual_low is not None):
            # Include the central prediction, round outward, and retain the
            # wider interval as the outer bound. No fixed artificial cap.
            typical_low = max(low, 5 * floor(min(point, point + self.typical_residual_low) / 5))
            typical_high = min(high, 5 * ceil(max(point, point + self.typical_residual_high) / 5))
            if typical_high > typical_low:
                result.update(typical_eta_min=typical_low,
                              typical_eta_max=typical_high,
                              typical_range_method='central_50pct_residuals')
        return result


def _split(records, fractions):
    records = sorted(records, key=lambda r: r.created)
    if len(records) < 100:
        raise ValueError('Insufficient history')
    cutoffs = [records[int(len(records) * f)].created for f in fractions]
    return records, cutoffs


def build_eta_engine(session=None, use_time=False, as_of=None):
    """Live V2 model: all quality-screened history completed by as_of.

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
    # Both live training and all calibration folds use the same quality screen.
    # Do not infer/correct suspicious distances or change historical orders.
    screened = [r for r in records if _clean_training_record(r)]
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
        _, (cutoff,) = _split(screened, (.8,))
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
    engine.history_count = len(records)
    engine.excluded_count = len(records) - len(screened)
    engine.training_quality_filter = 'duration_5_180_min_distance_gt0_le20_km'
    return engine


def evaluate_eta_engine(session=None):
    """Original duration-only baseline for offline comparisons (not the live clean model).
    60/20/20 time split; completed-before-cutoff training/calibration.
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


def evaluate_typical_eta(session=None, restaurant_id=8, days=30, as_of=None):
    """Compare both ranges on the same chronological test. No database writes.

    Fit/calibrate only on orders completed before the test starts. Previously
    examined periods are exploratory, not an independent deployment holdout.
    The filtered dataset excludes unreliable durations and distances; coverage
    is also reported on all positive durations with valid distances.
    """
    if days <= 0:
        raise ValueError('days must be positive')
    as_of = _utc(as_of or datetime.now(timezone.utc))
    cutoff = as_of - timedelta(days=days)
    engine = build_eta_engine(session=session, as_of=cutoff, use_time=False)
    records = [r for r in load_records(session)
               if cutoff <= r.created < as_of and r.delivered <= as_of]
    valid_distance = [r for r in records if r.distance is not None
                      and 0 < r.distance <= MAX_TRAINING_DISTANCE_KM]
    clean = [r for r in valid_distance if _clean_training_record(r)]
    groups = {'clean_all': clean, 'valid_distance_all_durations': valid_distance,
              'clean_above_12_km': [r for r in clean if r.distance > 12],
              'clean_restaurant': [r for r in clean if r.restaurant_id == restaurant_id]}
    print('Training:', engine.train_count, '| Calibration:', engine.calibration_count)
    print('Test cutoff:', cutoff, '| as_of:', as_of)
    print('Positive test:', len(records), '| clean:', len(clean))
    output = {}
    for name, rows in groups.items():
        predictions = [(r, engine.predict(r.restaurant_id, r.distance, r.created)) for r in rows]
        available = [(r, p) for r, p in predictions if 'typical_eta_min' in p]
        print('\n', name, '| records:', len(rows), '| typical available:', len(available))
        output[name] = {'n': len(rows), 'typical_available': len(available)}
        for label, lo, hi in [('wide', 'eta_min', 'eta_max'),
                              ('typical', 'typical_eta_min', 'typical_eta_max')]:
            # Compare on the identical set of orders.
            n = len(available)
            if not n:
                continue
            stats = {'n': n,
                     'coverage_pct': round(100 * sum(p[lo] <= r.minutes <= p[hi] for r,p in available)/n, 2),
                     'late_pct': round(100 * sum(r.minutes > p[hi] for r,p in available)/n, 2),
                     'early_pct': round(100 * sum(r.minutes < p[lo] for r,p in available)/n, 2),
                     'median_width': median([p[hi]-p[lo] for _,p in available])}
            output[name][label] = stats
            print(label, stats)
    return output
