# ============================================================
# RUCHIGO COLLABORATIVE FILTERING ENGINE
# ============================================================

import numpy as np
import pandas as pd

from sklearn.metrics.pairwise import cosine_similarity

from ai_ml.data_loader import load_menu_items
from ai_ml.preprocessing import prepare_training_data


SUPPORTED_SERVICES = {
    "restaurant",
    "bakery",
    "grocery"
}


def get_collaborative_recommendations(
    customer_id,
    location_id,
    service="restaurant",
    limit=12,
    training_data=None
):

    customer_id = int(customer_id)
    location_id = int(location_id)
    service = str(service).strip().lower()
    limit = max(1, min(int(limit), 30))

    if service not in SUPPORTED_SERVICES:
        raise ValueError("Invalid service type")

    # ========================================================
    # LOAD TRAINING DATA
    # ========================================================

    if training_data is None:
        training_data = prepare_training_data()

    history = training_data.copy()

    # ========================================================
    # FILTER CUSTOMER INTERACTIONS
    # ========================================================

    history = history[
        history["customer_id"].notna()
        &
        history["resolved_menu_item_id"].notna()
        &
        (history["location_id"] == location_id)
        &
        (
            history["service"]
            .fillna("")
            .str.strip()
            .str.lower() == service
        )
    ].copy()

    if history.empty:
        return []

    history["customer_id"] = (
        history["customer_id"].astype(int)
    )

    history["resolved_menu_item_id"] = (
        history["resolved_menu_item_id"].astype(int)
    )

    # ========================================================
    # REMOVE DUPLICATE INTERACTIONS IN SAME ORDER
    # ========================================================

    interactions = history.drop_duplicates(
        subset=[
            "customer_id",
            "order_id",
            "resolved_menu_item_id"
        ]
    )

    # ========================================================
    # CREATE CUSTOMER-ITEM INTERACTION MATRIX
    # ========================================================

    matrix = (
        interactions
        .groupby([
            "customer_id",
            "resolved_menu_item_id"
        ])
        .size()
        .unstack(fill_value=0)
    )

    if customer_id not in matrix.index:
        return []

    if matrix.shape[0] < 3:
        return []

    # ========================================================
    # CUSTOMER PURCHASE HISTORY
    # ========================================================

    customer_vector = matrix.loc[
        customer_id
    ].to_numpy(dtype=float)

    purchased_mask = customer_vector > 0

    if not purchased_mask.any():
        return []

    product_ids = matrix.columns.to_numpy()

    # Binary interactions prevent bulk purchases
    # from excessively influencing similarity.

    binary_matrix = (
        matrix.to_numpy() > 0
    ).astype(float)

    purchased_vectors = (
        binary_matrix[:, purchased_mask]
    )

    # ========================================================
    # MACHINE LEARNING - COSINE SIMILARITY
    # ========================================================

    similarities = cosine_similarity(
        binary_matrix.T,
        purchased_vectors.T
    )

    # Count customers who purchased both products.

    shared_customers = (
        binary_matrix.T @ purchased_vectors
    )

    # Require at least two shared customers.

    similarities = np.where(
        shared_customers >= 2,
        similarities,
        0.0
    )

    # Reduce influence of weakly supported similarities.

    similarities *= (
        shared_customers /
        (shared_customers + 3.0)
    )

    # ========================================================
    # PURCHASE FREQUENCY WEIGHTING
    # ========================================================

    weights = np.log1p(
        customer_vector[purchased_mask]
    )

    scores = np.average(
        similarities,
        axis=1,
        weights=weights
    )

    # Exclude previously purchased products.
    # These can appear separately in Order Again.

    scores[purchased_mask] = 0

    # ========================================================
    # FILTER CURRENT MENU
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
            menu["availability"]
            .fillna("")
            .str.strip()
            .str.lower() == "yes"
        )
        &
        (
            menu["item_type"]
            .fillna("")
            .str.strip()
            .str.lower() != "addon"
        )
    ].copy()

    menu_lookup = {
        int(row.menu_item_id): row
        for row in menu.itertuples(index=False)
    }

    # ========================================================
    # RANK RECOMMENDATIONS
    # ========================================================

    ranked_indices = np.argsort(
        -scores,
        kind="stable"
    )

    recommendations = []

    for index in ranked_indices:

        score = float(scores[index])

        if score <= 0:
            continue

        menu_item_id = int(product_ids[index])

        item = menu_lookup.get(menu_item_id)

        if item is None:
            continue

        price = (
            float(item.price)
            if pd.notna(item.price)
            else None
        )

        recommendations.append({
            "menu_item_id": menu_item_id,
            "restaurant_id": int(item.restaurant_id),
            "name": item.name,
            "category": item.category,
            "item_type": item.item_type,
            "price": price,
            "image_url": item.image_url,
            "collaborative_score": round(score, 4),
            "recommendation_source": (
                "collaborative_filtering"
            )
        })

        if len(recommendations) >= limit:
            break

    return recommendations