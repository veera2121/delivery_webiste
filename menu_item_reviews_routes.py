"""Individual menu item ratings. Register menu_item_reviews_bp once."""
from flask import Blueprint, current_app, jsonify, request
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from extensions import db
from models import Customer, MenuItem, MenuItemReview, Order, OrderItem, Restaurant

menu_item_reviews_bp = Blueprint('menu_item_reviews', __name__)


def _error(message, status):
    return jsonify(success=False, message=message), status


def _phone(value):
    digits = ''.join(c for c in str(value or '') if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else ''


def _owned_order(order_id):
    # Same Flask-Login customer session as the customer orders API.
    if not current_user.is_authenticated or not isinstance(current_user._get_current_object(), Customer):
        return None, _error('Please login as a customer.', 401)
    order = db.session.get(Order, order_id)
    if order is None:
        return None, _error('Order not found.', 404)
    # Never allow a phone match to override a stored customer ID.
    if order.customer_id is not None:
        owns = order.customer_id == current_user.id
    else:
        mobile = _phone(getattr(current_user, 'mobile', ''))
        owns = bool(mobile and mobile == _phone(order.phone))
    if not owns:
        return None, _error('This order does not belong to your account.', 403)
    return order, None


def _eligibility_error(order):
    if (order.status or '').strip().lower() not in ('delivered', 'completed'):
        return 'You can review only a delivered order.'
    restaurant = db.session.get(Restaurant, order.restaurant_id) if order.restaurant_id else None
    if not restaurant or not order.delivery_location_id:
        return 'This order is missing restaurant/location details.'
    if restaurant.delivery_location_id != order.delivery_location_id:
        return 'The order location does not match the restaurant service location.'
    return None


def _purchased_items(order):
    # food_item_id is the original MenuItem primary key in the order creation API.
    # No name-based guesses for old orders with missing IDs.
    rows = OrderItem.query.filter_by(order_id=order.id).all()
    quantities = {}
    for row in rows:
        if getattr(row, 'is_removed', False) or (row.quantity or 0) <= 0:
            continue
        item_id = getattr(row, 'food_item_id', None)
        if item_id:
            quantities[item_id] = quantities.get(item_id, 0) + row.quantity
    if not quantities:
        return []
    menu_items = MenuItem.query.filter(
        MenuItem.id.in_(list(quantities)),
        MenuItem.restaurant_id == order.restaurant_id,
    ).all()
    return [(item, quantities[item.id]) for item in sorted(menu_items, key=lambda i: i.id)]


def _review_json(review):
    return {
        'id': review.id,
        'menu_item_id': review.menu_item_id,
        'customer_name': review.customer_name or 'Customer',
        'rating': review.rating,
        'comment': review.comment or '',
        'created_at': review.created_at.isoformat() if review.created_at else None,
    }


def _location_id():
    raw = request.args.get('location_id', '').strip()
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 10 and 0 < int(raw) <= 2147483647 else None


def _rating_value(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 1 <= value <= 5:
        return value
    if isinstance(value, str) and value in ('1', '2', '3', '4', '5'):
        return int(value)
    return None


@menu_item_reviews_bp.get('/api/app/orders/<int:order_db_id>/item-review-status')
def api_item_review_status(order_db_id):
    order, error = _owned_order(order_db_id)
    if error is not None:
        return error
    reason = _eligibility_error(order)
    if reason:
        return jsonify(success=True, eligible=False, reason=reason, items=[])
    purchased = _purchased_items(order)
    existing = {r.menu_item_id: r for r in MenuItemReview.query.filter_by(order_id=order.id).all()}
    return jsonify(success=True, eligible=bool(purchased),
                   reason=None if purchased else 'No linked menu items are available for review.',
                   items=[{
                       'menu_item_id': item.id,
                       'name': item.name,
                       'image_url': item.image_url,
                       'quantity': qty,
                       'reviewed': item.id in existing,
                       'review': _review_json(existing[item.id]) if item.id in existing else None,
                   } for item, qty in purchased])


@menu_item_reviews_bp.post('/api/app/item-reviews')
def api_create_item_reviews():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return _error('A JSON object is required.', 400)
    order_id = payload.get('order_id')
    if type(order_id) is not int or not 0 < order_id <= 2147483647:
        return _error('A valid numeric database order_id is required.', 400)
    order, error = _owned_order(order_id)
    if error is not None:
        return error
    reason = _eligibility_error(order)
    if reason:
        return _error(reason, 409)
    submitted = payload.get('reviews')
    if not isinstance(submitted, list) or not 1 <= len(submitted) <= 50:
        return _error('Submit between 1 and 50 item reviews.', 400)
    purchased = {item.id for item, _ in _purchased_items(order)}
    existing = {r.menu_item_id for r in MenuItemReview.query.filter_by(order_id=order.id).all()}
    seen = set()
    validated = []
    for entry in submitted:
        if not isinstance(entry, dict):
            return _error('Invalid review.', 400)
        item_id = entry.get('menu_item_id')
        if type(item_id) is not int or item_id not in purchased:
            return _error('You can review only items purchased in this order.', 403)
        if item_id in existing or item_id in seen:
            return _error('An item in this order has already been reviewed or submitted twice.', 409)
        rating = _rating_value(entry.get('rating'))
        if rating is None:
            return _error('Choose an integer rating from 1 to 5.', 400)
        comment = entry.get('comment', '')
        if comment is None:
            comment = ''
        if not isinstance(comment, str) or len(comment.strip()) > 2000:
            return _error('Review must be 2000 characters or fewer.', 400)
        seen.add(item_id)
        validated.append((item_id, rating, comment.strip()))
    # Derive identity, restaurant and location from the authenticated order.
    # The caller cannot supply or override them.
    name = str(getattr(order, 'customer_name', None) or 'Customer')[:120]
    rows = [MenuItemReview(
        order_id=order.id, menu_item_id=item_id, restaurant_id=order.restaurant_id,
        location_id=order.delivery_location_id, customer_id=current_user.id,
        customer_name=name, rating=rating, comment=comment or None,
    ) for item_id, rating, comment in validated]
    try:
        db.session.add_all(rows)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return _error('A review may already exist or its linked data changed. Refresh and retry.', 409)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Menu item review save failed')
        return _error('Unable to save reviews right now.', 500)
    return jsonify(success=True, message='Thank you for reviewing your items!',
                   reviews=[_review_json(row) for row in rows]), 201


@menu_item_reviews_bp.get('/api/app/restaurants/<int:restaurant_id>/item-ratings')
def api_item_ratings_summary(restaurant_id):
    location_id = _location_id()
    if location_id is None:
        return _error('A valid location_id is required.', 400)
    restaurant = db.session.get(Restaurant, restaurant_id)
    if not restaurant:
        return _error('Restaurant not found.', 404)
    if restaurant.delivery_location_id != location_id:
        return jsonify(success=True, restaurant_id=restaurant_id, location_id=location_id, ratings={})
    # One grouped SQL query for every dish rating on the menu. No N+1 API calls.
    rows = (db.session.query(MenuItemReview.menu_item_id, func.avg(MenuItemReview.rating), func.count(MenuItemReview.id))
            .join(MenuItem, MenuItem.id == MenuItemReview.menu_item_id)
            .filter(MenuItemReview.restaurant_id == restaurant_id,
                    MenuItemReview.location_id == location_id,
                    MenuItemReview.moderation_status == "visible",
                    MenuItem.restaurant_id == restaurant_id)
            .group_by(MenuItemReview.menu_item_id).all())
    ratings = {str(item_id): {'rating': round(float(avg), 1), 'review_count': count}
               for item_id, avg, count in rows}
    result = dict(success=True, restaurant_id=restaurant_id,
                  location_id=location_id, ratings=ratings)

    # Legacy Home discovery rows sometimes contain a product name but no ID.
    # Resolve only exact names unique across the entire restaurant menu, not
    # merely across rated items. Never guess when duplicate names exist.
    if request.args.get('include_menu_names') == '1':
        unique_names = {}
        if ratings:
            names = (db.session.query(MenuItem.name, func.min(MenuItem.id))
                     .filter(MenuItem.restaurant_id == restaurant_id)
                     .group_by(MenuItem.name)
                     .having(func.count(MenuItem.id) == 1).all())
            unique_names = {name: item_id for name, item_id in names
                            if name and str(item_id) in ratings}
        result['menu_item_ids_by_name'] = unique_names
    return jsonify(result)


@menu_item_reviews_bp.get('/api/app/menu-items/<int:menu_item_id>/reviews')
def api_item_reviews_list(menu_item_id):
    location_id = _location_id()
    if location_id is None:
        return _error('A valid location_id is required.', 400)
    item = db.session.get(MenuItem, menu_item_id)
    if not item:
        return _error('Menu item not found.', 404)
    restaurant = db.session.get(Restaurant, item.restaurant_id)
    try:
        page = max(1, min(1000000, int(request.args.get('page', '1'))))
        per_page = max(1, min(50, int(request.args.get('per_page', '10'))))
    except (TypeError, ValueError):
        return _error('page and per_page must be integers.', 400)
    if not restaurant or restaurant.delivery_location_id != location_id:
        return jsonify(success=True, menu_item_id=menu_item_id, location_id=location_id,
                       rating=None, review_count=0, reviews=[], page=page, per_page=per_page)
    query = MenuItemReview.query.filter_by(menu_item_id=menu_item_id,
                                          restaurant_id=item.restaurant_id, location_id=location_id,
                                          moderation_status="visible")
    avg, count = query.with_entities(func.avg(MenuItemReview.rating), func.count(MenuItemReview.id)).one()
    reviews = query.order_by(MenuItemReview.created_at.desc(), MenuItemReview.id.desc()).offset((page-1)*per_page).limit(per_page).all()
    return jsonify(success=True, menu_item_id=menu_item_id, location_id=location_id,
                   rating=round(float(avg), 1) if avg is not None else None,
                   review_count=count, reviews=[_review_json(r) for r in reviews], page=page, per_page=per_page)
