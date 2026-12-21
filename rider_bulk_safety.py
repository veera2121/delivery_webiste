"""Pure validation helpers for the native delivery APIs; timestamps use naive UTC."""
from datetime import datetime, timedelta, timezone
from math import isfinite
import os

GPS_MAX_AGE_SECONDS = 45
GPS_MAX_ACCURACY_METERS = 100
GPS_MAX_FUTURE_SECONDS = 5

def strict_sessions():
    return os.getenv("RIDER_SESSION_REQUIRED", "1") != "0"

def valid_coords(lat, lng):
    try:
        return (not isinstance(lat, bool) and not isinstance(lng, bool)
                and isfinite(float(lat)) and isfinite(float(lng))
                and abs(float(lat)) <= 90 and abs(float(lng)) <= 180)
    except (TypeError, ValueError, OverflowError):
        return False

def parse_location(data, now, require_metadata=False, reject_mocked=True):
    lat, lng = data.get("latitude"), data.get("longitude")
    if not valid_coords(lat, lng):
        raise ValueError("Invalid GPS coordinates.")
    accuracy = data.get("accuracy_m")
    captured = data.get("captured_at")
    mocked = data.get("is_mocked")
    if require_metadata and (accuracy is None or captured is None or mocked is None):
        raise ValueError("Update your delivery app and retry GPS.")
    if mocked is not None and type(mocked) is not bool:
        raise ValueError("Invalid GPS metadata.")
    if reject_mocked and mocked is True:
        raise ValueError("Mock location is not allowed.")
    if accuracy is not None:
        if isinstance(accuracy, bool):
            raise ValueError("Invalid GPS accuracy.")
        try:
            accuracy = float(accuracy)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Invalid GPS accuracy.")
        if not isfinite(accuracy) or not 0 <= accuracy <= GPS_MAX_ACCURACY_METERS:
            raise ValueError("GPS accuracy is too low. Move to an open area.")
    if captured is None:
        stamp = now
    else:
        if not isinstance(captured, str) or len(captured) > 64:
            raise ValueError("Invalid GPS timestamp.")
        try:
            stamp = datetime.fromisoformat(captured.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("GPS timestamp must include timezone.")
            stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, TypeError, OverflowError):
            raise ValueError("Invalid GPS timestamp.")
        if not now - timedelta(seconds=GPS_MAX_AGE_SECONDS) <= stamp <= now + timedelta(seconds=GPS_MAX_FUTURE_SECONDS):
            raise ValueError("GPS position is stale or device clock is incorrect.")
    return float(lat), float(lng), min(stamp, now)

def gps_fresh(rider, now, max_age_seconds=90):
    return bool(valid_coords(rider.latitude, rider.longitude)
                and rider.last_seen
                and now - timedelta(seconds=max_age_seconds) <= rider.last_seen <= now)
