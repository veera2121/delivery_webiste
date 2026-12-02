"""Shared website/Flutter favourites; register favourites_bp once in app.py."""
from flask import Blueprint, current_app, jsonify, render_template, request, session
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from extensions import db
from models import (Customer, Restaurant, MenuItem, DeliveryLocationSettings,
                    RestaurantFavourite, MenuItemFavourite, RestaurantReview, MenuItemReview)

favourites_bp = Blueprint('favourites', __name__)


def _customer_id():
    if current_user.is_authenticated and isinstance(current_user._get_current_object(), Customer):
        return current_user.id
    return None


def _error(message, status):
    return jsonify(success=False, message=message), status


@favourites_bp.after_request
def _private_response(response):
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Cookie')
    return response


@favourites_bp.get('/api/app/favourites/ids')
def favourite_ids():
    cid = _customer_id()
    if cid is None:
        return _error('Please login as a customer.', 401)
    restaurants = db.session.query(RestaurantFavourite.restaurant_id).filter_by(customer_id=cid).all()
    items = db.session.query(MenuItemFavourite.menu_item_id).filter_by(customer_id=cid).all()
    return jsonify(success=True, restaurant_ids=[r[0] for r in restaurants], item_ids=[r[0] for r in items])


def _rating_map(model, id_column, ids, restaurant_column):
    if not ids:
        return {}
    rows = (db.session.query(id_column, func.avg(model.rating), func.count(model.id))
            .join(Restaurant, Restaurant.id == restaurant_column)
            .filter(id_column.in_(ids), model.moderation_status == 'visible',
                    model.location_id == Restaurant.delivery_location_id)
            .group_by(id_column).all())
    return {i: {'rating': round(float(avg), 1), 'review_count': int(count)}
            for i, avg, count in rows if avg is not None and count > 0}


@favourites_bp.get('/api/app/favourites')
def favourites_list():
    cid = _customer_id()
    if cid is None:
        return _error('Please login as a customer.', 401)
    raw = request.args.get('location_id')
    location_id = None
    if raw is not None:
        if not raw.isascii() or not raw.isdigit() or len(raw) > 10 or not 0 < int(raw) <= 2147483647:
            return _error('Invalid location_id.', 400)
        location_id = int(raw)
    rq = (db.session.query(RestaurantFavourite, Restaurant)
          .join(Restaurant, Restaurant.id == RestaurantFavourite.restaurant_id)
          .filter(RestaurantFavourite.customer_id == cid))
    iq = (db.session.query(MenuItemFavourite, MenuItem, Restaurant)
          .join(MenuItem, MenuItem.id == MenuItemFavourite.menu_item_id)
          .join(Restaurant, Restaurant.id == MenuItem.restaurant_id)
          .filter(MenuItemFavourite.customer_id == cid))
    if location_id is not None:
        rq = rq.filter(Restaurant.delivery_location_id == location_id)
        iq = iq.filter(Restaurant.delivery_location_id == location_id)
    stores = rq.order_by(RestaurantFavourite.created_at.desc(), RestaurantFavourite.id.desc()).all()
    items = iq.order_by(MenuItemFavourite.created_at.desc(), MenuItemFavourite.id.desc()).all()
    all_stores = {r.id: r for _, r in stores}
    all_stores.update({r.id: r for _, _, r in items})
    location_ids = {r.delivery_location_id for r in all_stores.values() if r.delivery_location_id}
    locations = dict(db.session.query(DeliveryLocationSettings.id, DeliveryLocationSettings.location)
                     .filter(DeliveryLocationSettings.id.in_(location_ids)).all()) if location_ids else {}
    rr = _rating_map(RestaurantReview, RestaurantReview.restaurant_id, list(all_stores), RestaurantReview.restaurant_id)
    ir = _rating_map(MenuItemReview, MenuItemReview.menu_item_id, [i.id for _, i, _ in items], MenuItemReview.restaurant_id)

    def store_fields(r):
        return dict(restaurant_id=r.id, restaurant_name=r.name,
                    category_type=r.category_type, location_id=r.delivery_location_id,
                    location_name=locations.get(r.delivery_location_id, ''),
                    restaurant_status=r.status or '',
                    image_url=f'/static/images/restaurants/{r.id}.webp')

    result_stores = []
    for fav, r in stores:
        result_stores.append(dict(store_fields(r), id=r.id, kind='restaurants', name=r.name,
                                  **rr.get(r.id, {'rating': None, 'review_count': 0})))
    result_items = []
    for fav, item, r in items:
        # The menu is authoritative for offers, weight/pack variants and delivery.
        # Do not advertise the raw base price as a final selling price.
        result_items.append(dict(store_fields(r), id=item.id, kind='items', name=item.name,
                                 image_url=item.image_url or '',
                                 in_stock=(item.availability or '').lower() == 'yes',
                                 **ir.get(item.id, {'rating': None, 'review_count': 0})))
    return jsonify(success=True, restaurants=result_stores, items=result_items, location_id=location_id)


def _change(kind, target_id):
    cid = _customer_id()
    if cid is None:
        return _error('Please login as a customer.', 401)
    if not 0 < target_id <= 2147483647:
        return _error('Invalid ID.', 400)
    if kind == 'restaurants':
        model, target, key = RestaurantFavourite, Restaurant, 'restaurant_id'
    elif kind == 'items':
        model, target, key = MenuItemFavourite, MenuItem, 'menu_item_id'
    else:
        return _error('Unknown favourite type.', 404)
    fields = {'customer_id': cid, key: target_id}
    try:
        if request.method == 'DELETE':
            model.query.filter_by(**fields).delete(synchronize_session=False)
            db.session.commit()
            return jsonify(success=True, saved=False)
        if db.session.get(target, target_id) is None:
            return _error('This item or restaurant no longer exists.', 404)
        if model.query.filter_by(**fields).first() is None:
            db.session.add(model(**fields))
            try:
                db.session.commit()
            except IntegrityError:
                # Idempotent POST even if two devices save at the same time.
                db.session.rollback()
                if model.query.filter_by(**fields).first() is None:
                    raise
        return jsonify(success=True, saved=True)
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Favourite update failed')
        return _error('Unable to update favourites. Please try again.', 500)


@favourites_bp.route('/api/app/favourites/restaurants/<int:target_id>', methods=['POST', 'DELETE'])
def favourite_restaurant(target_id):
    return _change('restaurants', target_id)


@favourites_bp.route('/api/app/favourites/items/<int:target_id>', methods=['POST', 'DELETE'])
def favourite_item(target_id):
    return _change('items', target_id)


@favourites_bp.get('/favourites')
def favourites_page():
    name = (session.get('selected_location') or '').strip()
    location = (DeliveryLocationSettings.query.filter(func.lower(func.trim(DeliveryLocationSettings.location)) == name.lower()).first() if name else None)
    return render_template('favourites.html', favourite_location_id=location.id if location else None,
                           favourite_location_name=location.location if location else '',
                           favourite_logged_in=_customer_id() is not None)
