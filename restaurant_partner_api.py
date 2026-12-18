"""
RucHiGO Restaurant Partners API
================================

Add this file as: restaurant_partner_api.py

In app.py, AFTER app, db, csrf, socketio and model imports are initialized,
add:

    from restaurant_partner_api import register_restaurant_partner_api
    register_restaurant_partner_api(
        app, socketio, csrf,
        whatsapp_sender=send_whatsapp_order_update,
        customer_push_sender=send_order_push_to_customer,
    )

Register after both notification helpers are defined (or imported).

This module reuses the existing RestaurantUser, Restaurant, Order, OrderItem,
MenuItem and SQLAlchemy models. It does not create tables or modify the DB.

Authentication:
- POST /api/restaurant-partner/login returns a signed bearer token.
- Flutter sends: Authorization: Bearer <token>
- Tokens expire after 30 days. Logout on the client by deleting the token.

Set a strong, private SECRET_KEY environment variable in production.
"""

from datetime import datetime, timedelta
from functools import wraps
import json
import os
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy import func
from sqlalchemy.orm import joinedload

from extensions import db
from partner_finance_report import date_range as _finance_date_range, delivered_report, iso_utc as _iso_utc
from partner_order_reminders import register_partner_reminder_cli, configuration as _reminder_config, eligible_since as _reminder_eligible_since
from models import Restaurant, RestaurantUser, Order, OrderItem, MenuItem, RestaurantOffer, RestaurantPartnerDeviceToken


restaurant_partner_api = Blueprint(
    "restaurant_partner_api",
    __name__,
    url_prefix="/api/restaurant-partner",
)

TOKEN_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


# Restaurant-side statuses that the API allows the restaurant to set.
# Delivery-only statuses are intentionally excluded.
RESTAURANT_ALLOWED_STATUSES = {
    "Accepted",
    "Confirmed",
    "Preparing",
    "Ready",
    "Rejected",
    "Cancelled",
}
DELIVERY_ONLY_STATUSES = {
    "Assignment Pending",
    "Started",
    "Picked Up",
    "Out for Delivery",
    "Delivered",
}


def _serializer():
    secret = current_app.config.get("SECRET_KEY")
    if not secret or secret == "my-super-secret-key-123":
        # Avoid issuing mobile API tokens with the development fallback secret.
        raise RuntimeError(
            "Set a strong SECRET_KEY environment variable before enabling "
            "Restaurant Partners API authentication."
        )
    return URLSafeTimedSerializer(secret, salt="ruchigo-restaurant-partner-api-v1")


def _json_error(message, status=400):
    return jsonify({"success": False, "message": message}), status


def _float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _iso(value):
    return value.isoformat() if value else None


def _restaurant_token(user):
    return _serializer().dumps({
        "user_id": user.id,
        "restaurant_id": user.restaurant_id,
        "kind": "restaurant_partner",
    })


def restaurant_partner_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        scheme, _, token = header.partition(" ")

        if scheme.lower() != "bearer" or not token.strip():
            return _json_error("Authentication token required.", 401)

        try:
            payload = _serializer().loads(
                token.strip(),
                max_age=TOKEN_MAX_AGE_SECONDS,
            )
        except SignatureExpired:
            return _json_error("Session expired. Please log in again.", 401)
        except (BadSignature, ValueError, TypeError):
            return _json_error("Invalid authentication token.", 401)
        except RuntimeError:
            current_app.logger.exception("Restaurant API secret configuration error")
            return _json_error("Authentication is not configured on the server.", 500)

        if payload.get("kind") != "restaurant_partner":
            return _json_error("Invalid token type.", 401)

        user = db.session.get(RestaurantUser, payload.get("user_id"))
        if not user or user.restaurant_id != payload.get("restaurant_id"):
            return _json_error("Restaurant account not found.", 401)

        restaurant = db.session.get(Restaurant, user.restaurant_id)
        if not restaurant:
            return _json_error("Restaurant not found.", 401)

        # Optional account status check. Do not assume every deployment has
        # the same status values; only explicitly suspended/inactive is blocked.
        restaurant_status = str(getattr(restaurant, "status", "") or "").lower()
        if restaurant_status in {"suspended", "inactive", "disabled"}:
            return _json_error("This restaurant account is not active.", 403)

        request.restaurant_partner_user = user
        request.restaurant_partner_restaurant = restaurant
        return fn(*args, **kwargs)

    return wrapper


def _pickup_details(order):
    """Only a committed pickup state confirms handover.

    'Out for Delivery' is also used when a rider accepts the assignment, so it
    alone cannot establish that the rider collected the food.
    """
    def key(value):
        return str(value or "").strip().lower().replace(" ", "_")

    status = key(getattr(order, "status", None))
    pickup_status = key(getattr(order, "pickup_status", None))
    rider_id = getattr(order, "delivery_person_id", None)
    rider = getattr(order, "delivery_person", None) if rider_id is not None else None
    scanned_at = getattr(order, "pickup_qr_scanned_at", None)
    verified_at = getattr(order, "pickup_verified_at", None)
    restaurant_confirmed_at = getattr(order, "pickup_restaurant_confirmed_at", None)

    pickup_workflow = {
        "ready", "assignment_pending", "out_for_delivery", "picked_up",
        "started", "delivered", "completed"
    }
    confirmed = (
        status in pickup_workflow and
        pickup_status in {"qr_verified", "restaurant_confirmed", "picked_up"}
    )
    if confirmed:
        stage = "confirmed"
    elif status in {"picked_up", "started", "delivered", "completed"}:
        # Historical/manual delivery status is useful, but is not QR proof.
        stage = "recorded"
    elif status in {"ready", "assignment_pending", "out_for_delivery"}:
        stage = "awaiting_pickup"
    else:
        stage = "not_applicable"

    return {
        "pickup_status": pickup_status,
        "rider_response": getattr(order, "rider_response", None) or "",
        "delivery_person_name": getattr(rider, "name", None) or "",
        "pickup_qr_scanned_at": _iso_utc(scanned_at),
        "pickup_verified_at": _iso_utc(verified_at),
        "pickup_restaurant_confirmed_at": _iso_utc(restaurant_confirmed_at),
        "handover_stage": stage,
        "handover_confirmed": confirmed,
        "handover_qr_verified": confirmed and (pickup_status == "qr_verified" or scanned_at is not None),
        "handover_confirmed_at": _iso_utc(
            restaurant_confirmed_at or verified_at or scanned_at
        ) if confirmed else None,
    }


def _order_json(order, include_items=True):
    items = []
    if include_items:
        for item in (getattr(order, "items", None) or []):
            items.append({
                "id": getattr(item, "id", None),
                "name": getattr(item, "item_name", None) or "",
                "quantity": int(getattr(item, "quantity", 0) or 0),
                "price": _float(getattr(item, "price", 0)),
                "weight": getattr(item, "weight", None) or "",
                "category": getattr(item, "category", None) or "",
                "unit": getattr(item, "unit", None) or "",
                "item_type": getattr(item, "item_type", None) or "",
                "image_url": getattr(item, "image_url", None) or "",
            })


    # Deliberately do not return the delivery OTP in restaurant APIs.
    reminder_time = _reminder_eligible_since(order)
    return {
        "id": order.id,
        "order_id": getattr(order, "order_id", None) or str(order.id),
        "restaurant_id": getattr(order, "restaurant_id", None),
        "status": getattr(order, "status", None) or "Pending",
        "customer_name": getattr(order, "customer_name", None) or "",
        "items": items,
        "items_count": len(items),
        "items_total": _float(getattr(order, "items_total", 0)),
        "discount": _float(getattr(order, "discount", 0)),
        "restaurant_offer_discount": _float(
            getattr(order, "restaurant_offer_discount", 0)
        ),
        "delivery_charge": _float(getattr(order, "delivery_charge", 0)),
        "final_total": _float(
            order.get_final_total()
            if callable(getattr(order, "get_final_total", None))
            else getattr(order, "final_total", 0)
        ),
        "payment_type": getattr(order, "payment_type", None) or "",
        "payment_status": getattr(order, "payment_status", None) or "",
        "payment_method_used": getattr(order, "payment_method_used", None) or "",
        "order_type": getattr(order, "order_type", None) or "",
        "delivery_person_id": getattr(order, "delivery_person_id", None),
        **_pickup_details(order),
        "reminder_eligible_at": (
            reminder_time.isoformat() + ("Z" if reminder_time.tzinfo is None else "")
            if reminder_time else None
        ),
        "created_at": _iso(getattr(order, "created_at", None)),
        "updated_at": _iso(getattr(order, "updated_at", None)),
        "delivered_time": _iso(getattr(order, "delivered_time", None)),
        "cancel_reason": getattr(order, "cancel_reason", None) or "",
    }


def _get_owned_order(restaurant_id, order_id):
    return Order.query.filter_by(
        id=order_id,
        restaurant_id=restaurant_id,
    ).first()


def _dispatch_when_ready(order):
    """Call the existing dispatch service after an order becomes Ready."""
    try:
        from dispatch_service import auto_assign_order
        result = auto_assign_order(order)
        current_app.logger.info(
            "Restaurant API dispatch result for order %s: %r",
            getattr(order, "order_id", order.id),
            result,
        )
        return result
    except Exception:
        current_app.logger.exception(
            "Auto-dispatch failed for order %s",
            getattr(order, "order_id", order.id),
        )
        # The order status remains Ready; dispatch can be retried operationally.
        return None


def _emit_customer_status(order):
    """Keep the existing customer tracking Socket.IO event compatible."""
    socketio = current_app.extensions.get("ruchigo_restaurant_socketio")
    if not socketio:
        return
    try:
        socketio.emit(
            "order_status_update",
            {
                "order_id": order.id,
                "public_order_id": getattr(order, "order_id", None),
                "status": order.status,
            },
            room=f"order_{order.id}",
        )
    except Exception:
        current_app.logger.exception("Could not emit order status update")


@restaurant_partner_api.post("/login")
def restaurant_partner_login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip()
    password = data.get("password")

    if not username or not isinstance(password, str) or not password:
        return _json_error("Username and password are required.", 400)

    user = RestaurantUser.query.filter_by(username=username).first()
    if not user or not user.check_password(password):
        return _json_error("Invalid username or password.", 401)

    restaurant = db.session.get(Restaurant, user.restaurant_id)
    if not restaurant:
        return _json_error("Restaurant account is not linked to a restaurant.", 403)

    status = str(getattr(restaurant, "status", "") or "").lower()
    if status in {"suspended", "inactive", "disabled"}:
        return _json_error("This restaurant account is not active.", 403)

    try:
        token = _restaurant_token(user)
    except RuntimeError:
        current_app.logger.exception("Set SECRET_KEY before issuing API tokens")
        return _json_error("Authentication is not configured on the server.", 500)

    return jsonify({
        "success": True,
        "message": "Login successful.",
        "token": token,
        "token_type": "Bearer",
        "expires_in": TOKEN_MAX_AGE_SECONDS,
        "user": {
            "id": user.id,
            "username": user.username,
            "restaurant_id": restaurant.id,
            "restaurant_name": restaurant.name or "",
        },
    })


@restaurant_partner_api.get("/me")
@restaurant_partner_required
def restaurant_partner_me():
    user = request.restaurant_partner_user
    restaurant = request.restaurant_partner_restaurant
    return jsonify({
        "success": True,
        "user": {
            "id": user.id,
            "username": user.username,
        },
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name or "",
            "address": getattr(restaurant, "address", None) or "",
            "phone": getattr(restaurant, "phone", None) or "",
            "email": getattr(restaurant, "email", None) or "",
            "location": getattr(restaurant, "location", None) or "",
            "status": getattr(restaurant, "status", None) or "",
            "is_accepting_orders": bool(
                getattr(restaurant, "is_accepting_orders", True)
            ),
            "opening_time": str(getattr(restaurant, "opening_time", "") or ""),
            "closing_time": str(getattr(restaurant, "closing_time", "") or ""),
            "is_visible": bool(getattr(restaurant, "is_visible", True)),
            "is_accepting_orders": bool(getattr(restaurant, "is_accepting_orders", True)),
        },
    })


@restaurant_partner_api.post("/logout")
@restaurant_partner_required
def restaurant_partner_logout():
    # Signed bearer tokens are stateless. The Flutter app must delete its
    # locally stored token. A server-side token blacklist would require storage.
    return jsonify({
        "success": True,
        "message": "Logged out. Delete the stored token on this device.",
    })


@restaurant_partner_api.get("/dashboard")
@restaurant_partner_required
def restaurant_partner_dashboard():
    restaurant = request.restaurant_partner_restaurant
    from partner_finance_report import IST, utc_boundary
    try:
        report_start, report_end = _finance_date_range(request.args, default_days=1)
    except (ValueError, OverflowError, TypeError) as exc:
        return _json_error(str(exc), 400)
    summary, _ = delivered_report(restaurant.id, report_start, report_end)
    local_today = datetime.now(IST).date()
    today_start = utc_boundary(local_today)
    tomorrow_start = utc_boundary(local_today + timedelta(days=1))
    week_start = utc_boundary(local_today - timedelta(days=6))

    base = Order.query.filter_by(restaurant_id=restaurant.id)
    today_orders = base.filter(
        Order.created_at >= today_start,
        Order.created_at < tomorrow_start,
    ).all()
    week_orders = base.filter(Order.created_at >= week_start).all()

    active_statuses = {
        "Pending", "Placed", "Accepted", "Confirmed", "Preparing",
        "Ready", "Assignment Pending", "Out for Delivery", "Started",
    }
    today_earnings = sum(
        _float(
            o.get_final_total()
            if callable(getattr(o, "get_final_total", None))
            else getattr(o, "final_total", 0)
        )
        for o in today_orders
        if (getattr(o, "status", "") or "").lower() not in {
            "cancelled", "canceled", "rejected", "declined", "pending payment"
        }
    )
    week_earnings = sum(
        _float(
            o.get_final_total()
            if callable(getattr(o, "get_final_total", None))
            else getattr(o, "final_total", 0)
        )
        for o in week_orders
        if (getattr(o, "status", "") or "").lower() not in {
            "cancelled", "canceled", "rejected", "declined", "pending payment"
        }
    )

    return _partner_settlement_response({
        "success": True,
        "restaurant": {
            "id": restaurant.id,
            "name": restaurant.name or "",
            "is_accepting_orders": bool(
                getattr(restaurant, "is_accepting_orders", True)
            ),
        },
        "settlement_summary": summary,
        "stats": {
            "today_order_value": round(today_earnings, 2),
            "delivered_revenue": summary["original_amount"],
            "delivered_revenue_before_commission": summary["original_amount"],
            "delivered_revenue_after_commission": summary["after_commission"],
            "delivered_commission": summary["commission_amount"],
            "active_order_value": round(sum(
                _float(o.get_final_total() if callable(getattr(o, "get_final_total", None)) else getattr(o, "final_total", 0))
                for o in base.all() if (o.status or "") in active_statuses
            ), 2),
            "today_orders": len(today_orders),
            "delivered_today": sum(
                1 for o in today_orders if o.status == "Delivered"
            ),
            "pending_today": sum(
                1 for o in today_orders
                if (o.status or "").lower() in {"pending", "placed", "pending payment"}
            ),
            "cancelled_today": sum(
                1 for o in today_orders
                if (o.status or "").lower() in {"cancelled", "canceled", "rejected", "declined"}
            ),
            "active_orders": sum(
                1 for o in base.all() if (o.status or "") in active_statuses
            ),
            "today_earnings": round(today_earnings, 2),
            "today_cod_amount": round(sum(
                _float(getattr(o, "get_final_total", lambda: getattr(o, "final_total", 0))())
                for o in today_orders
                if (getattr(o, "payment_type", "") or "").lower() == "cod"
                and (o.status or "").lower() not in {"cancelled", "canceled", "rejected", "declined"}
            ), 2),
            "today_online_amount": round(sum(
                _float(getattr(o, "get_final_total", lambda: getattr(o, "final_total", 0))())
                for o in today_orders
                if (getattr(o, "payment_type", "") or "").lower() == "online"
                and (o.status or "").lower() not in {"cancelled", "canceled", "rejected", "declined"}
            ), 2),
            "weekly_orders": len(week_orders),
            "weekly_earnings": round(week_earnings, 2),
        },
    })


@restaurant_partner_api.get("/orders")
@restaurant_partner_required
def restaurant_partner_orders():
    restaurant = request.restaurant_partner_restaurant
    page = max(request.args.get("page", 1, type=int), 1)
    per_page = request.args.get("per_page", DEFAULT_PAGE_SIZE, type=int)
    per_page = min(max(per_page or DEFAULT_PAGE_SIZE, 1), MAX_PAGE_SIZE)
    status = (request.args.get("status") or "").strip()

    query = Order.query.filter_by(restaurant_id=restaurant.id)
    if status:
        query = query.filter(func.lower(Order.status) == status.lower())

    pagination = query.options(
        joinedload(Order.delivery_person)
    ).order_by(Order.created_at.desc(), Order.id.desc()).paginate(
        page=page,
        per_page=per_page,
        error_out=False,
    )

    try:
        reminder_seconds, reminder_max_age = _reminder_config()
    except (ValueError, TypeError):
        current_app.logger.exception("Invalid partner reminder configuration")
        reminder_seconds, reminder_max_age = 30, 60

    return jsonify({
        "success": True,
        "reminder_seconds": reminder_seconds,
        "reminder_minutes": reminder_seconds / 60,
        "reminder_max_age_minutes": reminder_max_age,
        "orders": [_order_json(o) for o in pagination.items],
        "pagination": {
            "page": pagination.page,
            "per_page": pagination.per_page,
            "total": pagination.total,
            "pages": pagination.pages,
            "has_next": pagination.has_next,
            "has_prev": pagination.has_prev,
        },
    })


@restaurant_partner_api.get("/orders/<int:order_id>")
@restaurant_partner_required
def restaurant_partner_order_detail(order_id):
    restaurant = request.restaurant_partner_restaurant
    order = _get_owned_order(restaurant.id, order_id)
    if not order:
        return _json_error("Order not found.", 404)
    return jsonify({"success": True, "order": _order_json(order)})


def _notify_customer_status(order, status):
    """Reuse the application's existing customer notification helpers.

    Call after the status commit and before dispatch can change order.status.
    Notification failures must not undo the committed order status.
    """
    order_number = getattr(order, "order_id", None) or order.id
    whatsapp_sender = current_app.extensions.get(
        "ruchigo_partner_whatsapp_sender"
    )
    push_sender = current_app.extensions.get(
        "ruchigo_partner_customer_push_sender"
    )

    if callable(whatsapp_sender):
        try:
            result = whatsapp_sender(order=order, status_text=status)
            print(
                f"RESTAURANT PARTNER WHATSAPP: order={order_number} "
                f"status={status} result={result!r}",
                flush=True,
            )
            if not result:
                current_app.logger.warning(
                    "Restaurant partner WhatsApp returned no success for %s (%s)",
                    order_number, status,
                )
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Restaurant partner WhatsApp failed for %s (%s)",
                order_number, status,
            )
    else:
        current_app.logger.warning(
            "Restaurant partner WhatsApp sender is not configured. "
            "Pass send_whatsapp_order_update to register_restaurant_partner_api."
        )

    messages = {
        "Accepted": (
            "🍽️ Order Accepted!",
            f"Your order {order_number} has been accepted.",
        ),
        "Confirmed": (
            "✅ Order Confirmed!",
            f"Your RucHiGo order {order_number} is confirmed.",
        ),
        "Preparing": (
            "👨‍🍳 Order Being Prepared",
            f"Your order {order_number} is now being prepared.",
        ),
        "Ready": (
            "🥡 Order Ready!",
            f"Your order {order_number} is ready.",
        ),
        "Cancelled": (
            "❌ Order Cancelled",
            f"Your order {order_number} has been cancelled.",
        ),
        "Rejected": (
            "❌ Order Rejected",
            f"Your order {order_number} has been rejected by the restaurant.",
        ),
    }
    notification = messages.get(status)
    if not notification:
        return

    if callable(push_sender):
        try:
            title, body = notification
            result = push_sender(order=order, title=title, body=body)
            print(
                f"RESTAURANT PARTNER CUSTOMER PUSH: order={order_number} "
                f"status={status} result={result!r}",
                flush=True,
            )
            if not result:
                current_app.logger.warning(
                    "Restaurant partner customer push returned no success for %s (%s)",
                    order_number, status,
                )
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "Restaurant partner customer push failed for %s (%s)",
                order_number, status,
            )
    else:
        current_app.logger.warning(
            "Restaurant partner customer push sender is not configured. "
            "Pass send_order_push_to_customer to register_restaurant_partner_api."
        )
def _update_order_status(restaurant, order, new_status):

    from ai_ml.eta_timestamps import record_restaurant_milestone

    normalized = str(
        new_status or ""
    ).strip().lower().replace("_", " ")

    status_map = {
        "accept": "Accepted",
        "accepted": "Accepted",
        "confirm": "Confirmed",
        "confirmed": "Confirmed",
        "prepare": "Preparing",
        "preparing": "Preparing",
        "ready": "Ready",
        "reject": "Rejected",
        "rejected": "Rejected",
        "cancel": "Cancelled",
        "cancelled": "Cancelled",
    }

    canonical = status_map.get(normalized)

    if not canonical or canonical not in RESTAURANT_ALLOWED_STATUSES:
        return _json_error(
            "Invalid status. Allowed values: Accepted, Confirmed, Preparing, Ready, Rejected, Cancelled.",
            400,
        )

    old_status = str(order.status or "").strip()
    old_key = old_status.lower().replace("_", " ")

    # ========================================================
    # DELIVERY STATUS PROTECTION
    # ========================================================

    if old_key in {s.lower() for s in DELIVERY_ONLY_STATUSES}:
        return _json_error(
            "Delivery has started or finished. Restaurant cannot change this status.",
            409,
        )

    # ========================================================
    # FINAL STATUS PROTECTION
    # ========================================================

    if old_key in {
        "delivered",
        "cancelled",
        "canceled",
        "rejected",
        "declined",
        "completed"
    }:
        return _json_error(
            "This order is already closed.",
            409
        )

    # ========================================================
    # PAYMENT PROTECTION
    # ========================================================

    if old_key == "pending payment":
        return _json_error(
            "This order is waiting for payment. Do not accept it until payment is confirmed.",
            409,
        )

    # ========================================================
    # DUPLICATE STATUS PROTECTION
    # ========================================================

    if old_status.lower() == canonical.lower():
        return jsonify({
            "success": True,
            "message": "Order already has this status.",
            "order": _order_json(order),
        })

    # ========================================================
    # REJECTION / CANCELLATION PROTECTION
    # ========================================================

    if canonical in {"Rejected", "Cancelled"} and old_key in {
        "preparing",
        "ready",
        "assignment pending"
    }:
        return _json_error(
            "This order has progressed too far to reject/cancel from the restaurant app.",
            409,
        )

    # ========================================================
    # ORDER STATUS PROGRESSION
    # ========================================================

    progression = {
        "pending": 0,
        "placed": 0,
        "accepted": 1,
        "confirmed": 1,
        "preparing": 2,
        "ready": 3,
    }

    if canonical in {
        "Accepted",
        "Confirmed",
        "Preparing",
        "Ready"
    }:

        old_level = progression.get(old_key)
        new_level = progression[canonical.lower()]

        if old_level is not None and new_level < old_level:
            return _json_error(
                "Order status cannot move backwards.",
                409
            )

    # ========================================================
    # ML ETA - RECORD RESTAURANT TIMESTAMPS
    # ========================================================

    try:

        print(
            "\n========== RESTAURANT PARTNER ETA ==========",
            flush=True
        )

        print("Order:", order.order_id, flush=True)
        print("Restaurant:", restaurant.id, flush=True)
        print("Old status:", old_status, flush=True)
        print("New status:", canonical, flush=True)

        # IMPORTANT:
        # Record timestamps BEFORE changing the order status.

        record_restaurant_milestone(
            order,
            canonical
        )

        # ====================================================
        # UPDATE ORDER STATUS
        # ====================================================

        order.status = canonical

        # Save status and timestamps in the same transaction.

        db.session.commit()

    except Exception:

        db.session.rollback()

        current_app.logger.exception(
            "Failed to update restaurant order status"
        )

        return _json_error(
            "Could not update order status.",
            500
        )

    # ========================================================
    # ML ETA - COMMITTED TIMESTAMP DEBUG
    # ========================================================

    print(
        "Restaurant accepted:",
        order.restaurant_accepted_at,
        flush=True
    )

    print(
        "Preparation started:",
        order.preparation_started_at,
        flush=True
    )

    print(
        "Food ready:",
        order.food_ready_at,
        flush=True
    )

    print(
        "ETA STATUS SAVED SUCCESSFULLY",
        flush=True
    )

    print(
        "===========================================\n",
        flush=True
    )

    # ========================================================
    # CUSTOMER STATUS NOTIFICATIONS
    # ========================================================

    # Send the committed restaurant status,
    # not a later dispatch status.

    _emit_customer_status(order)

    _notify_customer_status(
        order,
        canonical
    )

    # ========================================================
    # AUTOMATIC DELIVERY DISPATCH
    # ========================================================

    dispatch_result = None

    if canonical == "Ready":

        dispatch_result = _dispatch_when_ready(order)

        # Preserve the live update for any
        # status changed by dispatch.

        if order.status != canonical:
            _emit_customer_status(order)

    # ========================================================
    # FINAL RESPONSE
    # ========================================================

    return jsonify({

        "success": True,

        "message": "Order status updated.",

        "order": _order_json(order),

        "dispatch_triggered": canonical == "Ready",

        "dispatch_result": (
            dispatch_result
            if isinstance(
                dispatch_result,
                (
                    str,
                    int,
                    float,
                    bool,
                    dict,
                    list,
                    type(None)
                )
            )
            else str(dispatch_result)
        ),

    })

@restaurant_partner_api.post("/orders/<int:order_id>/status")
@restaurant_partner_required
def restaurant_partner_update_order_status(order_id):
    restaurant = request.restaurant_partner_restaurant
    order = _get_owned_order(restaurant.id, order_id)
    if not order:
        return _json_error("Order not found.", 404)

    data = request.get_json(silent=True) or {}
    new_status = data.get("status")
    if not new_status:
        return _json_error("JSON field 'status' is required.", 400)

    return _update_order_status(restaurant, order, new_status)


@restaurant_partner_api.post("/orders/<int:order_id>/accept")
@restaurant_partner_required
def restaurant_partner_accept_order(order_id):
    restaurant = request.restaurant_partner_restaurant
    order = _get_owned_order(restaurant.id, order_id)
    if not order:
        return _json_error("Order not found.", 404)
    return _update_order_status(restaurant, order, "Accepted")


@restaurant_partner_api.post("/orders/<int:order_id>/reject")
@restaurant_partner_required
def restaurant_partner_reject_order(order_id):
    restaurant = request.restaurant_partner_restaurant
    order = _get_owned_order(restaurant.id, order_id)
    if not order:
        return _json_error("Order not found.", 404)

    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason") or "").strip()[:500]
    result = _update_order_status(restaurant, order, "Rejected")

    # Persist rejection reason only if the existing model supports it.
    # Avoid a second write when the status update itself failed.
    response, status_code = result if isinstance(result, tuple) else (result, 200)
    if status_code < 400 and reason and hasattr(order, "cancel_reason"):
        try:
            order.cancel_reason = reason
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Could not save rejection reason")
    return result


@restaurant_partner_api.get("/menu")
@restaurant_partner_required
def restaurant_partner_menu():
    restaurant = request.restaurant_partner_restaurant
    items = MenuItem.query.filter_by(
        restaurant_id=restaurant.id
    ).order_by(MenuItem.category.asc(), MenuItem.name.asc()).all()

    return jsonify({
        "success": True,
        "items": [{
            "id": item.id,
            "name": item.name or "",
            "description": getattr(item, "description", None) or "",
            "category": getattr(item, "category", None) or "",
            "price": _float(getattr(item, "price", 0)),
            "mrp": _float(getattr(item, "mrp", 0)),
            "unit": getattr(item, "unit", None) or "",
            "image_url": getattr(item, "image_url", None) or "",
            "item_type": getattr(item, "item_type", None) or "",
            "availability": getattr(item, "availability", None) or "yes",
            "is_special": bool(getattr(item, "is_special", False)),
        } for item in items if not (item.extra_data or {}).get("removed_from_sheet")],
    })


@restaurant_partner_api.patch("/menu/<int:item_id>/availability")
@restaurant_partner_required
def restaurant_partner_update_menu_availability(item_id):
    restaurant = request.restaurant_partner_restaurant
    item = MenuItem.query.filter_by(
        id=item_id,
        restaurant_id=restaurant.id,
    ).first()
    if not item or (item.extra_data or {}).get("removed_from_sheet"):
        return _json_error("Menu item not found or removed from the sheet.", 404)

    data = request.get_json(silent=True) or {}
    if "availability" not in data:
        return _json_error("JSON field 'availability' is required.", 400)

    raw = str(data.get("availability") or "").strip().lower()
    values = {
        "yes": "yes",
        "available": "yes",
        "true": "yes",
        "1": "yes",
        "no": "no",
        "unavailable": "no",
        "false": "no",
        "0": "no",
    }
    if raw not in values:
        return _json_error("Availability must be 'yes' or 'no'.", 400)

    item.availability = values[raw]
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to update menu availability")
        return _json_error("Could not update menu availability.", 500)

    return jsonify({
        "success": True,
        "message": "Menu availability updated.",
        "item": {
            "id": item.id,
            "name": item.name or "",
            "availability": item.availability,
        },
    })


# Restaurant partner self-service settings. These endpoints only ever access the
# restaurant attached to the authenticated bearer token; clients cannot submit a restaurant_id.
PARTNER_SETTING_FIELDS = {
    "card_image_url": str, "logo_url": str, "card_tags": str,
    "homepage_position": int, "is_featured": bool, "is_popular": bool,
    "is_sponsored": bool, "is_visible": bool,
    "visibility_start_at": str, "visibility_end_at": str,
    "opening_soon_minutes": int, "last_order_time": str,
    "temporarily_closed": bool, "temporary_closed_until": str,
    "estimated_preparation_minutes": int, "delivery_radius_km": float,
    "delivery_surge_charge": float, "minimum_order_amount": float,
    "delivery_time": str, "opening_time": str, "closing_time": str,
    "accept_orders_until": str,
    "max_active_orders": int, "busy_mode": bool,
    "busy_prep_extra_minutes": int, "auto_resume_at": str,
    "is_accepting_orders": bool,
    "break_enabled": bool,
    "break_start_time": str,
    "break_end_time": str,
}


def _parse_partner_setting(field, value):
    if field in {"is_featured", "is_popular", "is_sponsored", "is_visible",
                 "temporarily_closed", "busy_mode", "is_accepting_orders",
                 "break_enabled"}:
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in {"1", "true", "yes", "on"}
    if field in {"homepage_position", "opening_soon_minutes", "estimated_preparation_minutes",
                 "max_active_orders", "busy_prep_extra_minutes"}:
        if value in (None, "") and field == "max_active_orders":
            return None
        result = int(value)
        if field == "homepage_position" and result < 0: raise ValueError("Display order cannot be negative.")
        if field in {"opening_soon_minutes", "busy_prep_extra_minutes"} and result < 0: raise ValueError("Minutes cannot be negative.")
        if field == "estimated_preparation_minutes" and result < 1: raise ValueError("Preparation time must be at least 1 minute.")
        if field == "max_active_orders" and result < 1: raise ValueError("Order limit must be at least 1, or blank for unlimited.")
        return result
    if field in {"delivery_radius_km", "delivery_surge_charge", "minimum_order_amount"}:
        result = float(value or 0)
        if result < 0: raise ValueError(f"{field.replace('_', ' ').title()} cannot be negative.")
        return result
    if field in {"last_order_time", "opening_time", "closing_time", "accept_orders_until",
                 "break_start_time", "break_end_time"}:
        raw = str(value or "").strip()
        if not raw: return None
        # Support HTML/Flutter time inputs and SQLAlchemy Time fields.
        from datetime import time as dt_time
        try: return dt_time.fromisoformat(raw[:8])
        except ValueError: raise ValueError(f"Use HH:MM for {field.replace('_', ' ')}.")
    if field in {"temporary_closed_until", "auto_resume_at", "visibility_start_at", "visibility_end_at"}:
        raw = str(value or "").strip()
        if not raw: return None
        from datetime import datetime as dt
        try:
            parsed = dt.fromisoformat(raw.replace("T", " "))
            # App UI submits local IST time; existing project convention stores UTC-naive.
            from zoneinfo import ZoneInfo
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
            return parsed.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        except Exception: raise ValueError(f"Use YYYY-MM-DD HH:MM for {field.replace('_', ' ')}.")
    raw = str(value or "").strip()
    return raw or None


@restaurant_partner_api.get("/settings")
@restaurant_partner_required
def restaurant_partner_settings():
    restaurant = request.restaurant_partner_restaurant
    settings = {}
    for field in PARTNER_SETTING_FIELDS:
        value = getattr(restaurant, field, None)
        if field in {"last_order_time", "opening_time", "closing_time", "accept_orders_until",
                 "break_start_time", "break_end_time"}:
            value = value.strftime("%H:%M") if value else ""
        elif field in {"temporary_closed_until", "auto_resume_at", "visibility_start_at", "visibility_end_at"}:
            value = value.strftime("%Y-%m-%d %H:%M") if value else ""
        settings[field] = value
    offer = RestaurantOffer.query.filter_by(restaurant_id=restaurant.id).order_by(
        RestaurantOffer.id.desc()
    ).first()
    offer_data = None
    if offer:
        offer_data = {
            "id": offer.id,
            "title": getattr(offer, "title", "") or "",
            "description": getattr(offer, "description", "") or "",
            "offer_type": getattr(offer, "offer_type", "percent") or "percent",
            "offer_value": _float(getattr(offer, "offer_value", 0)),
            "min_order_amount": _float(getattr(offer, "min_order_amount", 0)),
            "start_date": getattr(offer, "start_date", None).strftime("%Y-%m-%d") if getattr(offer, "start_date", None) else "",
            "end_date": getattr(offer, "end_date", None).strftime("%Y-%m-%d") if getattr(offer, "end_date", None) else "",
            "is_active": bool(getattr(offer, "is_active", False)),
            "promotional_badge": getattr(offer, "promotional_badge", "") or "",
            "coupon_code": getattr(offer, "coupon_code", "") or "",
            "coupon_eligible": bool(getattr(offer, "coupon_eligible", True)),
        }
    items = MenuItem.query.filter_by(restaurant_id=restaurant.id).order_by(MenuItem.category.asc(), MenuItem.name.asc()).all()
    return jsonify({"success": True, "settings": settings, "offer": offer_data,
                    "menu_items": [{"id": item.id, "name": item.name or "",
                                    "category": getattr(item, "category", "") or "",
                                    "is_special": bool(getattr(item, "is_special", False))}
                                   for item in items if not (item.extra_data or {}).get("removed_from_sheet")]})


@restaurant_partner_api.patch("/settings")
@restaurant_partner_required
def restaurant_partner_update_settings():
    restaurant = request.restaurant_partner_restaurant
    data = request.get_json(silent=True) or {}
    try:
        for field, converter in PARTNER_SETTING_FIELDS.items():
            if field not in data or not hasattr(restaurant, field):
                continue
            setattr(restaurant, field, _parse_partner_setting(field, data[field]))
        special_ids = {int(x) for x in (data.get("special_menu_item_ids") or [])}
        for item in MenuItem.query.filter_by(restaurant_id=restaurant.id).all():
            if hasattr(item, "is_special"):
                item.is_special = (
                    not (item.extra_data or {}).get("removed_from_sheet")
                    and item.id in special_ids
                )
        offer_data = data.get("offer")
        if isinstance(offer_data, dict):
            title = str(offer_data.get("title") or "").strip()
            offer = RestaurantOffer.query.filter_by(restaurant_id=restaurant.id).order_by(
                RestaurantOffer.id.desc()
            ).first()
            offer_keys = ["title", "description", "offer_type", "offer_value", "min_order_amount",
                          "start_date", "end_date", "is_active", "promotional_badge", "coupon_code", "coupon_eligible"]
            has_offer = any(str(offer_data.get(k) or "").strip() for k in offer_keys if k not in {"is_active", "coupon_eligible"}) or offer_data.get("is_active")
            if has_offer:
                if offer is None:
                    offer = RestaurantOffer(restaurant_id=restaurant.id)
                    db.session.add(offer)
                offer.title = title or "Restaurant Offer"
                offer.description = str(offer_data.get("description") or "").strip() or None
                offer.offer_type = str(offer_data.get("offer_type") or "percent")
                if offer.offer_type not in {"percent", "flat", "free_delivery"}:
                    raise ValueError("Offer type must be percent, flat, or free_delivery.")
                offer.offer_value = float(offer_data.get("offer_value") or 0)
                offer.min_order_amount = float(offer_data.get("min_order_amount") or 0)
                from datetime import datetime as dt_datetime
                for key in ("start_date", "end_date"):
                    raw = str(offer_data.get(key) or "").strip()
                    setattr(offer, key, dt_datetime.fromisoformat(raw + "T00:00:00") if raw else None)
                offer.is_active = bool(offer_data.get("is_active", False))
                if hasattr(offer, "promotional_badge"): offer.promotional_badge = str(offer_data.get("promotional_badge") or "").strip() or None
                if hasattr(offer, "coupon_code"): offer.coupon_code = str(offer_data.get("coupon_code") or "").strip() or None
                if hasattr(offer, "coupon_eligible"): offer.coupon_eligible = bool(offer_data.get("coupon_eligible", True))
        db.session.commit()
    except (ValueError, TypeError) as exc:
        db.session.rollback()
        return _json_error(str(exc), 400)
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not save restaurant partner settings")
        return _json_error("Could not save settings. Confirm the database migration has been applied.", 500)
    return jsonify({"success": True, "message": "Restaurant settings saved."})



@restaurant_partner_api.get("/delivery-partners")
@restaurant_partner_required
def restaurant_partner_delivery_partners():
    """List delivery partners already linked to this restaurant."""
    from models import DeliveryPerson, RestaurantDelivery

    restaurant = request.restaurant_partner_restaurant
    assigned_ids = db.session.query(
        RestaurantDelivery.delivery_person_id
    ).filter(
        RestaurantDelivery.restaurant_id == restaurant.id
    ).subquery()

    riders = DeliveryPerson.query.filter(
        DeliveryPerson.id.in_(assigned_ids)
    ).order_by(DeliveryPerson.name.asc()).all()

    return jsonify({
        "success": True,
        "delivery_partners": [{
            "id": rider.id,
            "name": rider.name or "",
            "phone": rider.phone or "",
            "is_active": bool(getattr(rider, "is_active", True)),
            "is_online": bool(getattr(rider, "is_online", False)),
            "is_available": bool(getattr(rider, "is_available", False)),
            "last_seen": _iso(getattr(rider, "last_seen", None)),
        } for rider in riders],
    })



@restaurant_partner_api.post("/notifications/register")
@restaurant_partner_required
def restaurant_partner_register_notification_token():
    """Register/refresh the FCM token for the signed-in restaurant account."""
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    platform = str(data.get("platform") or "android").strip().lower()[:24]
    if not token or len(token) > 512:
        return _json_error("A valid notification token is required.", 400)

    user = request.restaurant_partner_user
    restaurant = request.restaurant_partner_restaurant
    record = RestaurantPartnerDeviceToken.query.filter_by(token=token).first()
    if record is None:
        record = RestaurantPartnerDeviceToken(
            user_id=user.id, restaurant_id=restaurant.id, token=token,
            platform=platform or "android", is_active=True,
        )
        db.session.add(record)
    else:
        record.user_id = user.id
        record.restaurant_id = restaurant.id
        record.platform = platform or "android"
        record.is_active = True
        record.updated_at = datetime.utcnow()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not save restaurant partner FCM token")
        return _json_error("Could not register notifications on this device.", 500)
    return jsonify({"success": True, "message": "Order notifications enabled."})


@restaurant_partner_api.post("/notifications/unregister")
@restaurant_partner_required
def restaurant_partner_unregister_notification_token():
    data = request.get_json(silent=True) or {}
    token = str(data.get("token") or "").strip()
    user = request.restaurant_partner_user
    if token:
        record = RestaurantPartnerDeviceToken.query.filter_by(token=token, user_id=user.id).first()
        if record:
            record.is_active = False
            record.updated_at = datetime.utcnow()
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                current_app.logger.exception("Could not deactivate restaurant partner FCM token")
                return _json_error("Could not unregister this device.", 500)
    return jsonify({"success": True, "message": "Device notifications unregistered."})


def _firebase_messaging():
    """Return Firebase Messaging, initializing the default app if necessary.

    Supported credentials:
    - FIREBASE_KEY environment variable containing service-account JSON text
    - FIREBASE_KEY containing a path to a service-account JSON file
    - firebase_key.json beside the Flask app or in the current working directory

    If the main application already initialized Firebase Admin, its default app
    is reused.
    """
    import firebase_admin
    from firebase_admin import credentials, messaging

    try:
        firebase_admin.get_app()
    except ValueError:
        raw_key = (os.environ.get("FIREBASE_KEY") or "").strip()
        credential = None

        if raw_key:
            if raw_key.startswith("{"):
                credential = credentials.Certificate(json.loads(raw_key))
            else:
                key_path = Path(raw_key).expanduser()
                if not key_path.is_file():
                    raise RuntimeError(
                        "FIREBASE_KEY must contain service-account JSON or a valid file path."
                    )
                credential = credentials.Certificate(str(key_path))
        else:
            candidates = [
                Path(current_app.root_path) / "firebase_key.json",
                Path.cwd() / "firebase_key.json",
            ]
            key_path = next((candidate for candidate in candidates if candidate.is_file()), None)
            if key_path is None:
                raise RuntimeError(
                    "Firebase Admin is not initialized and no FIREBASE_KEY or firebase_key.json was found."
                )
            credential = credentials.Certificate(str(key_path))

        firebase_admin.initialize_app(credential)

    return messaging


def send_restaurant_partner_new_order_notification(restaurant_id, order, *, reminder=False, reminder_seconds=None, reminder_minutes=None):
    """Send high-priority FCM after a customer order has committed.

    Call only after the order's db.session.commit() succeeds. Push failure must
    never fail or roll back the customer's order.
    """
    if reminder_seconds is None:
        if reminder_minutes is not None:
            reminder_seconds = int(float(reminder_minutes) * 60)
        else:
            try:
                reminder_seconds, _ = _reminder_config()
            except (ValueError, TypeError):
                reminder_seconds = 30
    records = RestaurantPartnerDeviceToken.query.filter_by(
        restaurant_id=restaurant_id, is_active=True
    ).all()
    tokens = [record.token for record in records]
    if not tokens:
        return 0

    order_id = str(getattr(order, "order_id", None) or getattr(order, "id", ""))
    customer_name = str(getattr(order, "customer_name", None) or "Customer").strip()
    try:
        item_count = len(getattr(order, "items", None) or [])
    except Exception:
        item_count = 0
    total_value = getattr(order, "final_total", None)
    if total_value is None and callable(getattr(order, "get_final_total", None)):
        try:
            total_value = order.get_final_total()
        except Exception:
            total_value = 0
    try:
        total_text = f"₹{float(total_value or 0):.0f}"
    except (TypeError, ValueError):
        total_text = ""
    body_parts = [f"Customer: {customer_name}"]
    if item_count:
        body_parts.append(f"{item_count} item(s)")
    if total_text:
        body_parts.append(total_text)
    body = " • ".join(body_parts) + ". Tap to accept."
    title = f"ORDER REMINDER #{order_id}" if reminder else f"NEW ORDER #{order_id}"
    if reminder:
        body = "Order still awaiting acceptance. " + body

    try:
        messaging = _firebase_messaging()
        message = messaging.MulticastMessage(
            tokens=tokens,
            notification=messaging.Notification(title=title, body=body),
            data={
                "type": "new_order",
                "order_id": order_id,
                "database_order_id": str(order.id),
                "restaurant_id": str(restaurant_id),
                "customer_name": customer_name,
                "is_reminder": "1" if reminder else "0",
                "reminder_seconds": str(reminder_seconds),
                "reminder_minutes": str(reminder_seconds / 60),
            },
            android=messaging.AndroidConfig(
                priority="high",
                ttl=timedelta(seconds=min(60, reminder_seconds)) if reminder else timedelta(minutes=3),
                notification=messaging.AndroidNotification(
                    channel_id="ruchigo_partner_order_alerts_v3",
                    sound="partner_order_alert",
                    tag=f"partner-order-{order.id}",
                    priority="max",
                    default_vibrate_timings=False,
                    vibrate_timings_millis=[0, 700, 250, 700, 250, 1000],
                ),
            ),
        )
        sender = getattr(messaging, "send_each_for_multicast", None)
        response = sender(message) if sender else messaging.send_multicast(message)
        for record, result in zip(records, response.responses):
            if not result.success and type(result.exception).__name__ in {"UnregisteredError", "InvalidArgumentError"}:
                record.is_active = False
        if any(not result.success for result in response.responses):
            db.session.commit()
        return response.success_count
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to send restaurant partner new-order push")
        return 0


# Append this block at module level in restaurant_partner_api.py.
# Keep the existing blueprint, authentication and registration unchanged.
from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta, datetime, timezone
from flask import request, jsonify
from models import (Order, OrderItem, SettlementLine, RestaurantSettlement,
                    SettlementPayout, RuchigoCouponRedemption)


def _partner_settlement_money(value):
    return Decimal(str(value or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _partner_settlement_response(data):
    response = jsonify(data)
    response.headers['Cache-Control'] = 'private, no-store'
    return response


@restaurant_partner_api.route('/settlements', methods=['GET'])
@restaurant_partner_required
def partner_settlement_overview():
    rid = request.restaurant_partner_restaurant.id
    page = request.args.get("page", 1, type=int)
    history_page = request.args.get("history_page", 1, type=int)
    if not (1 <= page <= 10000 and 1 <= history_page <= 10000):
        return _json_error("Invalid page.", 400)
    try:
        start, end = _finance_date_range(request.args, default_days=30)
    except (TypeError, ValueError, OverflowError) as exc:
        return _json_error(str(exc), 400)

    summary, rows = delivered_report(rid, start, end)
    page_size = 30
    order_rows = rows[(page - 1) * page_size: page * page_size]

    # Recorded settlement periods overlap the selected date range. Their stored
    # totals are immutable and may cover days outside the selected range.
    history_query = RestaurantSettlement.query.filter(
        RestaurantSettlement.restaurant_id == rid,
        RestaurantSettlement.period_start <= end,
        RestaurantSettlement.period_end >= start,
    )
    hp = history_query.order_by(
        RestaurantSettlement.period_end.desc(), RestaurantSettlement.id.desc()
    ).paginate(page=history_page, per_page=20, error_out=False)
    payout_by = {}
    if hp.items:
        for payout in SettlementPayout.query.filter(
                SettlementPayout.settlement_id.in_([r.id for r in hp.items])
        ).order_by(SettlementPayout.id.asc()).all():
            payout_by.setdefault(payout.settlement_id, []).append(payout)
    m = _partner_settlement_money
    history = []
    for s in hp.items:
        payouts = payout_by.get(s.id, [])
        p = payouts[-1] if payouts else None
        paid = s.status == "paid" and bool(payouts)
        history.append({
            "id": s.id, "period_start": s.period_start.isoformat(),
            "period_end": s.period_end.isoformat(), "status": s.status,
            "order_count": s.order_count, "food_gross": str(m(s.food_gross)),
            "commission": str(m(s.commission_total)),
            "adjustment": str(m(s.adjustment_total)), "payout": str(m(s.payout_total)),
            "missing_count": s.missing_snapshot_count,
            "paid_amount": str(sum((m(x.amount) for x in payouts), Decimal("0.00"))) if paid else None,
            "paid_on": p.paid_on.isoformat() if paid and p.paid_on else None,
            "payment_reference": p.payment_reference if paid else None,
            "payment_method": p.payment_method if paid else None,
        })
    return _partner_settlement_response({
        "success": True, "days": (end - start).days + 1,
        "summary": summary, "from_date": start.isoformat(), "to_date": end.isoformat(),
        "orders": order_rows, "page": page, "has_next": page * page_size < len(rows),
        "total_orders": len(rows), "history": history, "history_page": history_page,
        "history_has_next": hp.has_next,
    })


def register_restaurant_partner_api(
    app, socketio, csrf=None, *,
    whatsapp_sender=None, customer_push_sender=None,
):
    """
    Register the bearer-token blueprint and existing notification callbacks.
    Inject callbacks from app.py to avoid circular imports or duplicate apps.
    The original three-argument call remains compatible, but customer
    notifications require the corresponding callback to be configured.
    """
    if whatsapp_sender is not None:
        if not callable(whatsapp_sender):
            raise TypeError("whatsapp_sender must be callable")
        app.extensions["ruchigo_partner_whatsapp_sender"] = whatsapp_sender

    if customer_push_sender is not None:
        if not callable(customer_push_sender):
            raise TypeError("customer_push_sender must be callable")
        app.extensions["ruchigo_partner_customer_push_sender"] = customer_push_sender

    register_partner_reminder_cli(app)

    if "restaurant_partner_api" not in app.blueprints:
        app.extensions["ruchigo_restaurant_socketio"] = socketio
        app.register_blueprint(restaurant_partner_api)
        if csrf is not None:
            csrf.exempt(restaurant_partner_api)

    if not app.extensions.get("ruchigo_partner_whatsapp_sender"):
        app.logger.warning("Restaurant partner WhatsApp callback is not registered")
    if not app.extensions.get("ruchigo_partner_customer_push_sender"):
        app.logger.warning("Restaurant partner customer push callback is not registered")
