# ============================================================
# RUCHIGO ML DATA PREPROCESSING
# ============================================================

from collections import defaultdict

import pandas as pd

from ai_ml.data_loader import (
    load_menu_items,
    load_order_history
)


def normalize_text(value):

    if pd.isna(value):
        return ""

    return " ".join(
        str(value).strip().lower().split()
    )


def prepare_training_data():

    menu = load_menu_items()

    orders = load_order_history()

    # ========================================================
    # BUILD MENU LOOKUP TABLES
    # ========================================================

    menu_by_id = {}

    menu_by_name = defaultdict(list)

    for item in menu.itertuples(index=False):

        item_id = int(item.menu_item_id)

        restaurant_id = int(item.restaurant_id)

        item_name = normalize_text(item.name)

        menu_by_id[item_id] = (
            restaurant_id,
            item_name
        )

        if item_name:

            key = (
                restaurant_id,
                item_name
            )

            menu_by_name[key].append(item_id)

    # ========================================================
    # RECOVER HISTORICAL MENU ITEM IDS
    # ========================================================

    recovered_ids = []

    recovery_sources = []

    for row in orders.itertuples(index=False):

        if pd.isna(row.restaurant_id):

            recovered_ids.append(None)
            recovery_sources.append("unmatched")

            continue

        restaurant_id = int(row.restaurant_id)

        item_name = normalize_text(row.item_name)

        key = (
            restaurant_id,
            item_name
        )

        # Verify existing ID before using it.
        if pd.notna(row.menu_item_id):

            existing_id = int(row.menu_item_id)

            if (
                item_name
                and menu_by_id.get(existing_id) == key
            ):

                recovered_ids.append(existing_id)
                recovery_sources.append("verified")

            else:

                recovered_ids.append(None)
                recovery_sources.append("invalid_id")

            continue

        # Recover only unique name + restaurant matches.
        matches = (
            menu_by_name.get(key, [])
            if item_name
            else []
        )

        if len(matches) == 1:

            recovered_ids.append(matches[0])
            recovery_sources.append("recovered")

        elif len(matches) > 1:

            recovered_ids.append(None)
            recovery_sources.append("ambiguous")

        else:

            recovered_ids.append(None)
            recovery_sources.append("unmatched")

    orders["resolved_menu_item_id"] = pd.array(
        recovered_ids,
        dtype="Int64"
    )

    orders["recovery_source"] = recovery_sources

    # ========================================================
    # DATA QUALITY REPORT
    # ========================================================

    print("\n========== ML PREPROCESSING ==========")

    print("Historical items:", len(orders))

    print(
        orders["recovery_source"]
        .value_counts()
        .to_string()
    )

    # Exclude unmatched or ambiguous products.
    clean = orders[
        orders["resolved_menu_item_id"].notna()
    ].copy()

    clean["resolved_menu_item_id"] = (
        clean["resolved_menu_item_id"]
        .astype(int)
    )

    clean["created_at"] = pd.to_datetime(
        clean["created_at"],
        errors="coerce",
        utc=True
    )

    # ========================================================
    # FINAL TRAINING DATA
    # ========================================================

    print("\n========== ML TRAINING DATA ==========")

    print("Usable items:", len(clean))

    print(
        "Unique products:",
        clean["resolved_menu_item_id"].nunique()
    )

    print(
        "Unique orders:",
        clean["order_id"].nunique()
    )

    print(
        "Linked customers:",
        clean["customer_id"].nunique()
    )

    print(
        "Personalized training rows:",
        clean["customer_id"].notna().sum()
    )

    print(
        "Anonymous training rows:",
        clean["customer_id"].isna().sum()
    )

    print("======================================")

    return clean