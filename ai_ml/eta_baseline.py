"""RucHiGo experimental order-to-delivery ETA baselines (read-only).

Target: delivered_time - created_at, including any payment waiting time.
The 5–180 minute screen is provisional; this is not production ETA logic.
Run run_eta_evaluation() from an active Flask application context.
"""
from dataclasses import dataclass
import math

import numpy as np
import pandas as pd

MIN_MINUTES = 5.0
MAX_MINUTES = 180.0
SHRINKAGE = 10.0
MIN_BUCKET_ROWS = 5


def load_eta_data(exclude_order_ids=()):
    """Read only the fields needed for ETA; no database writes."""
    from models import Order, db

    rows = (
        db.session.query(
            Order.id.label("order_id"),
            Order.restaurant_id.label("restaurant_id"),
            Order.created_at.label("created_at"),
            Order.delivered_time.label("delivered_time"),
            Order.distance_km.label("distance_km"),
        )
        .filter(Order.status == "Delivered")
        .all()
    )
    columns = ["order_id", "restaurant_id", "created_at", "delivered_time", "distance_km"]
    raw = pd.DataFrame([tuple(row) for row in rows], columns=columns)
    return prepare_eta_data(raw, exclude_order_ids=exclude_order_ids)


def prepare_eta_data(raw, exclude_order_ids=()):
    df = raw.copy()
    # Assumes the existing application's naive timestamps represent UTC.
    for col in ("created_at", "delivered_time"):
        df[col] = pd.to_datetime(df[col], errors="coerce", utc=True)
    df["duration"] = (df["delivered_time"] - df["created_at"]).dt.total_seconds() / 60
    df["distance_km"] = pd.to_numeric(df["distance_km"], errors="coerce")
    df.loc[~np.isfinite(df["distance_km"]) | (df["distance_km"] <= 0), "distance_km"] = np.nan
    excluded = df["order_id"].isin(exclude_order_ids)
    missing = df["duration"].isna()
    candidate = (~excluded & ~missing & df["duration"].between(MIN_MINUTES, MAX_MINUTES))
    clean = df.loc[candidate].sort_values(["created_at", "order_id"]).reset_index(drop=True)
    audit = {
        "delivered_orders": len(df),
        "missing_timestamps": int(missing.sum()),
        "nonpositive_minutes": int((df["duration"] <= 0).sum()),
        "below_5_minutes_positive": int(((df["duration"] > 0) & (df["duration"] < MIN_MINUTES)).sum()),
        "above_180_minutes": int((df["duration"] > MAX_MINUTES).sum()),
        "explicit_exclusion_ids_matched": int(excluded.sum()),
        "candidate_orders": len(clean),
        "candidate_with_distance": int(clean["distance_km"].notna().sum()),
    }
    return clean, audit


def distance_bucket(distance):
    try:
        distance = float(distance)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(distance) or distance <= 0:
        return None
    if distance <= 3:
        return "0-3"
    if distance <= 6:
        return "3-6"
    if distance <= 9:
        return "6-9"
    return "9+"


@dataclass
class ETABaseline:
    global_median: float
    restaurant_stats: dict
    distance_stats: dict

    @classmethod
    def fit(cls, train):
        if train.empty:
            raise ValueError("No completed training orders available.")
        global_median = float(train["duration"].median())
        grouped = train.groupby("restaurant_id")["duration"].agg(["count", "median"])
        restaurant_stats = grouped.to_dict(orient="index")
        model = cls(global_median, restaurant_stats, {})
        # Learn distance corrections from residuals to reduce double counting
        # restaurant differences. These are empirical, not travel-time labels.
        residuals = train.copy()
        residuals["bucket"] = residuals["distance_km"].map(distance_bucket)
        residuals["residual"] = residuals["duration"] - residuals["restaurant_id"].map(model.restaurant_prediction)
        grouped = residuals.dropna(subset=["bucket"]).groupby("bucket")["residual"].agg(["count", "median"])
        model.distance_stats = grouped.to_dict(orient="index")
        return model

    def restaurant_prediction(self, restaurant_id):
        stat = self.restaurant_stats.get(restaurant_id)
        if not stat:
            return self.global_median
        count = float(stat["count"])
        weight = count / (count + SHRINKAGE)
        return weight * float(stat["median"]) + (1 - weight) * self.global_median

    def predict(self, restaurant_id, distance_km=None):
        restaurant = self.restaurant_prediction(restaurant_id)
        stat = self.distance_stats.get(distance_bucket(distance_km))
        adjustment = 0.0
        if stat and stat["count"] >= MIN_BUCKET_ROWS:
            count = float(stat["count"])
            adjustment = float(stat["median"]) * count / (count + SHRINKAGE)
        return {
            "global": self.global_median,
            "restaurant": restaurant,
            "hybrid": max(MIN_MINUTES, restaurant + adjustment),
        }


def evaluate_eta(clean, test_fraction=0.2):
    """Hold out the newest orders. Train only on orders delivered before the
    first test order was created, so future completion labels cannot leak.
    """
    if not 0 < test_fraction < 1:
        raise ValueError("test_fraction must be between zero and one.")
    if len(clean) < 20:
        raise ValueError("Need at least 20 candidate records for this exploratory test.")
    ordered = clean.sort_values(["created_at", "order_id"]).reset_index(drop=True)
    split = int(len(ordered) * (1 - test_fraction))
    if not 0 < split < len(ordered):
        raise ValueError("Invalid train/test split.")
    cutoff = ordered.iloc[split]["created_at"]
    before = ordered[ordered["created_at"] < cutoff]
    train = before[before["delivered_time"] < cutoff].copy()
    test = ordered[ordered["created_at"] >= cutoff].copy()
    if len(train) < 10 or len(test) < 5:
        raise ValueError("Too few chronological train/test records after leakage guard.")
    model = ETABaseline.fit(train)
    predictions = [model.predict(r.restaurant_id, r.distance_km) for r in test.itertuples()]
    test = pd.concat([test.reset_index(drop=True), pd.DataFrame(predictions)], axis=1)
    metrics = {}
    for key in ("global", "restaurant", "hybrid"):
        error = test[key] - test["duration"]
        absolute = error.abs()
        metrics[key] = {
            "MAE": float(absolute.mean()),
            "RMSE": float(np.sqrt((error ** 2).mean())),
            "median_absolute_error": float(absolute.median()),
            "within_10_minutes_pct": float((absolute <= 10).mean() * 100),
            "mean_signed_error": float(error.mean()),
        }
    return model, test, metrics, {
        "training_orders": len(train),
        "testing_orders": len(test),
        "unfinished_at_cutoff_excluded": len(before) - len(train),
        "test_cutoff_utc": str(cutoff),
        "test_with_distance": int(test["distance_km"].notna().sum()),
        "test_seen_restaurants": int(test["restaurant_id"].isin(model.restaurant_stats).sum()),
    }


def run_eta_evaluation(exclude_order_ids=()):
    clean, audit = load_eta_data(exclude_order_ids)
    print("\n========== ETA DATA AUDIT ==========")
    for key, value in audit.items():
        print(f"{key}: {value}")
    model, test, metrics, split = evaluate_eta(clean)
    print("\n========== CHRONOLOGICAL SPLIT ==========")
    for key, value in split.items():
        print(f"{key}: {value}")
    print(f"Global training median: {model.global_median:.2f} min")
    print("\n========== MODEL COMPARISON ==========")
    print(pd.DataFrame(metrics).T.round(2).to_string())
    print("\n========== RESTAURANT TRAINING COUNTS ==========")
    print(pd.DataFrame(model.restaurant_stats).T.round(2).to_string())
    print("\n========== DISTANCE RESIDUALS ==========")
    print(pd.DataFrame(model.distance_stats).T.round(2).to_string())
    print("\n========== HOLDOUT PREDICTIONS (MINUTES) ==========")
    print(test[["order_id", "restaurant_id", "distance_km", "duration", "global", "restaurant", "hybrid"]].round(2).to_string(index=False))
    print("\n========== ETA EVALUATION COMPLETED ==========")
    print("Experimental only: screened candidate data, not validated live ETA.")
    return {"audit": audit, "split": split, "metrics": metrics}
