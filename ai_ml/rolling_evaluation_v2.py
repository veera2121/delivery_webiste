"""Offline chronological next-order evaluation for RucHiGo.
Uses the current menu, not a historical catalog snapshot. Read-only.
"""
from collections import Counter

import pandas as pd

from ai_ml.data_loader import load_menu_items
from ai_ml.preprocessing import prepare_training_data
from ai_ml.recommendation_engine import get_personalized_recommendations

SERVICES = ("restaurant", "bakery", "grocery")

__all__ = ["evaluate_rolling"]


def _metrics(predictions, actual, k):
    hits = len(set(predictions[:k]) & actual)
    return hits / k, hits / len(actual), float(hits > 0)


def evaluate_rolling(location_id=1, k=10, warmup_fraction=0.5):
    """Score each eligible next order in the latter part of the history.

    Repeated purchases are excluded from both algorithms and the target.
    Orders at the same timestamp are not used to predict each other.
    """
    location_id = int(location_id)
    k = max(1, min(int(k), 30))
    if not 0 < warmup_fraction < 1:
        raise ValueError("warmup_fraction must be between 0 and 1")

    history = prepare_training_data().copy()
    history["created_at"] = pd.to_datetime(history["created_at"], utc=True, errors="coerce")
    history["service"] = history["service"].fillna("").str.strip().str.lower()
    history = history.loc[
        history["created_at"].notna()
        & (history["created_at"] <= pd.Timestamp.now(tz="UTC"))
        & (history["location_id"] == location_id)
        & history["service"].isin(SERVICES)
        & history["resolved_menu_item_id"].notna()
    ].copy()
    dates = history.groupby("order_id")["created_at"].min().sort_values()
    if len(dates) < 5:
        print("Insufficient orders for rolling evaluation.")
        return pd.DataFrame()
    start = dates.iloc[int(len(dates) * warmup_fraction)]
    # Give every line in an order the same evaluation timestamp.
    history["_order_time"] = history["order_id"].map(dates)

    menu = load_menu_items().copy()
    menu["service"] = menu["service"].fillna("").str.strip().str.lower()
    menu = menu.loc[
        (menu["location_id"] == location_id)
        & (menu["availability"].fillna("").str.strip().str.lower() == "yes")
        & (menu["item_type"].fillna("").str.strip().str.lower() != "addon")
    ]
    eligible = {s: set(menu.loc[menu["service"] == s, "menu_item_id"].astype(int)) for s in SERVICES}

    rows = []
    skipped = Counter()
    future = history.loc[history["_order_time"] >= start]
    print("\n========== ROLLING ML EVALUATION ==========")
    print("Warmup cutoff:", start)
    print("Candidate test orders:", future["order_id"].nunique())

    for order_id, order in future.sort_values(["_order_time", "order_id"]).groupby("order_id", sort=False):
        customers = order["customer_id"].dropna().unique()
        services = order["service"].unique()
        if len(customers) != 1 or order["customer_id"].isna().any():
            skipped["missing_or_ambiguous_customer"] += 1
            continue
        if len(services) != 1:
            skipped["ambiguous_service"] += 1
            continue
        customer_id = int(customers[0])
        service = services[0]
        cutoff = order["_order_time"].iloc[0]
        train = history.loc[(history["_order_time"] < cutoff) & (history["created_at"] < cutoff)].copy()
        service_train = train.loc[train["service"] == service]
        past = service_train.loc[service_train["customer_id"] == customer_id]
        if past.empty:
            skipped["no_prior_customer_service_history"] += 1
            continue
        purchased = set(past["resolved_menu_item_id"].astype(int))
        candidates = eligible[service] - purchased
        actual = set(order["resolved_menu_item_id"].astype(int)) & candidates
        if not actual:
            skipped["no_eligible_new_products"] += 1
            continue

        prediction = get_personalized_recommendations(
            customer_id=customer_id, location_id=location_id, service=service,
            limit=k, training_data=train, use_favourites=False, as_of=cutoff,
        )
        ml_ids = list(dict.fromkeys(int(i["menu_item_id"]) for i in prediction["items"] if int(i["menu_item_id"]) in candidates))[:k]
        popularity = (service_train.loc[service_train["resolved_menu_item_id"].isin(candidates)]
                      .groupby("resolved_menu_item_id")["order_id"].nunique())
        baseline_ids = sorted(candidates, key=lambda i: (-int(popularity.get(i, 0)), i))[:k]
        mp, mr, mh = _metrics(ml_ids, actual, k)
        bp, br, bh = _metrics(baseline_ids, actual, k)
        rows.append(dict(order_id=order_id, customer_id=customer_id, service=service,
                         actual_new_products=len(actual), ml_precision=mp, ml_recall=mr,
                         ml_hit_rate=mh, baseline_precision=bp, baseline_recall=br,
                         baseline_hit_rate=bh))

    report = pd.DataFrame(rows)
    print("\n========== ROLLING EVALUATION SUMMARY ==========")
    print("Evaluated orders:", len(report))
    print("Skipped orders:", dict(skipped))
    if not report.empty:
        print("Unique evaluated customers:", report["customer_id"].nunique())
        cols = ["ml_precision", "ml_recall", "ml_hit_rate", "baseline_precision", "baseline_recall", "baseline_hit_rate"]
        print((report[cols].mean() * 100).round(2).to_string())
        print("\nCases per service:")
        print(report.groupby("service").size().to_string())
        print("\nCustomer-macro averages (%):")
        print((report.groupby("customer_id")[cols].mean().mean() * 100).round(2).to_string())
    else:
        print("No eligible test orders. More history is required.")
    return report
