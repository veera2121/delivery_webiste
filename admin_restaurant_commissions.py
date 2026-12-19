"""Standalone admin-only restaurant commission manager.

Uses the existing RestaurantSettlementTerms table. No migrations, order edits,
or settlement recalculation. Register admin_commissions_bp once in app.py.
"""
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_wtf.csrf import generate_csrf, validate_csrf
from sqlalchemy.exc import SQLAlchemyError
from wtforms.validators import ValidationError

from extensions import db
from models import Restaurant, DeliveryLocationSettings, RestaurantSettlementTerms

admin_commissions_bp = Blueprint("admin_restaurant_commissions", __name__)
IST = timezone(timedelta(hours=5, minutes=30))


def admin_only(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        # Same Super Admin login gate used by the existing admin dashboard.
        # A restaurant or employee session alone never grants access.
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapped


def parse_rate(raw):
    """Require an explicit, finite rate from 0 through 100, max 2 decimals."""
    raw = str(raw if raw is not None else "").strip()
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", raw):
        raise ValueError("Enter a commission between 0 and 100, with at most two decimal places.")
    try:
        rate = Decimal(raw)
        if not rate.is_finite() or not Decimal("0") <= rate <= Decimal("100"):
            raise ValueError("Commission must be between 0% and 100%.")
        return rate.quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValueError("Invalid commission percentage.") from exc


def display_rate(value):
    if value is None:
        return None
    try:
        return parse_rate(str(value))
    except (ValueError, InvalidOperation):
        return None


def version_for(term_id, updated_at, rate):
    """Compare with the last rendered row to avoid lost concurrent edits."""
    if term_id is None:
        return "new"
    stamp = updated_at.isoformat() if updated_at else "-"
    return f"{term_id}:{stamp}:{rate}"


def local_time(value):
    if not value:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


def read_filters(source):
    location = str(source.get("location_id", "")).strip()
    if location not in ("", "unassigned"):
        if not re.fullmatch(r"[0-9]{1,10}", location) or not 1 <= int(location) <= 2147483647:
            abort(400, "Invalid location filter.")
        location = str(int(location))
    status = str(source.get("rate_status", "all"))
    if status not in ("all", "configured", "unset", "zero"):
        abort(400, "Invalid commission filter.")
    return {"location_id": location, "q": str(source.get("q", "")).strip()[:150],
            "rate_status": status}


def to_list(filters):
    return redirect(url_for("admin_restaurant_commissions.index", **filters), code=303)


@admin_commissions_bp.after_request
def disable_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@admin_commissions_bp.get("/admin/restaurant-commissions")
@admin_only
def index():
    f = read_filters(request.args)
    locations = DeliveryLocationSettings.query.order_by(
        DeliveryLocationSettings.location, DeliveryLocationSettings.id
    ).all()

    # Single joined projection; no access to orders or historical snapshots.
    query = db.session.query(
        Restaurant.id.label("restaurant_id"),
        Restaurant.name.label("restaurant_name"),
        Restaurant.location.label("legacy_location"),
        Restaurant.status.label("restaurant_status"),
        Restaurant.delivery_location_id.label("delivery_location_id"),
        DeliveryLocationSettings.location.label("location_name"),
        RestaurantSettlementTerms.id.label("term_id"),
        RestaurantSettlementTerms.commission_percent.label("commission_percent"),
        RestaurantSettlementTerms.updated_at.label("updated_at"),
        RestaurantSettlementTerms.updated_by.label("updated_by"),
    ).select_from(Restaurant).outerjoin(
        DeliveryLocationSettings,
        DeliveryLocationSettings.id == Restaurant.delivery_location_id
    ).outerjoin(
        RestaurantSettlementTerms,
        RestaurantSettlementTerms.restaurant_id == Restaurant.id
    )
    if f["location_id"] == "unassigned":
        query = query.filter(Restaurant.delivery_location_id.is_(None))
    elif f["location_id"]:
        query = query.filter(Restaurant.delivery_location_id == int(f["location_id"]))
    rows = []
    for row in query.order_by(
        DeliveryLocationSettings.location, Restaurant.name, Restaurant.id
    ).all():
        location = row.location_name or ("Unassigned" if row.delivery_location_id is None else "Location unavailable")
        search = f["q"].casefold()
        if search and search not in " ".join((row.restaurant_name or "", str(row.restaurant_id),
                                             location, row.legacy_location or "")).casefold():
            continue
        rate = display_rate(row.commission_percent)
        rows.append({
            "id": row.restaurant_id,
            "name": row.restaurant_name,
            "location": location,
            "legacy_location": row.legacy_location if not row.location_name else None,
            "status": row.restaurant_status or "Unknown",
            "rate": rate,
            "rate_text": format(rate, ".2f") if rate is not None else "",
            "invalid": row.term_id is not None and rate is None,
            "version": version_for(row.term_id, row.updated_at, row.commission_percent),
            "updated_at": local_time(row.updated_at) if row.term_id else "—",
            "updated_by": row.updated_by or "—",
        })
    # Summary reflects location + search, independent of optional rate-status
    # filter, so missing and zero-rate restaurants are easy to locate.
    stats = {
        "total": len(rows),
        "configured": sum(r["rate"] is not None for r in rows),
        "unset": sum(r["rate"] is None for r in rows),
        "zero": sum(r["rate"] == 0 for r in rows),
    }
    if f["rate_status"] == "configured":
        rows = [r for r in rows if r["rate"] is not None]
    elif f["rate_status"] == "unset":
        rows = [r for r in rows if r["rate"] is None]
    elif f["rate_status"] == "zero":
        rows = [r for r in rows if r["rate"] == 0]

    return render_template(
        "admin_restaurant_commissions.html",
        rows=rows, locations=locations, filters=f, stats=stats,
        form_csrf_token=generate_csrf(),
    )

@admin_commissions_bp.post(
    "/admin/restaurant-commissions/<int:restaurant_id>"
)
@admin_only
def save(restaurant_id):

    # CSRF protection
    try:
        validate_csrf(request.form.get("csrf_token"))
    except ValidationError:
        abort(
            400,
            "Invalid or expired security token. Reload the commission page."
        )

    f = read_filters(request.form)

    # Validate commission
    try:
        rate = parse_rate(
            request.form.get("commission_percent")
        )
    except ValueError as exc:
        flash(str(exc), "error")
        return to_list(f)

    try:

        # PostgreSQL-safe restaurant row lock
        restaurant = (
            Restaurant.query
            .filter_by(id=restaurant_id)
            .enable_eagerloads(False)
            .with_for_update(of=Restaurant)
            .first()
        )

        if restaurant is None:
            db.session.rollback()
            abort(404)

        # PostgreSQL-safe commission row lock
        term = (
            RestaurantSettlementTerms.query
            .filter_by(restaurant_id=restaurant_id)
            .enable_eagerloads(False)
            .with_for_update(of=RestaurantSettlementTerms)
            .first()
        )

        # Prevent concurrent updates
        version = (
            version_for(
                term.id,
                term.updated_at,
                term.commission_percent
            )
            if term else "new"
        )

        if request.form.get("expected_version") != version:

            db.session.rollback()

            flash(
                "This rate changed after you opened the page. "
                "Review the current value and try again.",
                "error"
            )

            return to_list(f)

        restaurant_name = restaurant.name

        # Ignore unchanged commission values
        if (
            term is not None
            and display_rate(term.commission_percent) == rate
        ):

            db.session.rollback()

            flash(
                f"{restaurant_name} is already set to {rate:.2f}%.",
                "info"
            )

            return to_list(f)

        # Admin audit information
        actor = str(
            session.get("admin_username") or "admin"
        )[:120]

        old_rate = term.commission_percent if term else None

        # Create commission terms if not configured
        if term is None:

            term = RestaurantSettlementTerms(
                restaurant_id=restaurant_id
            )

            db.session.add(term)

        # Save commission
        term.commission_percent = rate

        term.updated_at = datetime.now(
            timezone.utc
        ).replace(tzinfo=None)

        term.updated_by = actor

        db.session.commit()

    except SQLAlchemyError:

        db.session.rollback()

        current_app.logger.exception(
            "Restaurant commission save failed "
            "(restaurant_id=%s)",
            restaurant_id
        )

        flash(
            "Commission could not be saved. Refresh and try again.",
            "error"
        )

        return to_list(f)

    current_app.logger.info(
        "Restaurant commission changed: "
        "restaurant_id=%s old=%s new=%s admin=%s",
        restaurant_id,
        old_rate,
        rate,
        actor
    )

    flash(
        f"{restaurant_name}: commission saved at {rate:.2f}%.",
        "success"
    )

    return to_list(f)