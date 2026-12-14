# ============================================================
# RUCHIGO HYBRID ML RECOMMENDATION ENGINE
# ============================================================

import numpy as np
import pandas as pd

from ai_ml.model_cache import (
    get_cached_training_data,
    get_cached_content_matrix,
)
from sklearn.metrics.pairwise import cosine_similarity

from ai_ml.data_loader import (
    load_menu_items,
    load_favourites
)

from ai_ml.preprocessing import prepare_training_data

from ai_ml.collaborative_filtering import (
    get_collaborative_recommendations
)

from ai_ml.trending_engine import get_trending_items


SUPPORTED_SERVICES = {
    "restaurant",
    "bakery",
    "grocery"
}


def normalize(value):

    if pd.isna(value):
        return ""

    return " ".join(str(value).lower().split())


def safe_value(value):

    return None if pd.isna(value) else value


def serialize_item(item, score, source):

    price = (
        float(item.price)
        if pd.notna(item.price) and item.price > 0
        else None
    )

    return {
        "id": int(item.menu_item_id),
        "menu_item_id": int(item.menu_item_id),
        "restaurant_id": int(item.restaurant_id),

        "name": safe_value(item.name),
        "category": safe_value(item.category),
        "item_type": safe_value(item.item_type),
        "image_url": safe_value(item.image_url),

        "price": price,
        "price_requires_check": price is None,

        "recommendation_score": round(float(score), 4),

        "recommendation_source": source
    }


def get_personalized_recommendations(
    customer_id,
    location_id,
    service="restaurant",
    limit=12,
    training_data=None,
    use_favourites=True,
    as_of=None,
    live_only=False
):

    location_id = int(location_id)
    service = normalize(service)
    limit = max(1, min(int(limit), 30))

    customer_id = (
        int(customer_id)
        if customer_id is not None
        else None
    )

    if service not in SUPPORTED_SERVICES:
        raise ValueError("Invalid service type")

    # ========================================================
    # LOAD HISTORICAL DATA
    # ========================================================

    if training_data is None:
        if as_of is None:
            training_data = get_cached_training_data()
        else:
            training_data = prepare_training_data()

    # Historical evaluation must not use orders at or after the cutoff.
    # Apply this to every recommendation signal, not only trending.
    if as_of is not None:
        as_of = pd.to_datetime(as_of, utc=True)
        if pd.isna(as_of):
            raise ValueError("Invalid evaluation cutoff")
        training_data = training_data.copy()
        order_times = pd.to_datetime(
            training_data["created_at"], errors="coerce", utc=True
        )
        training_data = training_data.loc[order_times < as_of].copy()

        # Current favourites are not a historical snapshot.
        use_favourites = False

    history = training_data.copy()

    history = history[
        (history["location_id"] == location_id)
        &
        (
            history["service"]
            .fillna("")
            .str.strip()
            .str.lower() == service
        )
    ].copy()

    # ========================================================
    # LOAD CURRENT MENU
    # ========================================================

    menu = load_menu_items()

    menu = menu[
        (menu["location_id"] == location_id)
        &
        (
            menu["service"]
            .fillna("")
            .str.strip()
            .str.lower() == service
        )
        &
        (
            menu["item_type"]
            .fillna("")
            .str.strip()
            .str.lower() != "addon"
        )
    ].copy().reset_index(drop=True)

    if menu.empty:

        return {
            "customer_id": customer_id,
            "location_id": location_id,
            "service": service,
            "personalized": False,
            "items": [],
            "order_again": []
        }

    item_ids = menu["menu_item_id"].astype(int).tolist()

    item_index = {
        item_id: index
        for index, item_id in enumerate(item_ids)
    }

    available_ids = set(
        menu.loc[
            menu["availability"]
            .fillna("")
            .str.strip()
            .str.lower() == "yes",
            "menu_item_id"
        ].astype(int)
    )

    # LIVE RESTAURANT AVAILABILITY FILTER

    if live_only:

        if as_of is not None:
            raise ValueError(
                "Live availability cannot be used "
                "during historical evaluation"
            )

        from ai_ml.availability_service import (
            get_available_restaurant_ids
        )

        allowed_restaurant_ids = (
            get_available_restaurant_ids(
                location_id=location_id,
                service=service
            )
        )

        allowed_menu_ids = set(
            menu.loc[
                menu["restaurant_id"].isin(
                    allowed_restaurant_ids
                ),
                "menu_item_id"
            ].astype(int)
        )

        available_ids &= allowed_menu_ids

    menu_lookup = {
        int(item.menu_item_id): item
        for item in menu.itertuples(index=False)
    }

    # ========================================================
    # CUSTOMER PURCHASE HISTORY
    # ========================================================

    customer_history = history[
        history["customer_id"] == customer_id
    ].copy()

    if customer_id is None:
        customer_history = history.iloc[0:0].copy()

    purchase_counts = (
        customer_history
        .groupby("resolved_menu_item_id")["order_id"]
        .nunique()
        .sort_values(ascending=False)
    )

    purchased_ids = set(
        int(item_id)
        for item_id in purchase_counts.index
    )

    # ========================================================
    # CUSTOMER FAVOURITES
    # ========================================================

    favourite_ids = set()

    if customer_id is not None and use_favourites:

        favourites = load_favourites()

        favourite_ids = set(
            favourites.loc[
                favourites["customer_id"] == customer_id,
                "menu_item_id"
            ].dropna().astype(int)
        )

    favourite_ids &= set(item_ids)

    # ========================================================
    # CREATE CUSTOMER PREFERENCE PROFILE
    # ========================================================

    preference_weights = {}

    for item_id, count in purchase_counts.items():

        item_id = int(item_id)

        if item_id in item_index:

            preference_weights[item_id] = float(
                np.log1p(count)
            )

    for item_id in favourite_ids:

        preference_weights[item_id] = (
            preference_weights.get(item_id, 0.0)
            + 2.0
        )

    # ========================================================
    # CONTENT-BASED MACHINE LEARNING
    # ========================================================

    content_scores = {}

    if preference_weights:

        features = []

        for item in menu.itertuples(index=False):

            name = normalize(item.name)
            category = normalize(item.category)

            features.append(
                " ".join([
                    name,
                    name,
                    category,
                    category,
                    normalize(item.item_type),
                    normalize(item.description)
                ])
            )

        try:

            feature_matrix = get_cached_content_matrix(features)

        except ValueError:

            feature_matrix = None

        if feature_matrix is not None:

            seed_ids = list(preference_weights)

            seed_indices = [
                item_index[item_id]
                for item_id in seed_ids
            ]

            weights = [
                preference_weights[item_id]
                for item_id in seed_ids
            ]

            similarities = cosine_similarity(
                feature_matrix,
                feature_matrix[seed_indices]
            )

            scores = np.average(
                similarities,
                axis=1,
                weights=weights
            )

            content_scores = {
                item_id: float(score)
                for item_id, score in zip(
                    item_ids,
                    scores
                )
            }

    # ========================================================
    # COLLABORATIVE FILTERING
    # ========================================================

    collaborative_scores = {}

    if customer_id is not None and purchased_ids:

        collaborative = get_collaborative_recommendations(
            customer_id=customer_id,
            location_id=location_id,
            service=service,
            limit=30,
            training_data=training_data
        )

        collaborative_scores = {
            int(item["menu_item_id"]):
            float(item["collaborative_score"])

            for item in collaborative
        }

    # ========================================================
    # TRENDING RECOMMENDATIONS
    # ========================================================

    trending_kwargs = {
        "location_id": location_id,
        "service": service,
        "limit": 30,
        "training_data": training_data
    }

    if as_of is not None:
        trending_kwargs["as_of"] = as_of

    trending = get_trending_items(**trending_kwargs)

    trending_items = trending["items"]

    trending_scores = {
        int(item["menu_item_id"]):
        1.0 / (1.0 + index / 10.0)

        for index, item in enumerate(trending_items)
    }

    # ========================================================
    # ORDER AGAIN
    # ========================================================

    order_again = []

    for item_id, count in purchase_counts.items():

        item_id = int(item_id)

        if item_id not in available_ids:
            continue

        item = menu_lookup.get(item_id)

        if item is None:
            continue

        result = serialize_item(
            item,
            count,
            "order_again"
        )

        result["previous_orders"] = int(count)

        order_again.append(result)

        if len(order_again) >= limit:
            break

    # ========================================================
    # HYBRID PERSONALIZED RANKING
    # ========================================================

    recommendations = []

    personalized = bool(preference_weights)

    for item_id in sorted(available_ids):

        # Previously purchased products are shown separately.
        if item_id in purchased_ids:
            continue

        content_score = content_scores.get(
            item_id, 0.0
        )

        collaborative_score = collaborative_scores.get(
            item_id, 0.0
        )

        trending_score = trending_scores.get(
            item_id, 0.0
        )

        favourite_score = (
            1.0 if item_id in favourite_ids else 0.0
        )

        if personalized:

            final_score = (
                content_score * 0.50
                +
                collaborative_score * 0.20
                +
                trending_score * 0.15
                +
                favourite_score * 0.15
            )

        else:

            final_score = trending_score

        if personalized and (
            content_score > 0
            or collaborative_score > 0
            or favourite_score > 0
        ):

            source = "personalized_ml"

        elif trending_score > 0:

            source = "trending"

        else:

            source = "discovery"

        result = serialize_item(
            menu_lookup[item_id],
            final_score,
            source
        )

        result["content_score"] = round(
            content_score, 4
        )

        result["collaborative_score"] = round(
            collaborative_score, 4
        )

        result["trending_score"] = round(
            trending_score, 4
        )

        result["is_favourite"] = (
            item_id in favourite_ids
        )

        recommendations.append(result)

    # ========================================================
    # SORT FINAL RECOMMENDATIONS
    # ========================================================

    recommendations.sort(
        key=lambda item: (
            -item["recommendation_score"],
            item["menu_item_id"]
        )
    )

   # ========================================================
    # PRODUCT DIVERSITY FILTERING
    # ========================================================

    diverse_recommendations = []

    seen_product_names = set()

    for item in recommendations:

        product_name = normalize(item.get("name"))

        # Prevent repeated product names in recommendations.
        if product_name and product_name in seen_product_names:
            continue

        if product_name:
            seen_product_names.add(product_name)

        diverse_recommendations.append(item)

        if len(diverse_recommendations) >= limit:
            break

    recommendations = diverse_recommendations

    # ========================================================
    # FINAL RESPONSE
    # ========================================================

    return {
        "customer_id": customer_id,
        "location_id": location_id,
        "service": service,

        "personalized": personalized,

        "previous_orders": int(
            customer_history["order_id"].nunique()
        ),

        "previous_products": len(purchased_ids),

        "favourite_products": len(favourite_ids),

        "total_recommendations": len(
            recommendations
        ),

        "items": recommendations,

        "order_again": order_again
    }