"""Per-worker RucHiGo training cache; no final recommendation caching.

Only historical preprocessing is cached. Current menus, recommendation
scoring, customer identity, favourites, and ETA retain their own logic.
"""
from functools import lru_cache
from threading import Event, RLock, Thread
from time import monotonic
from weakref import WeakKeyDictionary
import os

from flask import current_app, has_app_context, request

TRAINING_TTL_SECONDS = 300
TRAINING_REFRESH_AHEAD_SECONDS = 270
TRAINING_MAX_STALE_SECONDS = 360  # at most 60 seconds beyond the old TTL
TRAINING_RETRY_SECONDS = 15
TRAINING_WAIT_SECONDS = 15

_lock = RLock()
_states = WeakKeyDictionary()


class _Refresh:
    def __init__(self):
        self.done = Event()
        self.error = None


class _State:
    def __init__(self):
        self.training = None
        self.loaded_at = None
        self.job = None
        self.retry_after = 0.0
        self.last_error = None
        self.hits = 0
        self.misses = 0
        self.stale_hits = 0
        self.failures = 0
        self.successes = 0
        self.waits = 0
        self.last_refresh_ms = None


def _state_for(app):
    # Caller holds _lock. App identity is the isolation boundary, as before.
    state = _states.get(app)
    if state is None:
        state = _State()
        _states[app] = state
    return state


def _age(state, now):
    return max(0.0, now - state.loaded_at) if state.loaded_at is not None else float("inf")


def _reserve(state, now, *, force=False):
    if state.job is not None or (not force and now < state.retry_after):
        return None
    job = _Refresh()
    state.job = job
    state.misses += 1
    return job


def _log(message):
    print(f"[ML CACHE] pid={os.getpid()} {message}", flush=True)


def _finish(app, state, job, *, snapshot=None, error=None, elapsed=None):
    with _lock:
        # An explicit clear/app reset invalidates any old in-flight result.
        if _states.get(app) is state and state.job is job:
            state.job = None
            state.last_refresh_ms = elapsed
            if error is None:
                state.training = snapshot
                state.loaded_at = monotonic()
                state.retry_after = 0.0
                state.last_error = None
                state.successes += 1
            else:
                state.failures += 1
                state.last_error = error
                state.retry_after = monotonic() + TRAINING_RETRY_SECONDS
                # Retain last good snapshot; callers enforce maximum age.
        job.error = error
    job.done.set()


def prepare_training_data():
    # Keep the optional ML imports out of Flask startup and flask shell.
    from ai_ml.preprocessing import prepare_training_data as prepare
    return prepare()


def _refresh(app, state, job, reason, *, isolated=True):
    # Never hold the cache lock while querying or preparing training data.
    # Use an independent app context/session for read-only historical ML.
    started = monotonic()
    _log(f"refresh_start reason={reason}")
    try:
        if isolated:
            with app.app_context():
                snapshot = prepare_training_data().copy(deep=True)
        else:
            # A synchronous cold/forced call already owns an app context.
            # Preserve its original SQLAlchemy session/transaction.
            snapshot = prepare_training_data().copy(deep=True)
        rows = len(snapshot)
    except Exception as exc:
        elapsed = round((monotonic() - started) * 1000, 1)
        _finish(app, state, job, error=type(exc).__name__, elapsed=elapsed)
        app.logger.exception("ML training cache refresh failed")
        _log(f"refresh_failed reason={reason} retry_in={TRAINING_RETRY_SECONDS}s")
        return
    _finish(app, state, job, snapshot=snapshot, elapsed=round((monotonic() - started) * 1000, 1))
    _log(f"refresh_ready reason={reason} rows={rows} ms={(monotonic() - started) * 1000:.1f}")


def _launch(app, state, job, reason):
    try:
        # RucHiGo monkey-patches gevent before importing SQLAlchemy.
        # Keep its database work on the cooperative worker hub instead of
        # moving the shared DB engine into an unrelated native thread.
        try:
            from gevent import monkey, spawn_later
            cooperative = monkey.is_module_patched("threading")
        except ImportError:
            cooperative = False
        if cooperative:
            spawn_later(0.01, _refresh, app, state, job, reason)
        else:
            Thread(
                target=_refresh, args=(app, state, job, reason),
                name="ruchigo-ml-refresh", daemon=True,
            ).start()
    except Exception as exc:
        _finish(app, state, job, error=type(exc).__name__)
        app.logger.exception("Could not schedule ML cache refresh")


def warm_training_cache(app, *, allow_cold=True):
    """Schedule at most one refresh per app/process; never wait here."""
    now = monotonic()
    with _lock:
        state = _state_for(app)
        if state.training is None and not allow_cold:
            return False
        if _age(state, now) < TRAINING_REFRESH_AHEAD_SECONDS:
            return False
        reason = "warmup" if state.training is None else "refresh_ahead"
        job = _reserve(state, now)
    if job is None:
        return False
    _launch(app, state, job, reason)
    return True


def register_ml_cache_warmup(app):
    """Worker-local request-triggered warm-up, not import/shell-time work.

    This avoids starting background jobs in a pre-fork master or flask shell.
    A first version/device request can warm the worker before Home arrives.
    """
    key = "ruchigo_ml_cache_warmup_v2"
    if app.extensions.get(key):
        return
    app.extensions[key] = True
    paths = {
        "/api/app/home",
        "/api/app/version-policy",
        "/api/app/register-device",
        "/api/app/ml/recommendations",
    }

    @app.before_request
    def _ml_warm_on_app_traffic():
        if request.path in paths and request.method in {"GET", "POST"}:
            try:
                warm_training_cache(
                    app,
                    allow_cold=request.path in {
                        "/api/app/version-policy", "/api/app/register-device",
                    },
                )
            except Exception:
                app.logger.exception("Optional ML cache warm-up failed")


def get_cached_training_data(force_refresh=False):
    """Maintain existing API; cold/forced loads wait for a complete snapshot.

    Normal hits return an independent deep copy. At soft expiry we can serve
    the last valid snapshot for at most 60 extra seconds during refresh.
    An explicit force_refresh never returns a stale snapshot or ignores an
    error. A truly cold Home request still waits, preserving its ML results.
    """
    app = current_app._get_current_object()
    while True:
        now = monotonic()
        with _lock:
            state = _state_for(app)
            age = _age(state, now)
            if (
                not force_refresh
                and state.training is not None
                and age < TRAINING_MAX_STALE_SECONDS
            ):
                state.hits += 1
                if age >= TRAINING_TTL_SECONDS:
                    state.stale_hits += 1
                job = _reserve(state, now) if age >= TRAINING_REFRESH_AHEAD_SECONDS else None
                data = state.training.copy(deep=True)
                action = "serve"
            elif state.job is not None:
                job = state.job
                state.waits += 1
                action = "wait"
            else:
                job = _reserve(state, now, force=force_refresh)
                if job is None:
                    raise RuntimeError("ML training refresh temporarily unavailable")
                action = "build"

        if action == "serve":
            if job is not None:
                _launch(app, state, job, "refresh_ahead")
            return data

        if action == "build":
            # Do one complete build when there is no usable data or a
            # caller explicitly forces freshness, just as in the old API.
            _refresh(
                app, state, job,
                "forced" if force_refresh else "cold_or_hard_expired",
                isolated=False,
            )
        elif not job.done.wait(timeout=TRAINING_WAIT_SECONDS):
            raise RuntimeError("ML training refresh timed out")

        if job.error is not None:
            raise RuntimeError(f"ML training refresh failed: {job.error}")
        with _lock:
            if _states.get(app) is state and state.training is not None:
                return state.training.copy(deep=True)
        # Cache cleared during refresh; re-evaluate under the new generation.


@lru_cache(maxsize=16)
def _fit_content_matrix(features):
    # The ordered tuple is the exact feature input; menu edits change the key.
    from sklearn.feature_extraction.text import TfidfVectorizer
    return TfidfVectorizer(
        analyzer="char_wb",
        ngram_range=(2, 4),
        sublinear_tf=True,
    ).fit_transform(features)


def get_cached_content_matrix(features):
    # Consumers must treat the returned sparse matrix as read-only.
    return _fit_content_matrix(tuple(features))


def clear_ml_cache():
    with _lock:
        _states.clear()
        _fit_content_matrix.cache_clear()


def get_ml_cache_stats():
    with _lock:
        if has_app_context():
            state = _states.get(current_app._get_current_object())
        elif len(_states) == 1:
            state = next(iter(_states.values()))
        else:
            state = None
        state = state or _State()
        info = _fit_content_matrix.cache_info()
        return {
            "training_hits": state.hits,
            "training_misses": state.misses,
            "training_age_seconds": (
                round(_age(state, monotonic()), 2) if state.loaded_at is not None else None
            ),
            "feature_hits": info.hits,
            "feature_misses": info.misses,
            "feature_entries": info.currsize,
            "feature_max_entries": info.maxsize,
            "training_stale_hits": state.stale_hits,
            "training_refreshes": state.successes,
            "training_refresh_failures": state.failures,
            "training_waits": state.waits,
            "refresh_in_progress": state.job is not None,
            "last_refresh_ms": state.last_refresh_ms,
            "training_ttl_seconds": TRAINING_TTL_SECONDS,
            "training_max_age_seconds": TRAINING_MAX_STALE_SECONDS,
            "pid": os.getpid(),
        }
