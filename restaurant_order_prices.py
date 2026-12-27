"""Server-only restaurant base price resolution for new customer API orders."""
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_CENT = Decimal("0.01")
_MAX_UNIT = Decimal("9999999999.99")  # SettlementLine Numeric(12, 2).


def _positive_money(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).strip())
        if not amount.is_finite() or amount <= 0 or amount > _MAX_UNIT:
            return None
        amount = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
        return float(amount) if amount > 0 else None
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        return None


def restaurant_original_unit_price(menu_item, *, regular_price, weight):
    """Resolve a restaurant base price without changing customer offer pricing.

    regular_price and weight must come from the server-validated variant, not
    the request. The current weight configuration does not define a verified
    restaurant base for each pack, so retain its existing regular-price
    settlement behavior instead of applying the unqualified item-level base.
    MRP is never interpreted as the restaurant base.
    """
    fallback = _positive_money(regular_price)
    if fallback is None:
        raise ValueError("Invalid server-verified regular unit price.")

    if weight is not None and str(weight).strip():
        return fallback

    extra = getattr(menu_item, "extra_data", None)
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (ValueError, TypeError):
            extra = None

    if isinstance(extra, dict):
        original = _positive_money(extra.get("original_price"))
        if original is not None:
            return original

    # Missing or invalid original metadata: preserve existing settlement
    # behavior. Do not fabricate a base from MRP or a percentage.
    return fallback
