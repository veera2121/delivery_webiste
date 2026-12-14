# RucHiGo in-process ML cache (no final recommendation caching).
from functools import lru_cache
from threading import RLock
from time import monotonic

from flask import current_app
from sklearn.feature_extraction.text import TfidfVectorizer

from ai_ml.preprocessing import prepare_training_data

TRAINING_TTL_SECONDS = 300
_lock = RLock()
_training = None
_training_app = None
_loaded_at = None
_training_hits = 0
_training_misses = 0


def get_cached_training_data(force_refresh=False):
    global _training, _training_app, _loaded_at
    global _training_hits, _training_misses

    app = current_app._get_current_object()
    with _lock:
        valid = (
            _training is not None
            and _training_app is app
            and monotonic() - _loaded_at < TRAINING_TTL_SECONDS
        )
        if valid and not force_refresh:
            _training_hits += 1
        else:
            _training_misses += 1
            # Do not serve expired data if a refresh fails.
            _training = None
            _training_app = None
            _loaded_at = None
            data = prepare_training_data()
            _training = data.copy(deep=True)
            _training_app = app
            _loaded_at = monotonic()
        return _training.copy(deep=True)


@lru_cache(maxsize=16)
def _fit_content_matrix(features):
    # The ordered tuple is the exact feature input; menu edits change the key.
    return TfidfVectorizer(
        analyzer="char_wb",
        ngram_range=(2, 4),
        sublinear_tf=True,
    ).fit_transform(features)


def get_cached_content_matrix(features):
    # Consumers must treat the returned sparse matrix as read-only.
    return _fit_content_matrix(tuple(features))


def clear_ml_cache():
    global _training, _training_app, _loaded_at
    global _training_hits, _training_misses
    with _lock:
        _training = None
        _training_app = None
        _loaded_at = None
        _training_hits = 0
        _training_misses = 0
        _fit_content_matrix.cache_clear()


def get_ml_cache_stats():
    with _lock:
        info = _fit_content_matrix.cache_info()
        return {
            "training_hits": _training_hits,
            "training_misses": _training_misses,
            "training_age_seconds": (
                round(monotonic() - _loaded_at, 2)
                if _loaded_at is not None else None
            ),
            "feature_hits": info.hits,
            "feature_misses": info.misses,
            "feature_entries": info.currsize,
            "feature_max_entries": info.maxsize,
        }
