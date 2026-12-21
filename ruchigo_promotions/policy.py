"""Pure campaign scheduling/rotation rules; no dependency on Flask."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import hashlib

IST = ZoneInfo("Asia/Kolkata")
DEFAULT_PRICES = {
    (1, "exclusive"): {1: 99, 7: 499, 15: 899, 30: 1499},
    (2, "exclusive"): {1: 59, 7: 299, 15: 549, 30: 999},
    (2, "rotation"): {1: 39, 7: 199, 15: 349, 30: 649},
}


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_ist(value):
    value = datetime.fromisoformat(value)
    if value.tzinfo is not None:
        raise ValueError("Enter a local date and time in IST.")
    return value.replace(tzinfo=IST).astimezone(timezone.utc).replace(tzinfo=None)


def ist_value(value, fmt="%Y-%m-%dT%H:%M"):
    return value.replace(tzinfo=timezone.utc).astimezone(IST).strftime(fmt)


def campaign_status(c, now):
    if c.archived:
        return "Archived"
    if c.ends_at <= now:
        return "Expired"
    if not c.enabled:
        return "Paused"
    if c.payment_status != "paid":
        return "Unpaid"
    if c.starts_at > now:
        return "Scheduled"
    return "Active"


def is_live(c, now):
    return campaign_status(c, now) == "Active"


def overlapping(a_start, a_end, b_start, b_end):
    return a_start < b_end and b_start < a_end


def booking_error(candidate, existing, location_ids, max_rotation=3):
    """Only enabled, paid, non-archived campaigns reserve inventory.

    Date ranges are half-open: [start, end). Count concurrent intervals
    rather than merely the number of campaigns sharing any part of a range.
    """
    if candidate.archived or not candidate.enabled or candidate.payment_status != "paid":
        return None
    for location_id in location_ids:
        relevant = [
            c for c in existing
            if c.id != candidate.id and c.slot == candidate.slot
            and not c.archived and c.enabled and c.payment_status == "paid"
            and location_id in c.location_ids
            and overlapping(candidate.starts_at, candidate.ends_at, c.starts_at, c.ends_at)
        ]
        if candidate.mode == "exclusive" and relevant:
            return (location_id, "An existing paid booking overlaps this exclusive slot.")
        if any(c.mode == "exclusive" for c in relevant):
            return (location_id, "This slot is reserved exclusively for an overlapping period.")
        if candidate.mode == "rotation":
            events = [(candidate.starts_at, 1), (candidate.ends_at, -1)]
            for c in relevant:
                events.extend([
                    (max(candidate.starts_at, c.starts_at), 1),
                    (min(candidate.ends_at, c.ends_at), -1),
                ])
            count = 0
            # End (-1) before start (+1) when timestamps are equal.
            for _, delta in sorted(events):
                count += delta
                if count > max_rotation:
                    return (location_id, f"Maximum {max_rotation} concurrent rotation campaigns reached.")
    return None


def choose_campaign(candidates, order_pk, slot, location_id, previous_id=None):
    """Stable existing assignment; uniformly distributed deterministic new choices."""
    candidates = sorted(candidates, key=lambda c: c.id)
    if not candidates:
        return None
    exclusive = [c for c in candidates if c.mode == "exclusive"]
    pool = exclusive or candidates
    for c in pool:
        if c.id == previous_id:
            return c
    digest = hashlib.sha256(f"ruchigo-promo-v1:{order_pk}:{slot}:{location_id}".encode()).digest()
    return pool[int.from_bytes(digest[:8], "big") % len(pool)]
