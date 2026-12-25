"""Single-query, metadata-driven recommendations and compact Flutter payload."""
import math


def _menu_id(value):
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _normalized(value):
    return str(value or "").strip().casefold()


def _priority(value):
    # Sheets frequently produce integers, blanks or numeric strings such as 1.0.
    try:
        n = float(value)
        if not math.isfinite(n) or not n.is_integer():
            return 99
        return int(n)
    except (TypeError, ValueError, OverflowError):
        return 99


def _metadata(item):
    value = getattr(item, "extra_data", None)
    return value if isinstance(value, dict) else {}


def rank_recommendations(menu_items, cart_ids, restaurant_id):
    """Pure ranking policy, using authoritative menu categories (not client text)."""
    same_store = [
        item for item in menu_items
        if item.restaurant_id == restaurant_id and _normalized(item.availability) == "yes"
    ]
    actual_cart_ids = {item.id for item in same_store if item.id in cart_ids}
    if not actual_cart_ids:
        return []
    categories = {
        _normalized(item.category) for item in same_store
        if item.id in actual_cart_ids and _normalized(item.category)
    }
    from addon_dependency import addon_only, eligible_main_items, has_eligible_main
    main_items = eligible_main_items(
        (item for item in same_store if item.id in actual_cart_ids), restaurant_id
    )
    candidates = []
    for item in same_store:
        if item.id in cart_ids:
            continue
        if addon_only(item) and not has_eligible_main(item, main_items):
            continue
        data = _metadata(item)
        targets = {
            _normalized(value) for value in str(data.get("recommend_for") or "").split(",")
            if _normalized(value)
        }
        if not targets or ("all" not in targets and not targets.intersection(categories)):
            continue
        candidates.append(item)
    candidates.sort(key=lambda item: (_priority(_metadata(item).get("addon_priority")), item.id))
    return candidates[:12]


def get_recommendations(cart, restaurant_id):
    if not isinstance(cart, list) or not cart:
        return []
    cart_ids = {
        parsed for item in cart if isinstance(item, dict)
        if (parsed := _menu_id(item.get("id"))) is not None
    }
    if not cart_ids:
        return []
    from models import MenuItem
    # Same known-good query as the old recommendation engine, only once.
    # No per-item debug prints or second query.
    menu_items = MenuItem.query.filter_by(
        restaurant_id=restaurant_id,
        availability="yes",
    ).all()
    return rank_recommendations(menu_items, cart_ids, restaurant_id)


def _money(value):
    try:
        n = float(value)
        if not math.isfinite(n) or n < 0:
            return None
        return n
    except (TypeError, ValueError, OverflowError):
        return None


def legacy_item(item):
    """Retain all fields expected by the existing website."""
    return {
        "id": item.id,
        "name": item.name,
        "price": _money(item.price) or 0.0,
        "category": item.category,
        "image_url": item.image_url,
        "description": item.description,
    }


def compact_cart_addons(recommendations, restaurant_id, parse_variants, resolve_variant,
                        food_type=None):
    """Package only recommended products with exact server-resolved variants.

    No checkout discounts are predicted; the existing validate-cart endpoint
    still computes offer eligibility from the full cart after any addition.
    """
    rows = []
    seen = set()
    for item in recommendations:
        if (
            item.restaurant_id != restaurant_id
            or _normalized(item.availability) != "yes"
            or item.id in seen
            or not str(item.name or "").strip()
        ):
            continue
        seen.add(item.id)

        try:
            configured = parse_variants(item)
            weights = list(configured) if configured else [None]
        except (TypeError, ValueError, OverflowError):
            # Malformed variant metadata should not break the rest of the shelf.
            continue
        variants = []
        for weight in weights:
            try:
                option = resolve_variant(item, weight)
            except (TypeError, ValueError, OverflowError):
                continue
            if not isinstance(option, dict):
                continue
            price = _money(option.get("price"))
            mrp = _money(option.get("mrp"))
            if price is None or price <= 0:
                continue
            resolved_weight = option.get("weight")
            if weight is not None and str(resolved_weight or "").strip() != str(weight).strip():
                continue
            variants.append({
                "weight": resolved_weight,
                "price": price,
                "mrp": mrp if mrp is not None and mrp > 0 else price,
            })
            if len(variants) >= 3:
                break

        if not variants:
            continue
        row = legacy_item(item)
        from addon_dependency import addon_only, targets
        row["addon_only"] = addon_only(item)
        row["recommend_for"] = sorted(targets(item))
        row.update({
            "restaurant_id": restaurant_id,
            "availability": "yes",
            "item_type": getattr(item, "item_type", None),
            "unit": getattr(item, "unit", None),
            "variants": variants,
        })
        if food_type is not None:
            row["food_type"] = food_type(item)
        rows.append(row)
        if len(rows) >= 12:
            break

    return {
        "success": True,
        "format": "cart_addons_v1",
        "restaurant_id": restaurant_id,
        "items": rows,
    }
