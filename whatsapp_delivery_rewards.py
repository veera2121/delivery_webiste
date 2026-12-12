
"""Delivered notification transport. PostgreSQL; independent transactions."""

import os
import logging
import re
import secrets
import copy

from decimal import Decimal
from urllib.parse import quote

import requests

from sqlalchemy import text, select
from sqlalchemy.orm import Session

from extensions import db
from models import Customer, Order
from rewards_models import ReferralCampaign, CustomerReferralCode
from rewards_activation import active


log = logging.getLogger(__name__)


# ============================================================
# FEATURE FLAGS
# ============================================================

def review_enabled():
    return (
        os.getenv(
            "RUCHIGO_WHATSAPP_DELIVERY_REVIEW_ENABLED",
            "0"
        ).strip() == "1"
    )


def rewards_enabled():
    return (
        os.getenv(
            "RUCHIGO_WHATSAPP_DELIVERY_REWARDS_ENABLED",
            "0"
        ).strip() == "1"
    )


def enabled():
    return rewards_enabled() or review_enabled()


# ============================================================
# PHONE NORMALIZATION
# ============================================================

def phone(value):

    digits = re.sub(
        r"\D",
        "",
        str(value or "")
    )

    return "91" + digits if len(digits) == 10 else digits


# ============================================================
# REVIEW ONLY TEMPLATE
# ============================================================

def review_payload(order, utility):

    if not review_enabled():

        print(
            "[WHATSAPP] Review template disabled.",
            flush=True
        )

        return utility

    payload = copy.deepcopy(utility)

    template = payload["template"]

    template["name"] = os.getenv(
        "WHATSAPP_DELIVERED_REVIEW_TEMPLATE_NAME",
        "ruchigo_delivered_review"
    ).strip()

    template["language"] = {
        "code": os.getenv(
            "WHATSAPP_DELIVERED_REVIEW_TEMPLATE_LANGUAGE",
            "en_US"
        ).strip()
    }

    # Remove any existing button components.
    # Preserve original body parameters.

    template["components"] = [
        component
        for component in template["components"]
        if component.get("type") != "button"
    ]

    # Dynamic Rate Your Order button.

    template["components"].append({
        "type": "button",
        "sub_type": "url",
        "index": "0",
        "parameters": [
            {
                "type": "text",
                "text": str(order.id)
            }
        ]
    })

    print(
        "[WHATSAPP] Review payload prepared:",
        template["name"],
        "| Order:", order.id,
        flush=True
    )

    return payload


# ============================================================
# MARKETING TEMPLATE
# ============================================================

def marketing_payload(session, order, utility):

    if not rewards_enabled():
        return None

    if not order.customer_id:

        print(
            "[WHATSAPP] No customer account. Using utility.",
            flush=True
        )

        return None

    customer = session.get(
        Customer,
        order.customer_id
    )

    recipient = phone(utility["to"])

    if (
        not customer
        or phone(customer.mobile) != recipient
        or phone(order.phone) != recipient
    ):

        print(
            "[WHATSAPP] Customer phone mismatch. Using utility.",
            flush=True
        )

        return None

    # ========================================================
    # CHECK MARKETING CONSENT
    # ========================================================

    consent = session.execute(
        text("""
            SELECT opted_in
            FROM ruchigo_wa_marketing_consent
            WHERE customer_id = :cid
            AND phone = :phone
        """),
        {
            "cid": customer.id,
            "phone": recipient
        }
    ).scalar()

    print(
        "[WHATSAPP] Customer:", customer.id,
        "| Marketing consent:", consent is True,
        flush=True
    )

    if consent is not True:

        print(
            "[WHATSAPP] No marketing consent. Using review only.",
            flush=True
        )

        return None

    # ========================================================
    # CHECK REFERRAL CAMPAIGN
    # ========================================================

    campaign = session.get(
        ReferralCampaign,
        1
    )

    if (
        not campaign
        or not active(campaign, "referral")
        or campaign.referrer_paise <= 0
    ):

        print(
            "[WHATSAPP] Referral campaign inactive.",
            flush=True
        )

        return None

    template_name = os.getenv(
        "WHATSAPP_DELIVERED_REWARDS_TEMPLATE_NAME",
        "ruchigo_order_delivered_rewards"
    ).strip()

    template_language = os.getenv(
        "WHATSAPP_DELIVERED_REWARDS_TEMPLATE_LANGUAGE",
        "en_US"
    ).strip()

    amount = format(
        Decimal(campaign.referrer_paise) / 100,
        ".2f"
    ).rstrip("0").rstrip(".")

    payload = copy.deepcopy(utility)

    template = payload["template"]

    template["name"] = template_name

    template["language"] = {
        "code": template_language
    }

    # ========================================================
    # MARKETING V2
    # ========================================================

    if template_name == "ruchigo_delivered_v2":

        template["components"] = [
            component
            for component in template["components"]
            if component.get("type") != "button"
        ]

        template["components"][0]["parameters"].append({
            "type": "text",
            "text": amount
        })

        # Button 0: Rate Your Order (dynamic)

        template["components"].append({
            "type": "button",
            "sub_type": "url",
            "index": "0",
            "parameters": [
                {
                    "type": "text",
                    "text": str(order.id)
                }
            ]
        })

        # Button 1: Refer & Earn (static)
        # No API parameter required.

        print(
            "[WHATSAPP] Marketing V2 payload prepared.",
            flush=True
        )

        return payload

    # ========================================================
    # LEGACY REFERRAL TEMPLATE SUPPORT
    # ========================================================

    session.execute(
        select(Customer.id)
        .where(Customer.id == customer.id)
        .with_for_update()
    ).scalar_one()

    row = session.get(
        CustomerReferralCode,
        customer.id
    )

    if row is None:

        row = CustomerReferralCode(
            customer_id=customer.id,
            code="RG" + secrets.token_hex(12).upper()
        )

        session.add(row)
        session.flush()

    referral_link = (
        "https://www.ruchigo.in/refer/"
        + quote(row.code, safe="")
    )

    template["components"][0]["parameters"].extend([
        {
            "type": "text",
            "text": amount
        },
        {
            "type": "text",
            "text": referral_link
        }
    ])

    return payload


# ============================================================
# TEMPLATE DEBUG INFORMATION
# ============================================================

def log_template_attempt(order_id, candidate):

    template = candidate["template"]

    print("========================================", flush=True)
    print("WHATSAPP TEMPLATE ATTEMPT", flush=True)
    print("Order ID:", order_id, flush=True)
    print("Template:", template["name"], flush=True)
    print("Language:", template["language"]["code"], flush=True)

    for component in template["components"]:

        print(
            "Component:", component.get("type"),
            "| Parameters:",
            len(component.get("parameters", [])),
            flush=True
        )

        if component.get("type") == "button":

            print(
                "Button index:", component.get("index"),
                "| Button type:", component.get("sub_type"),
                flush=True
            )

    print("========================================", flush=True)


# ============================================================
# FALLBACK PROTECTION
# ============================================================

def can_fallback(response, result):

    if not isinstance(result, dict):
        return False

    error = result.get("error") or {}

    code = str(error.get("code", ""))

    # Only explicit supported Meta rejection errors.
    # Never retry timeouts, rate limits or server errors.

    return (
        400 <= response.status_code < 500
        and response.status_code != 429
        and code in {
            "132001",
            "132000",
            "132012",
            "131049"
        }
    )


# ============================================================
# MAIN DELIVERED NOTIFICATION
# ============================================================

def send_delivered(order_id, utility, url, headers):

    """
    One durable claim per order.

    Selection:
        Marketing V2
        Review only
        Original utility fallback

    No automatic retry of uncertain sends.
    """

    print("========================================", flush=True)
    print("WHATSAPP DELIVERED ROUTING", flush=True)
    print("Order ID:", order_id, flush=True)
    print("Review enabled:", review_enabled(), flush=True)
    print("Rewards enabled:", rewards_enabled(), flush=True)
    print("========================================", flush=True)

    # ========================================================
    # STEP 1 — CLAIM ORDER AND PREPARE PAYLOAD
    # ========================================================

    try:

        with Session(db.engine) as s, s.begin():

            order = s.get(Order, order_id)

            if not order or order.status != "Delivered":

                print(
                    "[WHATSAPP] Order missing or not delivered.",
                    flush=True
                )

                return False

            claimed = s.execute(
                text("""
                    INSERT INTO ruchigo_wa_delivery_log (
                        order_id,
                        state,
                        template_name
                    )
                    VALUES (
                        :id,
                        'sending',
                        :name
                    )
                    ON CONFLICT(order_id)
                    DO NOTHING
                    RETURNING order_id
                """),
                {
                    "id": order_id,
                    "name": utility["template"]["name"]
                }
            ).scalar()

            if claimed is None:

                existing_state = s.execute(
                    text("""
                        SELECT state
                        FROM ruchigo_wa_delivery_log
                        WHERE order_id = :id
                    """),
                    {"id": order_id}
                ).scalar()

                print(
                    "[WHATSAPP] Duplicate notification prevented.",
                    "| Order:", order_id,
                    "| Existing state:", existing_state,
                    flush=True
                )

                return existing_state == "accepted"

            # Prepare review-only template first.

            review = review_payload(order, utility)

            payload = review

            # Marketing template requires explicit consent.

            try:

                with s.begin_nested():

                    if rewards_enabled():

                        marketing = marketing_payload(
                            s,
                            order,
                            utility
                        )

                        if marketing is not None:
                            payload = marketing

            except Exception:

                log.exception(
                    "Referral preparation failed for order %s. "
                    "Using utility template.",
                    order_id
                )

                payload = review

            print(
                "[WHATSAPP] Selected template:",
                payload["template"]["name"],
                flush=True
            )

            s.execute(
                text("""
                    UPDATE ruchigo_wa_delivery_log
                    SET template_name = :name
                    WHERE order_id = :id
                """),
                {
                    "name": payload["template"]["name"],
                    "id": order_id
                }
            )

    except Exception:

        log.exception(
            "Cannot claim delivered notification for %s; no send",
            order_id
        )

        return False

    # ========================================================
    # STEP 2 — BUILD FALLBACK CHAIN
    # ========================================================

    candidates = [payload]

    if review is not payload and review is not utility:
        candidates.append(review)

    if utility is not payload:
        candidates.append(utility)

    print(
        "[WHATSAPP] Template chain:",
        " -> ".join(
            candidate["template"]["name"]
            for candidate in candidates
        ),
        flush=True
    )

    state = "unknown"
    wamid = None
    error = None

    # ========================================================
    # STEP 3 — SEND TO META
    # ========================================================

    try:

        for index, candidate in enumerate(candidates):

            template_name = candidate["template"]["name"]

            with db.engine.begin() as conn:

                conn.execute(
                    text("""
                        UPDATE ruchigo_wa_delivery_log
                        SET template_name = :name
                        WHERE order_id = :id
                    """),
                    {
                        "name": template_name,
                        "id": order_id
                    }
                )

            log_template_attempt(
                order_id,
                candidate
            )

            response = requests.post(
                url,
                headers=headers,
                json=candidate,
                timeout=(5, 15)
            )

            print(
                "HTTP Status:",
                response.status_code,
                flush=True
            )

            result = response.json()

            if not isinstance(result, dict):
                raise ValueError("Unexpected Meta response")

            meta_error = result.get("error") or {}

            code = meta_error.get("code")

            print(
                "Meta Error Code:",
                code,
                flush=True
            )

            if meta_error:

                print(
                    "Meta Error Message:",
                    meta_error.get("message"),
                    flush=True
                )

                print(
                    "Meta Error Details:",
                    (meta_error.get("error_data") or {}).get(
                        "details"
                    ),
                    flush=True
                )

                print(
                    "Meta Error Subcode:",
                    meta_error.get("error_subcode"),
                    flush=True
                )

            # =================================================
            # SUCCESS
            # =================================================

            if response.ok:

                wamid = (
                    result.get("messages") or [{}]
                )[0].get("id")

                state = "accepted" if wamid else "unknown"

                error = str(response.status_code)

                print(
                    "[WHATSAPP] Final template:",
                    template_name,
                    flush=True
                )

                print(
                    "[WHATSAPP] Final state:",
                    state,
                    flush=True
                )

                break

            # =================================================
            # EXPLICIT REJECTION
            # =================================================

            error = str(
                code or response.status_code
            )

            if (
                400 <= response.status_code < 500
                and response.status_code != 429
                and meta_error
            ):

                state = "rejected"

            else:

                state = "unknown"

            # =================================================
            # SAFE FALLBACK
            # =================================================

            if (
                can_fallback(response, result)
                and index + 1 < len(candidates)
            ):

                next_template = candidates[
                    index + 1
                ]["template"]["name"]

                print("========================================", flush=True)
                print("WHATSAPP TEMPLATE FALLBACK", flush=True)
                print("Rejected template:", template_name, flush=True)
                print("Reason code:", error, flush=True)
                print("Next template:", next_template, flush=True)
                print("========================================", flush=True)

                log.warning(
                    "WhatsApp fallback order=%s template=%s "
                    "code=%s next=%s",
                    order_id,
                    template_name,
                    error,
                    next_template
                )

                # A subsequent attempt may have an uncertain outcome.

                state = "unknown"
                wamid = None

                continue

            # Unsupported error: stop safely.

            break

    except Exception as exc:

        state = "unknown"

        wamid = None

        error = type(exc).__name__

        log.warning(
            "Uncertain WhatsApp delivery send for order %s: %s",
            order_id,
            error
        )

        print(
            "[WHATSAPP] Uncertain send. No automatic retry.",
            "| Error:", error,
            flush=True
        )

    # ========================================================
    # STEP 4 — SAVE FINAL RESULT
    # ========================================================

    try:

        with db.engine.begin() as conn:

            conn.execute(
                text("""
                    UPDATE ruchigo_wa_delivery_log
                    SET
                        state = :state,
                        message_id = :mid,
                        error_code = :error,
                        updated_at = now()
                    WHERE order_id = :id
                """),
                {
                    "state": state,
                    "mid": wamid,
                    "error": error,
                    "id": order_id
                }
            )

    except Exception:

        log.exception(
            "Could not persist WhatsApp result for %s; "
            "claim retained",
            order_id
        )

    print("========================================", flush=True)
    print("WHATSAPP DELIVERED FINAL RESULT", flush=True)
    print("Order ID:", order_id, flush=True)
    print("State:", state, flush=True)
    print("Result code:", error, flush=True)
    print("========================================", flush=True)

    return state == "accepted"
