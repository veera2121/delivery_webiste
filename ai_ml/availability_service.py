# ============================================================
# RUCHIGO ML LIVE AVAILABILITY SERVICE
# ============================================================

from models import Restaurant
from users.restaurant_control import get_restaurant_order_control


SUPPORTED_SERVICES = {
    "restaurant",
    "bakery",
    "grocery"
}


def get_live_restaurant_status(
    location_id,
    service="restaurant"
):

    location_id = int(location_id)
    service = str(service).strip().lower()

    if service not in SUPPORTED_SERVICES:
        raise ValueError("Invalid service type")

    restaurants = Restaurant.query.filter_by(
        delivery_location_id=location_id,
        category_type=service
    ).all()

    result = {}

    for restaurant in restaurants:

        control = get_restaurant_order_control(
            restaurant,
            persist_auto_resume=False
        )

        result[int(restaurant.id)] = {
            "restaurant_id": int(restaurant.id),
            "name": restaurant.name,
            "allowed": bool(control.get("allowed")),
            "reason": control.get("reason"),
            "message": control.get("message")
        }

    return result


def get_available_restaurant_ids(
    location_id,
    service="restaurant"
):

    statuses = get_live_restaurant_status(
        location_id=location_id,
        service=service
    )

    return {
        restaurant_id
        for restaurant_id, status in statuses.items()
        if status["allowed"]
    }

