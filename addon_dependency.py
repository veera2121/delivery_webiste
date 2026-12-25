"""Server-authoritative cart dependency policy; no schema changes."""
import json
import math
import unicodedata

TRUE_VALUES = {"yes", "true", "1", "on"}
FALSE_VALUES = {"", "no", "false", "0", "off"}
DEPENDENCY_ERROR = "ADDON_REQUIRES_MAIN_ITEM"


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split()).casefold()


def metadata(item):
    data = getattr(item, "extra_data", None)
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return {}
    return data if isinstance(data, dict) else {}


def addon_only(item):
    data = metadata(item)
    if "addon_only" in data:
        flag = normalize(data["addon_only"])
        if flag in TRUE_VALUES:
            return True
        if flag in FALSE_VALUES:
            return False
        # Invalid explicit flags must not turn a legacy restricted item into
        # an unrestricted one. For existing unmarked items, require review.
        return normalize(data.get("is_addon")) in TRUE_VALUES
    return normalize(data.get("is_addon")) in TRUE_VALUES


def targets(item):
    raw = metadata(item).get("recommend_for")
    return {normalize(x) for x in str(raw or "").split(",") if normalize(x)}


def available(item):
    return normalize(getattr(item, "availability", None)) in TRUE_VALUES


def eligible_main_items(items, restaurant_id):
    return [
        item for item in items
        if item.restaurant_id == restaurant_id and available(item) and not addon_only(item)
    ]


def has_eligible_main(item, main_items):
    if not addon_only(item):
        return True
    wanted = targets(item)
    # A restricted item must have an explicit category or "all" target.
    if not wanted:
        return False
    return any(
        main.id != item.id
        and main.restaurant_id == item.restaurant_id
        and not addon_only(main)
        and available(main)
        and ("all" in wanted or normalize(main.category) in wanted)
        for main in main_items
    )


def missing_dependencies(items, restaurant_id, main_items=None):
    items = list(items)
    mains = eligible_main_items(items if main_items is None else main_items, restaurant_id)
    return [
        item for item in items
        if item.restaurant_id == restaurant_id
        and addon_only(item)
        and not has_eligible_main(item, mains)
    ]


def missing_message(items):
    names = list(dict.fromkeys(str(item.name or "Add-on") for item in items))
    return ("These add-ons require an eligible main item: " + ", ".join(names)
            + ". Add a matching main item or remove the add-ons.")


def rejection(items, restaurant_id, cart_keys=None):
    items = list(items)
    result = {
        "success": False,
        "error_code": DEPENDENCY_ERROR,
        "restaurant_id": restaurant_id,
        "message": missing_message(items),
        "addon_item_ids": sorted({item.id for item in items}),
    }
    if cart_keys is not None:
        result["addon_cart_keys"] = list(dict.fromkeys(cart_keys))
    return result


def valid_variant(item, weight, resolve_variant):
    if not available(item):
        return False
    try:
        variant = resolve_variant(item, weight)
        return isinstance(variant, dict) and math.isfinite(float(variant["price"])) and float(variant["price"]) > 0
    except (KeyError, ValueError, TypeError, OverflowError):
        return False


def web_order_missing(verified_menu_items, weights, restaurant_id, resolve_variant):
    """Check the real DB items already resolved from positive form quantities."""
    items = list(verified_menu_items.values())
    if not any(addon_only(item) for item in items):
        return []
    mains = [
        item for index, item in verified_menu_items.items()
        if not addon_only(item)
        and valid_variant(item, weights[index] if index < len(weights) else None, resolve_variant)
    ]
    return missing_dependencies(items, restaurant_id, mains)


def session_cart_items(cart, restaurant_id, menu_model, resolve_variant):
    """Read positive session quantities and same-restaurant menu IDs only."""
    if not isinstance(cart, list):
        return [], []
    parsed = []
    for raw in cart:
        if not isinstance(raw, dict):
            continue
        try:
            item_id = int(raw.get("id"))
            quantity = int(raw.get("quantity", 1))
        except (ValueError, TypeError, OverflowError):
            continue
        if item_id > 0 and quantity > 0:
            parsed.append((raw, item_id))
    if not parsed:
        return [], []
    rows = menu_model.query.filter(
        menu_model.id.in_({item_id for _, item_id in parsed}),
        menu_model.restaurant_id == restaurant_id,
    ).all()
    by_id = {item.id: item for item in rows}
    pairs = [(raw, by_id[item_id]) for raw, item_id in parsed if item_id in by_id]
    mains = [item for raw, item in pairs if not addon_only(item)
             and valid_variant(item, raw.get("weight"), resolve_variant)]
    return pairs, mains


def prune_session_cart(cart, restaurant_id, menu_model, resolve_variant):
    pairs, mains = session_cart_items(cart, restaurant_id, menu_model, resolve_variant)
    missing = missing_dependencies((item for _, item in pairs), restaurant_id, mains)
    if not missing:
        return cart, []
    remove_ids = {item.id for item in missing}
    # Remove only the authoritative dependency failures; don't touch unrelated
    # malformed or unavailable lines as part of this feature.
    rejected_objects = {id(raw) for raw, item in pairs if item.id in remove_ids}
    return [raw for raw in cart if id(raw) not in rejected_objects], missing


def session_allows_addon(item, cart, restaurant_id, menu_model, resolve_variant):
    if not addon_only(item):
        return True
    _, mains = session_cart_items(cart, restaurant_id, menu_model, resolve_variant)
    return has_eligible_main(item, mains)


def positive_quantity_total(cart):
    total = 0
    for raw in cart:
        if isinstance(raw, dict):
            try:
                total += max(0, int(raw.get("quantity", 0)))
            except (ValueError, TypeError, OverflowError):
                pass
    return total


def grocery_rule_fields(row, item=None):
    """Preserve dependency columns if an older grocery sheet omits them."""
    old = metadata(item) if item is not None else {}
    return {key: row[key] if key in row else old[key]
            for key in ("addon_only", "is_addon", "recommend_for", "addon_priority")
            if key in row or key in old}
