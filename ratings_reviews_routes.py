"""Restaurant-level reviews for RucHiGO (separate from menu item reviews).

Register ratings_reviews_bp once in the Flask app.
Private endpoints require the same Flask-Login customer session as item reviews.
POST /api/app/reviews accepts a numeric database order_id, rating and comment.
"""
from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from extensions import db
from models import Customer, Order, Restaurant, RestaurantReview

ratings_reviews_bp = Blueprint("ratings_reviews", __name__)


def _rr_error(message, status):
    return jsonify(success=False, message=message), status


def _rr_normalize_phone(value):
    digits = "".join(ch for ch in str(value or "") if ch.isascii() and ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def _rr_owned_order(order_db_id):
    # Match the working item-review API. A supplied phone is never proof of ownership.
    if not current_user.is_authenticated or not isinstance(
        current_user._get_current_object(), Customer
    ):
        return None, _rr_error("Please login as a customer.", 401)

    order = db.session.get(Order, order_db_id)
    if order is None:
        return None, _rr_error("Order not found.", 404)

    if order.customer_id is not None:
        owns = order.customer_id == current_user.id
    else:
        # Legacy orders only: rely on the authenticated account's verified mobile.
        # Never override a non-null customer_id with a phone match.
        mobile = _rr_normalize_phone(getattr(current_user, "mobile", ""))
        owns = bool(mobile and mobile == _rr_normalize_phone(order.phone))

    if not owns:
        return None, _rr_error("This order does not belong to your account.", 403)
    return order, None


def _rr_eligibility_error(order):
    if (order.status or "").strip().lower() not in {"delivered", "completed"}:
        return "You can review only a delivered order."
    if not order.restaurant_id or not order.delivery_location_id:
        return "This order is missing restaurant/location details. Please contact support."
    restaurant = db.session.get(Restaurant, order.restaurant_id)
    if restaurant is None:
        return "Restaurant not found for this order."
    if restaurant.delivery_location_id != order.delivery_location_id:
        return "The order location does not match this restaurant's service location."
    return None


def _rr_positive_id(value):
    if type(value) is int:
        result = value
    elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 10:
        result = int(value)
    else:
        return None
    return result if 0 < result <= 2147483647 else None


def _rr_rating_value(value):
    if type(value) is int and 1 <= value <= 5:
        return value
    if isinstance(value, str) and value in {"1", "2", "3", "4", "5"}:
        return int(value)
    return None


def _rr_review_json(review, private=False):
    result = {
        "id": review.id,
        "restaurant_id": review.restaurant_id,
        "location_id": review.location_id,
        "customer_name": review.customer_name or "Customer",
        "rating": int(review.rating),
        "comment": review.comment or "",
        "created_at": review.created_at.isoformat() if review.created_at else None,
    }
    # Order identifiers are not necessary in publicly visible review lists.
    if private:
        result["order_id"] = review.order_id
    return result


@ratings_reviews_bp.get("/api/app/restaurants/<int:restaurant_id>/reviews")
def api_restaurant_reviews_list(restaurant_id):
    location_id = _rr_positive_id(request.args.get("location_id", "").strip())
    if location_id is None:
        return _rr_error("A valid location_id is required.", 400)

    restaurant = db.session.get(Restaurant, restaurant_id)
    if restaurant is None:
        return _rr_error("Restaurant not found.", 404)

    try:
        page = max(1, min(1000000, int(request.args.get("page", "1"))))
        per_page = max(1, min(50, int(request.args.get("per_page", "10"))))
    except (TypeError, ValueError):
        return _rr_error("page and per_page must be integers.", 400)

    # Strict location isolation for public ratings and comments.
    if restaurant.delivery_location_id != location_id:
        return jsonify(success=True, restaurant_id=restaurant_id,
                       location_id=location_id, rating=None, review_count=0,
                       reviews=[], page=page, per_page=per_page)

    query = RestaurantReview.query.filter_by(
        restaurant_id=restaurant_id, location_id=location_id, moderation_status="visible"
    )
    average, review_count = db.session.query(
        func.avg(RestaurantReview.rating), func.count(RestaurantReview.id)
    ).filter_by(restaurant_id=restaurant_id, location_id=location_id, moderation_status="visible").one()

    reviews = query.order_by(
        RestaurantReview.created_at.desc(), RestaurantReview.id.desc()
    ).offset((page - 1) * per_page).limit(per_page).all()

    return jsonify(
        success=True, restaurant_id=restaurant_id, location_id=location_id,
        rating=round(float(average), 1) if average is not None else None,
        review_count=review_count, reviews=[_rr_review_json(r) for r in reviews],
        page=page, per_page=per_page,
    )


@ratings_reviews_bp.post("/api/app/reviews")
def api_restaurant_review_create():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _rr_error("A JSON object is required.", 400)

    # Only the database order ID is accepted; never ambiguously match a public code.
    order_id = _rr_positive_id(payload.get("order_id"))
    if order_id is None:
        return _rr_error("A valid numeric database order_id is required.", 400)
    order, error = _rr_owned_order(order_id)
    if error is not None:
        return error

    reason = _rr_eligibility_error(order)
    if reason:
        return _rr_error(reason, 409)

    rating = _rr_rating_value(payload.get("rating"))
    if rating is None:
        return _rr_error("Choose an integer rating from 1 to 5.", 400)
    comment = payload.get("comment", "")
    if comment is None:
        comment = ""
    if not isinstance(comment, str) or len(comment.strip()) > 2000:
        return _rr_error("Review must be 2000 characters or fewer.", 400)

    existing = RestaurantReview.query.filter_by(order_id=order.id).first()
    if existing is not None:
        return _rr_error("This order has already been reviewed.", 409)

    # Identity and location are derived from the server, not the request body.
    review = RestaurantReview(
        restaurant_id=order.restaurant_id,
        location_id=order.delivery_location_id,
        order_id=order.id,
        customer_id=current_user.id,
        customer_name=str(order.customer_name or "Customer")[:120],
        phone=_rr_normalize_phone(order.phone),
        rating=rating,
        comment=comment.strip() or None,
    )
    try:
        db.session.add(review)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _rr_error("A review may already exist or its linked data changed. Refresh and retry.", 409)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Restaurant review save failed")
        return _rr_error("Unable to save the review right now.", 500)

    return jsonify(success=True, message="Thank you for reviewing your order!",
                   review=_rr_review_json(review, private=True)), 201


@ratings_reviews_bp.get("/api/app/orders/<int:order_db_id>/review-status")
def api_order_review_status(order_db_id):
    order, error = _rr_owned_order(order_db_id)
    if error is not None:
        return error
    review = RestaurantReview.query.filter_by(order_id=order.id).first()
    reason = _rr_eligibility_error(order)
    return jsonify(
        success=True, eligible=reason is None, reason=reason,
        reviewed=review is not None,
        review=_rr_review_json(review, private=True) if review else None,
    )
