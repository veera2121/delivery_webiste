
import os
import re
import requests

from datetime import datetime
from flask import current_app
from sqlalchemy import or_

from extensions import db
from models import Order


# ============================================================
# NORMALIZE WHATSAPP PHONE
# ============================================================

def normalize_whatsapp_phone(phone):

    phone = re.sub(
        r"[^0-9]",
        "",
        str(phone or "")
    )

    if len(phone) == 10:
        phone = "91" + phone

    elif len(phone) == 11 and phone.startswith("0"):
        phone = "91" + phone[1:]

    if len(phone) != 12 or not phone.startswith("91"):
        return None

    return phone


# ============================================================
# SAVE NOTIFICATION RESULT
# ============================================================

def _save_notification_result(
    order_id,
    state,
    message_id=None
):

    values = {
        Order.whatsapp_order_placed_state: state
    }

    if state == "sent":

        values.update({
            Order.whatsapp_order_placed_sent_at:
                datetime.utcnow(),

            Order.whatsapp_order_placed_message_id:
                message_id
        })

    Order.query.filter(
        Order.id == order_id,
        Order.whatsapp_order_placed_state == "sending"
    ).update(
        values,
        synchronize_session=False
    )

    db.session.commit()


# ============================================================
# SEND WHATSAPP ORDER PLACED NOTIFICATION
# ============================================================

def send_whatsapp_order_placed(order):

    order_db_id = None
    claimed = False

    try:

        # ====================================================
        # ENABLE / DISABLE
        # ====================================================

        enabled = os.getenv(
            "WHATSAPP_ORDER_PLACED_ENABLED",
            "false"
        ).strip().lower() == "true"

        if not enabled:
            return False

        if not order or not order.id:
            return False

        order_db_id = order.id

        public_order_id = str(
            order.order_id or ""
        ).strip()

        if not public_order_id:
            return False

        # ====================================================
        # PAYMENT VALIDATION
        # ====================================================

        payment_type = str(
            order.payment_type or ""
        ).strip().lower()

        payment_status = str(
            order.payment_status or ""
        ).strip().lower()

        order_status = str(
            order.status or ""
        ).strip().lower()

        if order_status not in {
            "pending",
            "placed"
        }:
            return False

        if payment_type == "online":

            if (
                payment_status != "paid"
                or not order.payment_verified
            ):

                print(
                    "WHATSAPP ORDER PLACED SKIPPED: "
                    "Payment not verified",
                    public_order_id
                )

                return False

        elif payment_type not in {
            "cod",
            "cash",
            "cash on delivery"
        }:

            return False

        # ====================================================
        # WHATSAPP CONFIGURATION
        # ====================================================

        access_token = os.getenv(
            "WHATSAPP_ACCESS_TOKEN"
        )

        phone_number_id = os.getenv(
            "WHATSAPP_PHONE_NUMBER_ID"
        )

        api_version = os.getenv(
            "WHATSAPP_API_VERSION",
            "v25.0"
        )

        template_name = os.getenv(
            "WHATSAPP_ORDER_PLACED_TEMPLATE_NAME",
            "ruchigo_order_placed"
        )

        template_language = os.getenv(
            "WHATSAPP_ORDER_PLACED_TEMPLATE_LANGUAGE",
            "en_US"
        )

        if not access_token or not phone_number_id:

            current_app.logger.error(
                "WhatsApp credentials missing"
            )

            return False

        # ====================================================
        # CUSTOMER DETAILS
        # ====================================================

        customer_phone = normalize_whatsapp_phone(
            getattr(order, "phone", None)
            or getattr(order, "customer_phone", None)
        )

        if not customer_phone:

            current_app.logger.warning(
                "Invalid customer phone for order %s",
                public_order_id
            )

            return False

        customer_name = (
            getattr(order, "customer_name", None)
            or "Customer"
        )

        # ====================================================
        # RESTAURANT NAME
        # ====================================================

        restaurant_name = (
            getattr(order.restaurant, "name", None)
            or "RucHiGo"
        )

        # ====================================================
        # FINAL AMOUNT
        # ====================================================

        if callable(
            getattr(order, "get_final_total", None)
        ):

            total_amount = order.get_final_total()

        else:

            total_amount = order.final_total

        if total_amount is None:
            return False

        total_amount = f"{float(total_amount):.2f}"

        # ====================================================
        # ATOMIC DUPLICATE NOTIFICATION PREVENTION
        # ====================================================

        updated = Order.query.filter(

            Order.id == order_db_id,

            Order.status == order.status,

            or_(
                Order.whatsapp_order_placed_state.is_(None),

                Order.whatsapp_order_placed_state
                == "failed"
            )

        ).update(
            {
                Order.whatsapp_order_placed_state:
                    "sending"
            },
            synchronize_session=False
        )

        if updated != 1:

            db.session.rollback()

            print(
                "WHATSAPP ORDER PLACED SKIPPED: "
                "Already claimed or sent",
                public_order_id
            )

            return False

        db.session.commit()

        claimed = True

        # ====================================================
        # WHATSAPP TEMPLATE PAYLOAD
        # ====================================================

        def clean_text(value):

            return " ".join(
                str(value).split()
            )

        payload = {

            "messaging_product": "whatsapp",

            "recipient_type": "individual",

            "to": customer_phone,

            "type": "template",

            "template": {

                "name": template_name,

                "language": {
                    "code": template_language
                },

                "components": [

                    {
                        "type": "body",

                        "parameters": [

                            {
                                "type": "text",
                                "text": clean_text(
                                    customer_name
                                )
                            },

                            {
                                "type": "text",
                                "text": public_order_id
                            },

                            {
                                "type": "text",
                                "text": clean_text(
                                    restaurant_name
                                )
                            },

                            {
                                "type": "text",
                                "text": total_amount
                            }

                        ]
                    }

                ]
            }
        }

        # ====================================================
        # SEND TO META
        # ====================================================

        url = (
            f"https://graph.facebook.com/"
            f"{api_version}/"
            f"{phone_number_id}/messages"
        )

        response = requests.post(

            url,

            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json"
            },

            json=payload,

            timeout=(5, 10)
        )

        try:

            result = response.json()

        except ValueError:

            result = {}

        # ====================================================
        # META RESPONSE
        # ====================================================

        if not response.ok:

            error = result.get("error") or {}

            # Retryable on a later explicit call only
            # when Meta clearly rejected the request.

            state = (
                "failed"
                if 400 <= response.status_code < 500
                and error
                else "unknown"
            )

            _save_notification_result(
                order_db_id,
                state
            )

            current_app.logger.error(
                "WhatsApp order placed failed: "
                "order=%s http=%s code=%s",
                public_order_id,
                response.status_code,
                error.get("code")
            )

            return False

        messages = result.get("messages") or []

        message_id = (
            messages[0].get("id")
            if messages
            else None
        )

        if not message_id:

            _save_notification_result(
                order_db_id,
                "unknown"
            )

            return False

        # ====================================================
        # SAVE ACCEPTED MESSAGE
        # ====================================================

        _save_notification_result(
            order_db_id,
            "sent",
            message_id
        )

        print(
            "========================================"
        )

        print(
            "📱 ORDER PLACED WHATSAPP ACCEPTED BY META"
        )

        print("Order:", public_order_id)

        print("Template:", template_name)

        print("Message ID:", message_id)

        print(
            "========================================"
        )

        return True

    except Exception:

        db.session.rollback()

        current_app.logger.exception(
            "Order placed WhatsApp notification error: %s",
            order_db_id
        )

        # If the request outcome is uncertain, avoid
        # automatically sending a potentially duplicate message.

        if claimed:

            try:

                _save_notification_result(
                    order_db_id,
                    "unknown"
                )

            except Exception:

                db.session.rollback()

                current_app.logger.exception(
                    "Could not save WhatsApp result"
                )

        return False
