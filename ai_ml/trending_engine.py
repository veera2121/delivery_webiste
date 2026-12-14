# ============================================================
# RUCHIGO ADVANCED TRENDING ENGINE
# ============================================================

import json
import pandas as pd

from ai_ml.data_loader import load_menu_items
from ai_ml.preprocessing import prepare_training_data


SUPPORTED_SERVICES = {
    "restaurant",
    "bakery",
    "grocery"
}


def get_trending_items(
    location_id,
    service="restaurant",
    limit=12,
    training_data=None,
    as_of=None
):
    location_id = int(location_id)
    service = str(service).strip().lower()
    limit = max(1, min(int(limit), 30))

    if service not in SUPPORTED_SERVICES:
        raise ValueError("Invalid service type")

    # ========================================================
    # LOAD DATA
    # ========================================================

    if training_data is None:
        training_data = prepare_training_data()

    history = training_data.copy()
    menu = load_menu_items()

    # ========================================================
    # FILTER CURRENT MENU
    # ========================================================

    menu = menu[
        (menu["location_id"] == location_id)
        & (menu["service"].fillna("").str.strip().str.lower() == service)
        & (menu["availability"].fillna("").str.strip().str.lower() == "yes")
        & (menu["item_type"].fillna("").str.strip().str.lower() != "addon")
    ].copy()

    # ========================================================
    # FILTER HISTORICAL ORDERS
    # ========================================================

    history = history[
        (history["location_id"] == location_id)
        & (history["service"].fillna("").str.strip().str.lower() == service)
        & history["resolved_menu_item_id"].isin(menu["menu_item_id"])
    ].copy()

    history["created_at"] = pd.to_datetime(
        history["created_at"], errors="coerce", utc=True
    )

    # Historical evaluation uses an exclusive cutoff, matching
    # recommendation_engine.py and the chronological train/test split.
    # Normal requests retain the existing inclusive current-time filter.
    if as_of is not None:
        now = pd.to_datetime(as_of, utc=True)
        if not isinstance(now, pd.Timestamp) or pd.isna(now):
            raise ValueError("Invalid evaluation cutoff")
        time_mask = history["created_at"] < now
    else:
        now = pd.Timestamp.now(tz="UTC")
        time_mask = history["created_at"] <= now

    history = history[history["created_at"].notna() & time_mask].copy()

    # ========================================================
    # DEBUG INFORMATION
    # ========================================================

    print("\n========== TRENDING ENGINE ==========")
    print("Location ID:", location_id)
    print("Service:", service)
    print("Available menu items:", len(menu))
    print("Matching historical items:", len(history))
    print("Evaluation cutoff (UTC):" if as_of is not None else "Current UTC time:", now)

    # ========================================================
    # PROGRESSIVE HISTORICAL FALLBACK
    # ========================================================

    recommendations = []
    used_item_ids = set()
    selected_days = None

    menu_columns = [
        "menu_item_id", "restaurant_id", "name", "category",
        "item_type", "price", "image_url"
    ]

    for days in (30, 90, 365):
        cutoff = now - pd.Timedelta(days=days)
        recent = history[history["created_at"] >= cutoff].copy()

        print(f"Historical records in {days} days:", len(recent))

        if recent.empty:
            continue

        trending = (
            recent.groupby("resolved_menu_item_id")
            .agg(
                total_orders=("order_id", "nunique"),
                total_quantity=("quantity", "sum"),
                unique_customers=("customer_id", "nunique"),
                last_order_at=("created_at", "max")
            )
            .reset_index()
            .rename(columns={"resolved_menu_item_id": "menu_item_id"})
        )

        # ====================================================
        # POPULARITY SCORE
        # ====================================================

        trending["trending_score"] = (
            trending["total_orders"] * 5
            + trending["total_quantity"]
            + trending["unique_customers"] * 2
        )

        result = trending.merge(menu[menu_columns], on="menu_item_id", how="inner")

        # Avoid duplicate menu item IDs across time windows.
        result = result[~result["menu_item_id"].isin(used_item_ids)]
        result = result.sort_values(
            by=["trending_score", "total_orders", "last_order_at", "menu_item_id"],
            ascending=[False, False, False, True]
        )

        remaining = limit - len(recommendations)
        result = result.head(remaining).copy()
        result["recommendation_source"] = f"history_{days}_days"
        result["history_days"] = days

        records = json.loads(result.to_json(orient="records", date_format="iso"))

        for item in records:
            item_id = int(item["menu_item_id"])
            recommendations.append(item)
            used_item_ids.add(item_id)
            selected_days = days

        if len(recommendations) >= limit:
            break

    # ========================================================
    # DISCOVERY FALLBACK
    # ========================================================

    discovery_items = []
    remaining = limit - len(recommendations)

    if remaining > 0:
        fallback = menu[~menu["menu_item_id"].isin(used_item_ids)].copy()
        fallback = fallback.sort_values("menu_item_id").head(remaining)
        fallback = fallback[menu_columns].copy()
        fallback["recommendation_source"] = "discovery"
        fallback["total_orders"] = None
        fallback["total_quantity"] = None
        fallback["trending_score"] = None

        discovery_items = json.loads(fallback.to_json(orient="records"))

    # ========================================================
    # FINAL RESPONSE
    # ========================================================

    print("Historical recommendations:", len(recommendations))
    print("Discovery recommendations:", len(discovery_items))
    print("=====================================")

    return {
        "location_id": location_id,
        "service": service,
        "history_days": selected_days,
        "items": recommendations,
        "discovery_items": discovery_items,
        "total_recommendations": len(recommendations) + len(discovery_items)
    }
