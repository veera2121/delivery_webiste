
"""RucHiGo Multi-App Update Manager."""

import re
import secrets

from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy.exc import SQLAlchemyError
from models import db, AndroidAppUpdate


app_updates_bp = Blueprint("app_updates", __name__)

VERSION = re.compile(r"^\d+\.\d+\.\d+$")


APP_CONFIG = {
    "customer": {
        "id": 1,
        "name": "Customer App",
        "icon": "🛍️",
        "color": "#087F5B",
    },
    "delivery": {
        "id": 2,
        "name": "Delivery Partner App",
        "icon": "🛵",
        "color": "#B45309",
    },
    "restaurant": {
        "id": 3,
        "name": "Restaurant Partner App",
        "icon": "🏪",
        "color": "#1D4ED8",
    },
}


def version_tuple(value):
    return tuple(int(x) for x in value.split("."))


def get_settings(app_type="customer"):
    config = APP_CONFIG[app_type]

    return db.session.get(
        AndroidAppUpdate,
        config["id"],
    )


def admin_required():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))

    return None


# ============================================================
# ADMIN MULTI-APP UPDATE MANAGER
# ============================================================

@app_updates_bp.route(
    "/admin/app-updates",
    methods=["GET", "POST"],
)
def manage_app_updates():

    denied = admin_required()

    if denied is not None:
        return denied

    if request.method == "POST":

        token = session.get("app_updates_csrf")

        submitted_token = request.form.get(
            "app_updates_token", ""
        )

        if (
            not token
            or not secrets.compare_digest(
                submitted_token,
                token,
            )
        ):
            abort(400, description="Invalid security token")

        app_type = request.form.get("app_type", "")

        if app_type not in APP_CONFIG:
            abort(400, description="Invalid application")

        config = APP_CONFIG[app_type]

        latest = request.form.get(
            "latest_version", ""
        ).strip()

        minimum = request.form.get(
            "minimum_version", ""
        ).strip()

        message = request.form.get(
            "update_message", ""
        ).strip()

        enabled = request.form.get("enabled") == "on"

        if (
            len(latest) > 30
            or len(minimum) > 30
            or not VERSION.fullmatch(latest)
            or not VERSION.fullmatch(minimum)
        ):
            flash(
                "Versions must use the format 1.2.3.",
                "error",
            )

        elif version_tuple(minimum) > version_tuple(latest):
            flash(
                "Minimum version cannot exceed latest version.",
                "error",
            )

        elif not message or len(message) > 1000:
            flash(
                "Enter release notes (1-1000 characters).",
                "error",
            )

        else:
            try:
                settings = get_settings(app_type)

                if settings is None:
                    settings = AndroidAppUpdate(
                        id=config["id"]
                    )

                    db.session.add(settings)

                settings.enabled = enabled
                settings.latest_version = latest
                settings.minimum_version = minimum
                settings.update_message = message

                db.session.commit()

                flash(
                    f'{config["name"]} settings saved successfully.',
                    "success",
                )

            except SQLAlchemyError:
                db.session.rollback()

                flash(
                    "Unable to save update settings.",
                    "error",
                )

        return redirect(
            url_for("app_updates.manage_app_updates")
        )

    if "app_updates_csrf" not in session:
        session["app_updates_csrf"] = (
            secrets.token_urlsafe(32)
        )

    applications = []

    for app_type, config in APP_CONFIG.items():

        applications.append({
            "type": app_type,
            **config,
            "settings": get_settings(app_type),
        })

    return render_template(
        "app_update_manager.html",
        applications=applications,
        app_updates_token=session["app_updates_csrf"],
    )


# ============================================================
# COMMON VERSION POLICY RESPONSE
# ============================================================

def build_version_policy(app_type):

    try:
        settings = get_settings(app_type)

        response = jsonify({
            "success": True,

            "enabled": (
                bool(settings.enabled)
                if settings else False
            ),

            "latest_version": (
                settings.latest_version
                if settings else "1.0.0"
            ),

            "minimum_version": (
                settings.minimum_version
                if settings else "1.0.0"
            ),

            "update_message": (
                settings.update_message
                if settings
                else "A new RucHiGo version is available."
            ),
        })

        response.headers["Cache-Control"] = "no-store"

        return response

    except SQLAlchemyError:
        db.session.rollback()

        response = jsonify({
            "success": False,
            "error": "Version settings temporarily unavailable",
        })

        response.headers["Cache-Control"] = "no-store"

        return response, 503


# ============================================================
# CUSTOMER APP VERSION POLICY
# ============================================================

@app_updates_bp.get("/api/app/version-policy")
def version_policy():

    return build_version_policy("customer")


# ============================================================
# DELIVERY PARTNER VERSION POLICY
# ============================================================

@app_updates_bp.get("/api/delivery/version-policy")
def delivery_version_policy():

    return build_version_policy("delivery")


# ============================================================
# RESTAURANT PARTNER VERSION POLICY
# ============================================================

@app_updates_bp.get("/api/restaurant-partner/version-policy")
def restaurant_version_policy():

    return build_version_policy("restaurant")
