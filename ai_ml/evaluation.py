# ============================================================
# RUCHIGO ML MODEL EVALUATION
# ============================================================

import pandas as pd

from ai_ml.data_loader import load_menu_items
from ai_ml.preprocessing import prepare_training_data

from ai_ml.recommendation_engine import (
    get_personalized_recommendations
)


def calculate_metrics(predicted, actual, k=10):

    predicted = set(predicted)
    actual = set(actual)

    hits = len(predicted & actual)

    return {
        "precision": hits / k,
        "recall": hits / len(actual) if actual else 0.0,
        "hit_rate": float(hits > 0)
    }


def evaluate_model(location_id=1, k=10):

    k = max(1, min(int(k), 30))
    location_id = int(location_id)

    history = prepare_training_data()

    history["created_at"] = pd.to_datetime(
        history["created_at"],
        errors="coerce",
        utc=True
    )

    history = history[
        history["created_at"].notna()
        &
        (history["location_id"] == location_id)
    ].copy()

    # ========================================================
    # CHRONOLOGICAL TRAIN / TEST SPLIT
    # ========================================================

    order_dates = (
        history
        .groupby("order_id")["created_at"]
        .min()
        .sort_values()
    )

    if len(order_dates) < 5:
        print("Insufficient historical orders.")
        return pd.DataFrame()

    split_index = int(len(order_dates) * 0.80)

    cutoff = order_dates.iloc[split_index]

    train = history[
        history["created_at"] < cutoff
    ].copy()

    test = history[
        history["created_at"] >= cutoff
    ].copy()

    print("\n========== ML MODEL EVALUATION ==========")
    print("Evaluation cutoff:", cutoff)
    print("Training orders:", train["order_id"].nunique())
    print("Testing orders:", test["order_id"].nunique())
    print("Training records:", len(train))
    print("Testing records:", len(test))

    # ========================================================
    # LOAD CURRENT ELIGIBLE MENU
    # ========================================================

    menu = load_menu_items()

    menu = menu[
        (menu["location_id"] == location_id)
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

    results = []

    skipped = 0

    # ========================================================
    # EVALUATE EACH CUSTOMER AND SERVICE
    # ========================================================

    known_test = test[
        test["customer_id"].notna()
    ]

    groups = known_test.groupby(
        ["customer_id", "service"]
    )

    for (customer_id, service), future in groups:

        if service not in {
            "restaurant",
            "bakery",
            "grocery"
        }:
            continue

        customer_id = int(customer_id)

        service_train = train[
            train["service"] == service
        ]

        past = service_train[
            service_train["customer_id"] == customer_id
        ]

        if past.empty:
            skipped += 1
            continue

        service_menu = menu[
            menu["service"] == service
        ]

        eligible_ids = set(
            service_menu["menu_item_id"].astype(int)
        )

        purchased_ids = set(
            past["resolved_menu_item_id"].astype(int)
        )

        # Evaluate the customer's first future order.

        first_order_id = (
            future
            .sort_values(["created_at", "order_id"])
            .iloc[0]["order_id"]
        )

        first_order = future[
            future["order_id"] == first_order_id
        ]

        actual = set(
            first_order["resolved_menu_item_id"]
            .astype(int)
        )

        actual &= eligible_ids

        # New-product predictions exclude previous purchases.

        novel_actual = actual - purchased_ids

        if not novel_actual:
            skipped += 1
            continue

        # ====================================================
        # HYBRID ML PREDICTIONS
        # ====================================================

        prediction = get_personalized_recommendations(
            customer_id=customer_id,
            location_id=location_id,
            service=service,
            limit=k,
            training_data=train,
            use_favourites=False,
            as_of=cutoff
        )

        predicted_ids = [
            int(item["menu_item_id"])
            for item in prediction["items"]
        ]

        hybrid = calculate_metrics(
            predicted_ids,
            novel_actual,
            k
        )

        # ====================================================
        # POPULARITY BASELINE
        # ====================================================

        candidates = eligible_ids - purchased_ids

        popularity = (
            service_train[
                service_train["resolved_menu_item_id"]
                .isin(candidates)
            ]
            .groupby("resolved_menu_item_id")["order_id"]
            .nunique()
            .sort_values(ascending=False)
        )

        baseline_ids = [
            int(item_id)
            for item_id in popularity.index[:k]
        ]

        if len(baseline_ids) < k:

            remaining = sorted(
                candidates - set(baseline_ids)
            )

            baseline_ids.extend(
                remaining[:k - len(baseline_ids)]
            )

        baseline = calculate_metrics(
            baseline_ids,
            novel_actual,
            k
        )

        results.append({
            "customer_id": customer_id,
            "service": service,
            "actual_new_products": len(novel_actual),

            "ml_precision": hybrid["precision"],
            "ml_recall": hybrid["recall"],
            "ml_hit_rate": hybrid["hit_rate"],

            "baseline_precision": baseline["precision"],
            "baseline_recall": baseline["recall"],
            "baseline_hit_rate": baseline["hit_rate"]
        })

    # ========================================================
    # FINAL EVALUATION REPORT
    # ========================================================

    report = pd.DataFrame(results)

    print("\n========== FINAL EVALUATION ==========")
    print("Evaluated customer/service cases:", len(report))
    print("Skipped cases:", skipped)

    if report.empty:
        print("Insufficient eligible test cases.")
        return report

    metric_columns = [
        "ml_precision",
        "ml_recall",
        "ml_hit_rate",
        "baseline_precision",
        "baseline_recall",
        "baseline_hit_rate"
    ]

    averages = report[metric_columns].mean() * 100

    print("\n========== MODEL PERFORMANCE ==========")
    print(averages.round(2).to_string())

    print("\n========== SERVICE PERFORMANCE ==========")

    service_report = (
        report
        .groupby("service")[metric_columns]
        .mean() * 100
    )

    print(service_report.round(2).to_string())

    print("======================================")

    return report