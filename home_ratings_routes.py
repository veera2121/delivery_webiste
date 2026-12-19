"""Public, location-scoped aggregate ratings for Flutter Home cards.

No customer data, review text, writes, or process-wide cache.
The detailed reviews and item-rating endpoints remain registered separately.
"""
from time import perf_counter

from flask import Blueprint, jsonify, request
from sqlalchemy import text

from extensions import db

home_ratings_bp = Blueprint("home_ratings", __name__)
MAX_STORES = 50
MAX_ID = 2147483647


def _positive_id(raw):
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit() or len(raw) > 10:
        raise ValueError("IDs must be positive integers.")
    value = int(raw)
    if not 0 < value <= MAX_ID:
        raise ValueError("IDs must be positive integers.")
    return value


def _ids(raw):
    if raw == "":
        return set()
    # Bound both raw work and SQL parameter count, including duplicates.
    if len(raw) > MAX_STORES * 11:
        raise ValueError("Too many restaurant IDs.")
    parts = raw.split(",")
    if len(parts) > MAX_STORES:
        raise ValueError("Too many restaurant IDs.")
    return {_positive_id(part.strip()) for part in parts}


def _in_params(ids):
    # Only parameter NAMES are interpolated; values are always bound.
    ids = sorted(ids)
    params = {f"store{i}": value for i, value in enumerate(ids)}
    return ", ".join(":" + key for key in params), params


def _ratings_summary(session, location_id, restaurant_ids, item_restaurant_ids):
    restaurant_ratings = {
        str(rid): {"rating": None, "review_count": 0}
        for rid in sorted(restaurant_ids)
    }
    item_ratings = {str(rid): {} for rid in sorted(item_restaurant_ids)}
    names_by_store = {str(rid): {} for rid in sorted(item_restaurant_ids)}
    if restaurant_ids:
        placeholders, params = _in_params(restaurant_ids)
        rows = session.execute(text(f"""
            SELECT rr.restaurant_id, AVG(rr.rating), COUNT(rr.id)
            FROM restaurant_reviews AS rr
            JOIN restaurant AS r ON r.id = rr.restaurant_id
            WHERE rr.restaurant_id IN ({placeholders})
              AND rr.location_id = :location
              AND r.delivery_location_id = :location
              AND rr.moderation_status = 'visible'
            GROUP BY rr.restaurant_id
        """), {**params, "location": location_id})
        for rid, avg, count in rows:
            if avg is not None and count > 0:
                restaurant_ratings[str(rid)] = {
                    "rating": round(float(avg), 1), "review_count": int(count),
                }

    if item_restaurant_ids:
        placeholders, params = _in_params(item_restaurant_ids)
        rows = session.execute(text(f"""
            SELECT ir.restaurant_id, ir.menu_item_id, AVG(ir.rating), COUNT(ir.id)
            FROM menu_item_reviews AS ir
            JOIN menu_items AS mi
                ON mi.id = ir.menu_item_id AND mi.restaurant_id = ir.restaurant_id
            JOIN restaurant AS r ON r.id = ir.restaurant_id
            WHERE ir.restaurant_id IN ({placeholders})
              AND ir.location_id = :location
              AND r.delivery_location_id = :location
              AND ir.moderation_status = 'visible'
            GROUP BY ir.restaurant_id, ir.menu_item_id
        """), {**params, "location": location_id})
        for rid, item_id, avg, count in rows:
            if avg is not None and count > 0:
                item_ratings[str(rid)][str(item_id)] = {
                    "rating": round(float(avg), 1), "review_count": int(count),
                }

        # Include only exact names unique across the entire current store
        # menu, even when an unrated item shares that name.
        rated_stores = {int(rid) for rid, ratings in item_ratings.items() if ratings}
        if rated_stores:
            placeholders, params = _in_params(rated_stores)
            rows = session.execute(text(f"""
                SELECT mi.restaurant_id, mi.name, MIN(mi.id)
                FROM menu_items AS mi
                JOIN restaurant AS r ON r.id = mi.restaurant_id
                WHERE mi.restaurant_id IN ({placeholders})
                  AND r.delivery_location_id = :location
                GROUP BY mi.restaurant_id, mi.name
                HAVING COUNT(mi.id) = 1
            """), {**params, "location": location_id})
            for rid, name, item_id in rows:
                if name and str(item_id) in item_ratings[str(rid)]:
                    names_by_store[str(rid)][name] = int(item_id)

    return dict(
        success=True, location_id=location_id,
        restaurant_ratings=restaurant_ratings, item_ratings=item_ratings,
        menu_item_ids_by_name=names_by_store,
    )


@home_ratings_bp.get("/api/app/home/ratings")
def api_home_ratings():
    started = perf_counter()
    try:
        location_id = _positive_id(request.args.get("location_id", "").strip())
        restaurant_ids = _ids(request.args.get("restaurant_ids", ""))
        item_restaurant_ids = _ids(request.args.get("item_restaurant_ids", ""))
        if len(restaurant_ids | item_restaurant_ids) > MAX_STORES:
            raise ValueError("At most 50 distinct restaurant IDs per request.")
    except ValueError as exc:
        return jsonify(success=False, message=str(exc)), 400

    result = _ratings_summary(db.session, location_id, restaurant_ids, item_restaurant_ids)
    print(
        f"[HOME RATINGS PERF] location={location_id} "
        f"restaurants={len(restaurant_ids)} item_stores={len(item_restaurant_ids)} "
        f"time={(perf_counter() - started) * 1000:.1f}ms"
    )
    response = jsonify(result)
    # Review moderation changes are reflected on the next request.
    response.headers["Cache-Control"] = "no-store"
    return response
