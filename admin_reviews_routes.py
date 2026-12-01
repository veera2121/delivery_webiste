"""Admin moderation for both review types. Uses existing admin session login."""
from datetime import datetime
from secrets import token_urlsafe, compare_digest

from flask import (Blueprint, abort, current_app, flash, redirect,
                   render_template, request, session, url_for)
from sqlalchemy import func, literal, or_, cast, String
from sqlalchemy.exc import SQLAlchemyError
from extensions import db
from models import Restaurant, RestaurantReview, MenuItem, MenuItemReview, Order

admin_reviews_bp = Blueprint('admin_reviews', __name__, url_prefix='/admin')
MODELS = {'restaurant': RestaurantReview, 'item': MenuItemReview}
STATES = ('visible', 'hidden', 'deleted')


@admin_reviews_bp.before_request
def require_admin():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))


def _token():
    if not session.get('_review_moderation_csrf'):
        session['_review_moderation_csrf'] = token_urlsafe(32)
    return session['_review_moderation_csrf']


def _filters():
    return dict(kind=request.values.get('kind', 'all'),
                status=request.values.get('status', 'all'),
                restaurant_id=max(0, request.values.get('restaurant_id', 0, type=int)),
                location_id=max(0, request.values.get('location_id', 0, type=int)),
                rating=request.values.get('rating', 0, type=int),
                q=request.values.get('q', '').strip()[:200],
                page=max(1, min(100000, request.values.get('page', 1, type=int))))


def _review_query(kind, filters):
    model = MODELS[kind]
    columns = [literal(kind).label('kind'), model.id.label('id'),
               model.restaurant_id.label('restaurant_id'), Restaurant.name.label('restaurant_name'),
               model.location_id.label('location_id'), model.order_id.label('order_db_id'),
               Order.order_id.label('order_number'), model.customer_name.label('customer_name'),
               model.rating.label('rating'), model.comment.label('comment'),
               model.created_at.label('created_at'), model.moderation_status.label('status'),
               model.moderation_reason.label('reason'), model.moderated_at.label('moderated_at'),
               (MenuItem.name if kind == 'item' else literal('')).label('item_name')]
    query = (db.session.query(*columns).select_from(model)
             .outerjoin(Restaurant, Restaurant.id == model.restaurant_id)
             .outerjoin(Order, Order.id == model.order_id))
    if kind == 'item':
        query = query.outerjoin(MenuItem, MenuItem.id == model.menu_item_id)
    if filters['status'] in STATES:
        query = query.filter(model.moderation_status == filters['status'])
    if filters['restaurant_id']:
        query = query.filter(model.restaurant_id == filters['restaurant_id'])
    if filters['location_id']:
        query = query.filter(model.location_id == filters['location_id'])
    if 1 <= filters['rating'] <= 5:
        query = query.filter(model.rating == filters['rating'])
    if filters['q']:
        term = filters['q'].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        fields = [model.customer_name, model.comment, Restaurant.name,
                  cast(Order.order_id, String), cast(model.order_id, String)]
        if kind == 'item':
            fields.append(MenuItem.name)
        query = query.filter(or_(*(f.ilike('%' + term + '%', escape='\\') for f in fields)))
    return query


@admin_reviews_bp.get('/reviews')
def index():
    filters = _filters()
    if filters['kind'] not in ('all', 'restaurant', 'item'):
        filters['kind'] = 'all'
    if filters['status'] not in ('all', *STATES):
        filters['status'] = 'all'
    counts = {k: {s: 0 for s in STATES} for k in MODELS}
    for kind, model in MODELS.items():
        for state, count in db.session.query(model.moderation_status, func.count(model.id)).group_by(model.moderation_status):
            counts[kind][state] = count
    queries = [_review_query(k, filters) for k in MODELS if filters['kind'] in ('all', k)]
    union = queries[0].union_all(*queries[1:]) if len(queries) > 1 else queries[0]
    # Query the union's subquery so mixed review IDs have stable ordering.
    source = union.subquery()
    combined = db.session.query(source)
    total = combined.count()
    per_page = 30
    pages = max(1, (total + per_page - 1) // per_page)
    filters['page'] = min(filters['page'], pages)
    rows = (combined.order_by(source.c.created_at.desc(), source.c.kind, source.c.id.desc())
            .offset((filters['page'] - 1) * per_page).limit(per_page).all())
    restaurants = db.session.query(Restaurant.id, Restaurant.name).order_by(Restaurant.name).all()
    # Historical IDs are taken from reviews, not guessed from legacy restaurant location text.
    location_ids = sorted({v for model in MODELS.values() for (v,) in
                           db.session.query(model.location_id).distinct() if v is not None})
    return render_template('admin/reviews.html', rows=rows, filters=filters,
                           counts=counts, restaurants=restaurants, location_ids=location_ids,
                           total=total, pages=pages, moderation_csrf=_token())


@admin_reviews_bp.post('/reviews/<kind>/<int:review_id>/moderate')
def moderate(kind, review_id):
    expected = session.get('_review_moderation_csrf', '')
    supplied = request.form.get('moderation_csrf', '')
    if not expected or not compare_digest(expected, supplied):
        abort(400, 'Invalid moderation token. Refresh the page.')
    model = MODELS.get(kind)
    if model is None:
        abort(404)
    action = request.form.get('action', '')
    reason = request.form.get('reason', '').strip()
    if action not in ('hide', 'restore', 'delete') or len(reason) > 500:
        abort(400)
    if action in ('hide', 'delete') and not reason:
        flash('A moderation reason is required for hiding or deleting a review.', 'danger')
        return redirect(url_for('admin_reviews.index', **_filters()))
    # Lock the record when supported (PostgreSQL) to serialize moderation changes.
    review = model.query.filter_by(id=review_id).with_for_update().first_or_404()
    state = review.moderation_status
    allowed = {'hide': ('visible',), 'restore': ('hidden', 'deleted'),
               'delete': ('visible', 'hidden')}
    if state not in allowed[action]:
        flash('Review status already changed. Refresh and retry.', 'warning')
        return redirect(url_for('admin_reviews.index', **_filters()))
    review.moderation_status = {'hide': 'hidden', 'restore': 'visible', 'delete': 'deleted'}[action]
    review.moderation_reason = reason or 'Restored by admin'
    review.moderated_at = datetime.utcnow()
    try:
        db.session.commit()
        flash('Review updated successfully.', 'success')
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Review moderation failed')
        flash('Could not update review. Please retry.', 'danger')
    return redirect(url_for('admin_reviews.index', **_filters()))
