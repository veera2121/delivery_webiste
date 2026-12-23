"""RucHiGo category browsing: read-only, location/service scoped, five items/page."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import re
import unicodedata

PAGE_SIZE = 5
ENDPOINT = "rg_home_category_feed_v1"
ROUTE = "/api/app/home/category-items/v1"
SERVICES = {"restaurant", "bakery", "grocery"}
from home_category_mapping import SECTION_MAP as SECTIONS, register_category_mapping


def norm(value):
    return str(value or "").strip().casefold()


def words(value):
    # Whole words only: 'rice' must not match 'price'. Simple plurals cover
    # the existing Biryani/Biryanis, Curry/Curries menu labels.
    tokens = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", norm(value)), re.UNICODE)
    return tuple(t[:-3] + "y" if len(t) > 4 and t.endswith("ies") else
                 t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t
                 for t in tokens)


# RUCHIGO_CATEGORY_SPACING_V2: match complete normalized words/phrases
# with or without separators, never arbitrary substrings of a word.
def compact_words(tokens):
    return "".join(tokens)


def category_matches(raw, labels, *, grocery=False):
    for segment in [str(raw or ""), *str(raw or "").split(",")]:
        candidate = words(segment)
        if not candidate:
            continue
        for label in labels:
            target = compact_words(words(label))
            if not target:
                continue
            # Friedrice / Fried Rice / Fried-Rice all compare identically.
            if compact_words(candidate) == target:
                return True
            if grocery:
                # Grocery continues to match the full category (or one
                # comma-separated category), not a broader product phrase.
                continue
            # Food/bakery can match a complete contiguous word span, as before.
            # "Egg Fried Rice" matches Friedrice; "Price" cannot match Rice.
            for start in range(len(candidate)):
                phrase = ""
                for token in candidate[start:]:
                    phrase += token
                    if len(phrase) > len(target):
                        break
                    if phrase == target:
                        return True
    return False


def category_roots(rows, selected):
    """Resolve active master category IDs, preferring the exact label."""
    selected_tokens = words(selected)
    if not selected_tokens:
        return set()
    roots = {r.id for r in rows if words(r.name) == selected_tokens}
    if not roots:
        # Prefer the exact master-category label if present. Permit spelling
        # variations only inside the active, service/location-scoped rows.
        compact = compact_words(selected_tokens)
        roots = {r.id for r in rows if compact_words(words(r.name)) == compact}
    return roots


def category_labels(rows, selected):
    """Selected active location category plus its active assigned descendants."""
    roots = category_roots(rows, selected)
    if not roots:
        return set()
    selected_ids = set(roots)
    # Monotonic traversal terminates even with malformed historical cycles.
    while True:
        found = {r.id for r in rows if r.parent_id in selected_ids}
        new = found - selected_ids
        if not new:
            break
        selected_ids.update(new)
    return {r.name for r in rows if r.id in selected_ids}


# RUCHIGO_CATEGORY_CATALOG_MAPPING_V3: these two Home labels do not
# correspond to one common menu category. Keep the mapping restaurant-only.
INDIAN_BREAD_NAMES = (
    "roti", "plainroti", "butterroti", "tandooriroti", "buttertandooriroti",
    "naan", "plainnaan", "butternaan", "garlicnaan", "cheesenaan",
    "paneerpudinanaan", "kulcha", "pulka", "pulaka", "phulka",
    "chapati", "chapathi", "chappati", "chappathi",
    "parota", "parotta", "paratha",
)
TANDOORI_CHICKEN_NAMES = (
    "tandoorichicken", "tandoorichickenhalf", "tandoorichickenfull",
    "halftandoorichicken", "fulltandoorichicken",
    "chickentandoori", "chickentandoorihalf", "chickentandoorifull",
    "halfchickentandoori", "fullchickentandoori",
)


def catalog_policy(service, category):
    if service != "restaurant":
        return None
    key = compact_words(words(category))
    if key == "indianbread":
        return "indian_breads"
    if key == "tandoorichicken":
        return "tandoori_chicken"
    return None


def compact_dish_name_sql(sql_func, column):
    """Exact dish-name comparison after case, separator and size spacing cleanup."""
    value = sql_func.lower(sql_func.trim(column))
    for separator in (" ", "-", "_", "(", ")", "/", "\t", "\u00a0"):
        value = sql_func.replace(value, separator, "")
    return value


def finite_price(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def valid_coordinates(lat, lng):
    if lat is None and lng is None:
        return None, None
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Invalid coordinates") from None
    if not math.isfinite(lat) or not math.isfinite(lng) or not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise ValueError("Invalid coordinates")
    return lat, lng


def scope_signature(location, service, category, open_only, ordered_ids, can_order, lat=None, lng=None, mapping_revision=""):
    # Invalidate outstanding cursors after the matching-policy upgrade.
    data = ["category_admin_mapping_v4", norm(location), service, norm(category), bool(open_only), lat, lng, mapping_revision,
            [[rid, bool(can_order[rid])] for rid in ordered_ids]]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def page_cursor_data(scope, rid, item_id):
    return {"v": 1, "scope": scope, "rid": int(rid), "id": int(item_id)}


def parse_cursor_data(value, scope, store_ranks):
    if not isinstance(value, dict) or value.get("v") != 1:
        raise ValueError("Invalid cursor")
    if value.get("scope") != scope:
        raise LookupError("Category availability changed")
    rid, iid = value.get("rid"), value.get("id")
    if type(rid) is not int or type(iid) is not int or iid <= 0 or rid not in store_ranks:
        raise ValueError("Invalid cursor")
    return store_ranks[rid], iid


def register_home_category_feed(app, *, db, Restaurant, MenuItem, Category,
                                CategoryLocation, DeliveryLocationSettings,
                                RestaurantHomepageRanking, process_store,
                                home_item_metadata):
    from flask import request, jsonify
    from sqlalchemy import func, case, and_, or_
    from sqlalchemy.orm import noload
    from itsdangerous import URLSafeTimedSerializer, BadData
    from sqlalchemy.exc import SQLAlchemyError

    load_mapping, mapping_predicate = register_category_mapping(
        app, db=db, Restaurant=Restaurant, MenuItem=MenuItem, Category=Category,
        CategoryLocation=CategoryLocation, DeliveryLocationSettings=DeliveryLocationSettings,
        category_roots=category_roots)

    def respond(payload, status=200):
        response = jsonify(payload)
        response.status_code = status
        # Availability depends on current store/platform state; never CDN-cache.
        response.headers["Cache-Control"] = "no-store"
        return response

    def error(message, status, code="invalid_request"):
        return respond({"success": False, "code": code, "message": message}, status)

    def view():
        location = (request.args.get("location") or "").strip()
        service = norm(request.args.get("service"))
        category = (request.args.get("category") or "").strip()
        open_raw = request.args.get("open_only", "0")
        cursor = request.args.get("cursor", "")
        if (not location or len(location) > 100 or not category or len(category) > 100
                or norm(category) == "all" or service not in SERVICES
                or open_raw not in {"0", "1"} or len(cursor) > 2048):
            return error("Choose a valid location, service and category.", 400)
        open_only = open_raw == "1"
        try:
            lat, lng = valid_coordinates(request.args.get("lat"), request.args.get("lng"))
        except ValueError as exc:
            return error(str(exc), 400)

        location_rows = DeliveryLocationSettings.query.filter(
            func.lower(func.trim(DeliveryLocationSettings.location)) == norm(location)
        ).all()
        active_locations = [row for row in location_rows if row.is_active]
        if location_rows and not active_locations:
            return error("This service area is unavailable.", 404, "inactive_location")
        # Preserve Home's legacy location-name fallback when no settings row
        # exists, without ever selecting every location.
        location_ids = [row.id for row in active_locations]
        store_query = Restaurant.query.options(noload(Restaurant.categories)).filter(
            Restaurant.category_type == service,
            func.lower(func.trim(Restaurant.status)) == "active",
        )
        if location_ids:
            store_query = store_query.filter(Restaurant.delivery_location_id.in_(location_ids))
        else:
            store_query = store_query.filter(func.lower(func.trim(Restaurant.location)) == norm(location))
        stores = {r.id: r for r in store_query.all()}

        roots = set()
        if service == "grocery":
            labels = {category}  # Grocery Home exposes actual MenuItem categories.
        else:
            master = (Category.query.join(CategoryLocation, CategoryLocation.category_id == Category.id)
                      .filter(Category.is_active.is_(True),
                              func.lower(func.trim(Category.section)).in_(sorted(SECTIONS[service])),
                              func.lower(func.trim(CategoryLocation.location)) == norm(location))
                      .distinct().all())
            roots = category_roots(master, category)
            labels = category_labels(master, category)
            if not labels:
                return error("This category is no longer available in this area.", 404, "category_unavailable")

        def empty():
            if cursor:
                return error("Category availability changed. Refresh the results.", 409, "refresh_category")
            return respond({"success": True, "category": category, "service": service,
                            "location": location, "restaurants": [], "items": [],
                            "page_size": PAGE_SIZE, "next_cursor": None, "has_more": False})
        if not stores:
            return empty()

        # Available items only. Non-grocery item_type strings differ between
        # legacy restaurant/bakery rows, so service is gated by restaurant type.
        item_filters = [
            MenuItem.restaurant_id.in_(list(stores)),
            func.lower(func.trim(MenuItem.availability)) == "yes",
            MenuItem.category.isnot(None),
            MenuItem.item_type == "grocery" if service == "grocery" else MenuItem.item_type != "grocery",
        ]
        # RUCHIGO_PERSISTENT_CATEGORY_MAPPING_V4: exact, scoped, approved rules.
        try:
            config, mapping_revision = load_mapping(roots, location, service)
        except (SQLAlchemyError, ValueError):
            db.session.rollback()
            app.logger.exception("Home category mapping unavailable")
            return error("Category service temporarily unavailable.", 503, "mapping_unavailable")

        policy = catalog_policy(service, category)
        if config and config["mode"] == "replace":
            item_category_filter = mapping_predicate(config)
            matching_ids = {rid for (rid,) in db.session.query(MenuItem.restaurant_id)
                            .filter(*item_filters, item_category_filter).distinct().all()}
        elif policy == "tandoori_chicken":
            # A Tandoori menu group can contain paneer/fish/tikka. Match only
            # actual Tandoori Chicken dishes, including the half/full forms.
            item_category_filter = compact_dish_name_sql(func, MenuItem.name).in_(TANDOORI_CHICKEN_NAMES)
            matching_ids = {rid for (rid,) in db.session.query(MenuItem.restaurant_id)
                            .filter(*item_filters, item_category_filter).distinct().all()}
        else:
            # Fetch only distinct category metadata, not the full menu or photos.
            category_rows = db.session.query(MenuItem.restaurant_id, MenuItem.category).filter(*item_filters).distinct().all()
            matches = [(rid, raw) for rid, raw in category_rows
                       if category_matches(raw, labels, grocery=service == "grocery")
                       or (policy == "indian_breads" and category_matches(raw, {"Breads"}, grocery=True))]
            raw_categories = {raw for _, raw in matches}
            item_category_filter = MenuItem.category.in_(raw_categories)
            if policy == "indian_breads":
                # Tiffins and other mixed groups may contain Chapati/Parota.
                # Match those exact bread names, not the whole mixed group.
                item_category_filter = or_(item_category_filter,
                    compact_dish_name_sql(func, MenuItem.name).in_(INDIAN_BREAD_NAMES))
                matching_ids = {rid for (rid,) in db.session.query(MenuItem.restaurant_id)
                                .filter(*item_filters, item_category_filter).distinct().all()}
            else:
                matching_ids = {rid for rid, _ in matches}
        if config and config["mode"] == "extend":
            item_category_filter = or_(item_category_filter, mapping_predicate(config))
            matching_ids = {rid for (rid,) in db.session.query(MenuItem.restaurant_id)
                            .filter(*item_filters, item_category_filter).distinct().all()}
        if not matching_ids:
            return empty()

        now = datetime.now(timezone(timedelta(hours=5, minutes=30))).time()
        can_order = {}
        for rid in matching_ids:
            r = stores[rid]
            # Existing Home display rule, including restaurant/platform controls.
            # process_store intentionally leaves delivery-radius enforcement for
            # existing delivery calculation/checkout, and assigns transient fields.
            process_store(r, lat, lng, lat is not None, now)
            can_order[rid] = bool(getattr(r, "is_open", False) and getattr(r, "deliverable", False))
        if open_only:
            matching_ids = {rid for rid in matching_ids if can_order[rid]}
        if not matching_ids:
            return empty()

        rankings = {}
        if location_ids:
            for row in RestaurantHomepageRanking.query.filter(
                RestaurantHomepageRanking.location_id.in_(location_ids),
                RestaurantHomepageRanking.restaurant_id.in_(matching_ids),
            ).all():
                if row.position and row.position > 0:
                    rankings[row.restaurant_id] = min(rankings.get(row.restaurant_id, row.position), row.position)
        ordered_ids = sorted(matching_ids, key=lambda rid: (
            not can_order[rid], rankings.get(rid, 999), rid))
        ranks = {rid: index for index, rid in enumerate(ordered_ids)}
        signature = scope_signature(location, service, category, open_only, ordered_ids, can_order, lat, lng, mapping_revision)
        if not app.secret_key:
            return error("Category service unavailable.", 503, "not_configured")
        signer = URLSafeTimedSerializer(app.secret_key, salt="rg-home-category-feed-v1")
        last = None
        if cursor:
            try:
                last = parse_cursor_data(signer.loads(cursor, max_age=600), signature, ranks)
            except LookupError:
                return error("Category availability changed. Refresh the results.", 409, "refresh_category")
            except (BadData, ValueError):
                return error("Category page expired. Refresh the results.", 409, "refresh_category")

        # SQL bounded keyset: rank then unique menu-item ID. Never downloads
        # all matching rows. Use the same item predicate as store discovery.
        rank_expr = case(ranks, value=MenuItem.restaurant_id, else_=len(ranks))
        query = MenuItem.query.filter(*item_filters, MenuItem.restaurant_id.in_(ordered_ids),
                                     item_category_filter)
        if last is not None:
            rank, iid = last
            query = query.filter(or_(rank_expr > rank, and_(rank_expr == rank, MenuItem.id > iid)))
        rows = query.order_by(rank_expr.asc(), MenuItem.id.asc()).limit(PAGE_SIZE+1).all()
        has_more = len(rows) > PAGE_SIZE
        rows = rows[:PAGE_SIZE]
        next_cursor = None
        if has_more:
            next_cursor = signer.dumps(page_cursor_data(signature, rows[-1].restaurant_id, rows[-1].id))

        def store_json(rid):
            r = stores[rid]
            return {"id": rid, "name": r.name or "", "service": service,
                    "delivery_charge": float(r.delivery_charge or 0),
                    "image_url": getattr(r, "image_url", None) or getattr(r, "image", None)
                                 or f"/static/images/restaurants/{rid}.webp",
                    "can_order": can_order[rid]}

        def item_json(item):
            r = stores[item.restaurant_id]
            metadata = home_item_metadata(item)
            return {"id": item.id, "name": item.name or "", "restaurant_id": r.id,
                    "restaurant_name": r.name or "", "delivery_charge": float(r.delivery_charge or 0),
                    "category": item.category or "", "price": finite_price(item.price),
                    "unit": item.unit or "", "image_url": item.image_url or "",
                    "food_type": metadata.get("food_type"), "can_order": can_order[r.id]}

        return respond({"success": True, "category": category, "service": service,
                        "location": location, "page_size": PAGE_SIZE,
                        "restaurants": [store_json(rid) for rid in ordered_ids] if not cursor else [],
                        "items": [item_json(item) for item in rows],
                        "next_cursor": next_cursor, "has_more": has_more})

    app.add_url_rule(ROUTE, ENDPOINT, view, methods=["GET"])
