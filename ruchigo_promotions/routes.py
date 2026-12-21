from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit
import re
import secrets

import click
from flask import (
    Blueprint, abort, current_app, flash, jsonify, redirect, render_template,
    request, send_file, session, url_for
)
from sqlalchemy import func, text
from sqlalchemy.exc import SQLAlchemyError
from extensions import db
from models import Order, DeliveryLocationSettings
from .models import (
    PromotionCampaign, PromotionTarget, PromotionImage, PromotionPrice,
    PromotionPlacement, PromotionEvent, PROMOTION_TABLES
)
from .policy import (
    DEFAULT_PRICES, utc_now, parse_ist, ist_value, campaign_status,
    is_live, booking_error, choose_campaign
)
from .images import encode_image, MAX_GALLERY

bp = Blueprint(
    "ruchigo_promotions", __name__, template_folder="templates",
    static_folder="static", static_url_path="/local-promotions-assets"
)
EVENTS = ("impression", "popup_open", "phone", "whatsapp", "website", "directions")
PAYMENT_STATES = ("pending", "paid", "failed", "refunded")
ROLE_FIELDS = {"banner": "banner_image", "mobile": "mobile_image",
               "cover": "cover_image", "logo": "logo_image"}


def admin_required(fn):
    @wraps(fn)
    def inner(*args, **kwargs):
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login"))
        if request.method == "POST":
            expected = session.get("rg_promo_csrf", "")
            submitted = request.form.get("promo_csrf", "")
            if not expected or not submitted.isascii() or not secrets.compare_digest(expected, submitted):
                abort(400, "Invalid promotion form token. Reload the page.")
        return fn(*args, **kwargs)
    return inner


@bp.before_request
def request_limits():
    if request.method == "POST":
        # Flask 3.1 supports a per-request limit. Do not change other routes.
        request.max_content_length = 52 * 1024 * 1024 if request.endpoint in {
            "ruchigo_promotions.create", "ruchigo_promotions.edit"
        } else 64 * 1024


@bp.context_processor
def template_helpers():
    def promo_csrf():
        if not session.get("rg_promo_csrf"):
            session["rg_promo_csrf"] = secrets.token_urlsafe(32)
        return session["rg_promo_csrf"]
    return {
        "promo_csrf": promo_csrf,
        "ist_value": ist_value,
        "status_of": lambda c: campaign_status(c, utc_now()),
        "rupees": lambda paise: f"{Decimal(int(paise or 0)) / 100:,.2f}",
    }


def _lock(namespace, key=0):
    # PostgreSQL advisory transaction locks coordinate Railway workers.
    # The fallback is for isolated SQLite development tests only.
    if db.engine.dialect.name == "postgresql":
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, :key)"),
            {"namespace": namespace, "key": int(key)},
        )


def _booking_lock():
    _lock(726430, 0)


def _order_lock(order):
    _lock(726431, order.id)


def _locations():
    return DeliveryLocationSettings.query.filter_by(is_active=True).order_by(
        DeliveryLocationSettings.location.asc()
    ).all()


def _location_labels():
    return {loc.id: loc.location for loc in DeliveryLocationSettings.query.all()}


def _money(value):
    try:
        decimal = Decimal(str(value).strip())
        if not decimal.is_finite() or decimal < 0 or decimal > 1_000_000:
            raise ValueError
        paise = decimal * 100
        if paise != paise.to_integral_value():
            raise ValueError
        return int(paise)
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a valid INR amount (up to ₹10,00,000, max two decimal places).")


def _field(form, key, maximum, required=False):
    value = (form.get(key) or "").strip()
    if (required and not value) or len(value) > maximum:
        raise ValueError(f"{key.replace('_', ' ').title()} must be {'between 1 and ' if required else 'at most '}{maximum} characters.")
    return value


def _number(value):
    if not value:
        return ""
    if not re.fullmatch(r"[+0-9() .-]+", value):
        raise ValueError("Phone and WhatsApp fields must contain a valid phone number.")
    digits = re.sub(r"\D", "", value)
    if len(digits) == 10:
        digits = "91" + digits
    if not 11 <= len(digits) <= 15 or digits.startswith("0"):
        raise ValueError("Use a 10-digit Indian number or an international country-code number.")
    return digits


def _url(value):
    if not value:
        return ""
    try:
        u = urlsplit(value)
        _ = u.port
        if (u.scheme.lower() != "https" or not u.hostname or u.username or u.password
                or any(ch.isspace() or ord(ch) < 32 for ch in value) or "\\" in value):
            raise ValueError
    except ValueError:
        raise ValueError("Website and maps links must be valid HTTPS URLs.")
    return value


def _read_campaign(form, existing):
    valid_locations = {loc.id for loc in _locations()}
    try:
        locations = {int(value) for value in form.getlist("location_ids")}
        slot = int(form.get("slot", ""))
        pricing_id = int(form.get("pricing_id") or 0) or None
    except ValueError:
        raise ValueError("Invalid slot, location or pricing package.")
    if not locations or not locations <= valid_locations:
        raise ValueError("Select at least one active delivery location.")
    mode = form.get("mode")
    if slot not in (1, 2) or mode not in ("exclusive", "rotation") or (slot == 1 and mode != "exclusive"):
        raise ValueError("Top 1 is exclusive; Top 2 can be exclusive or rotational.")
    try:
        starts = parse_ist(form.get("starts_at", ""))
        ends = parse_ist(form.get("ends_at", ""))
    except (ValueError, OverflowError):
        raise ValueError("Choose valid start and end times in IST.")
    if ends <= starts:
        raise ValueError("Campaign end must be after its start.")
    payment = form.get("payment_status", "pending")
    if payment not in PAYMENT_STATES:
        raise ValueError("Invalid payment status.")

    plan = db.session.get(PromotionPrice, pricing_id) if pricing_id else None
    if pricing_id and (not plan or plan.slot != slot or plan.mode != mode):
        raise ValueError("The selected price package must match the slot and mode.")
    if plan and ends - starts != timedelta(days=plan.days):
        raise ValueError(f"The package requires exactly {plan.days} day(s). Choose custom pricing for other dates.")
    raw_amount = (form.get("amount") or "").strip()
    if raw_amount:
        amount = _money(raw_amount)
    elif plan:
        # Preserve old quoted amount for edits; a blank amount explicitly re-quotes.
        amount = plan.amount_paise * len(locations)
    else:
        raise ValueError("Enter an agreed campaign amount or select a pricing package.")
    if amount > 100_000_000:
        raise ValueError("Total campaign amount exceeds ₹10,00,000.")

    data = {
        "business_name": _field(form, "business_name", 160, True),
        "category": _field(form, "category", 100),
        "title": _field(form, "title", 180, True),
        "headline": _field(form, "headline", 180),
        "description": _field(form, "description", 5000, True),
        "terms": _field(form, "terms", 3000),
        "address": _field(form, "address", 500),
        "phone": _number(_field(form, "phone", 40)),
        "whatsapp": _number(_field(form, "whatsapp", 40)),
        "website_url": _url(_field(form, "website_url", 1000)),
        "maps_url": _url(_field(form, "maps_url", 1000)),
        "slot": slot, "mode": mode, "starts_at": starts, "ends_at": ends,
        "enabled": form.get("enabled") == "on", "payment_status": payment,
        "amount_paise": amount, "pricing_id": pricing_id,
        "payment_reference": _field(form, "payment_reference", 160),
    }
    return data, locations


def _check_booking(data, location_ids, campaign_id=None):
    candidate = SimpleNamespace(
        id=campaign_id, archived=False, **data
    )
    existing = PromotionCampaign.query.filter(
        PromotionCampaign.slot == candidate.slot,
        PromotionCampaign.enabled.is_(True),
        PromotionCampaign.archived.is_(False),
        PromotionCampaign.payment_status == "paid",
        PromotionCampaign.starts_at < candidate.ends_at,
        PromotionCampaign.ends_at > candidate.starts_at,
        PromotionCampaign.targets.any(PromotionTarget.location_id.in_(location_ids)),
    ).all()
    error = booking_error(candidate, existing, location_ids)
    if error:
        labels = _location_labels()
        raise ValueError(f"{labels.get(error[0], error[0])}: {error[1]}")


def _prepare_images(campaign):
    existing = list(campaign.images) if campaign else []
    existing_by_id = {i.id: i for i in existing}
    try:
        remove = {int(value) for value in request.form.getlist("remove_image")}
    except ValueError:
        raise ValueError("Invalid selected image.")
    if not remove <= existing_by_id.keys():
        raise ValueError("An image does not belong to this campaign.")
    new = []
    replace_roles = set()
    for role, field in ROLE_FIELDS.items():
        f = request.files.get(field)
        if f and f.filename:
            content, width, height = encode_image(f, role)
            new.append((role, content, width, height))
            replace_roles.add(role)
    gallery = [f for f in request.files.getlist("gallery_images") if f and f.filename]
    gallery_count = sum(i.role == "gallery" and i.id not in remove for i in existing)
    if gallery_count + len(gallery) > MAX_GALLERY:
        raise ValueError(f"Maximum {MAX_GALLERY} gallery images per campaign.")
    for f in gallery:
        content, width, height = encode_image(f, "gallery")
        new.append(("gallery", content, width, height))
    keep = [i for i in existing if i.id not in remove and i.role not in replace_roles]
    if not any(i.role == "banner" for i in keep) and "banner" not in replace_roles:
        raise ValueError("Upload a main banner image.")
    positions = {}
    for i in keep:
        if i.role == "gallery":
            try:
                positions[i.id] = min(9999, max(0, int(request.form.get(f"sort_{i.id}", i.sort_order))))
            except ValueError:
                raise ValueError("Gallery order must be a number.")
    return keep, new, positions


def _apply_images(campaign, keep, new, positions):
    for image in list(campaign.images):
        if image not in keep:
            campaign.images.remove(image)
    for image in keep:
        if image.id in positions:
            image.sort_order = positions[image.id]
    position = max([0] + list(positions.values()))
    for role, content, width, height in new:
        if role == "gallery":
            position += 1
        campaign.images.append(PromotionImage(
            role=role, content=content, width=width, height=height,
            sort_order=position if role == "gallery" else 0,
            filename=f"promotion-{role}.jpg", mime="image/jpeg",
        ))


def _form(campaign, posted=False, status=200):
    now = utc_now()
    defaults = {
        "business_name": "", "category": "", "title": "", "headline": "",
        "description": "", "terms": "", "address": "", "phone": "", "whatsapp": "",
        "website_url": "", "maps_url": "", "slot": "1", "mode": "exclusive",
        "starts_at": ist_value(now), "ends_at": ist_value(now + timedelta(days=7)),
        "payment_status": "pending", "payment_reference": "", "amount": "",
        "pricing_id": "", "enabled": True,
    }
    chosen = set()
    if campaign:
        for key in defaults:
            if key in ("starts_at", "ends_at", "amount", "pricing_id", "enabled"):
                continue
            defaults[key] = str(getattr(campaign, key) or "")
        defaults.update(
            starts_at=ist_value(campaign.starts_at), ends_at=ist_value(campaign.ends_at),
            amount=f"{Decimal(campaign.amount_paise) / 100:.2f}",
            pricing_id=str(campaign.pricing_id or ""), enabled=campaign.enabled,
        )
        chosen = campaign.location_ids
    if posted:
        for key in defaults:
            defaults[key] = request.form.get(key, "")
        defaults["enabled"] = request.form.get("enabled") == "on"
        chosen = {int(v) for v in request.form.getlist("location_ids") if v.isdigit()}
    return render_template(
        "ruchigo_promotions/form.html", c=campaign, values=defaults, chosen=chosen,
        locations=_locations(), prices=PromotionPrice.query.order_by(
            PromotionPrice.slot, PromotionPrice.mode, PromotionPrice.days
        ).all()
    ), status


@bp.get("/admin/promotions")
@admin_required
def dashboard():
    status = request.args.get("status", "all")
    location = request.args.get("location_id", type=int)
    page = max(1, request.args.get("page", 1, type=int))
    now = utc_now()
    q = PromotionCampaign.query
    if status == "Archived":
        q = q.filter(PromotionCampaign.archived.is_(True))
    else:
        q = q.filter(PromotionCampaign.archived.is_(False))
        if status == "Expired":
            q = q.filter(PromotionCampaign.ends_at <= now)
        elif status == "Paused":
            q = q.filter(PromotionCampaign.ends_at > now, PromotionCampaign.enabled.is_(False))
        elif status == "Unpaid":
            q = q.filter(PromotionCampaign.ends_at > now, PromotionCampaign.enabled.is_(True), PromotionCampaign.payment_status != "paid")
        elif status in ("Active", "Scheduled"):
            q = q.filter(PromotionCampaign.enabled.is_(True), PromotionCampaign.payment_status == "paid", PromotionCampaign.ends_at > now)
            q = q.filter(PromotionCampaign.starts_at <= now if status == "Active" else PromotionCampaign.starts_at > now)
    if location:
        q = q.filter(PromotionCampaign.targets.any(PromotionTarget.location_id == location))
    result = q.order_by(PromotionCampaign.created_at.desc(), PromotionCampaign.id.desc()).paginate(
        page=page, per_page=20, error_out=False
    )
    counts = _event_counts([c.id for c in result.items])
    active = PromotionCampaign.query.filter(
        PromotionCampaign.archived.is_(False), PromotionCampaign.enabled.is_(True),
        PromotionCampaign.payment_status == "paid",
        PromotionCampaign.starts_at <= now, PromotionCampaign.ends_at > now
    ).count()
    value = db.session.query(func.coalesce(func.sum(PromotionCampaign.amount_paise), 0)).filter(PromotionCampaign.payment_status == "paid").scalar()
    all_counts = _event_counts()
    totals = {kind: sum(row.get(kind, 0) for row in all_counts.values()) for kind in EVENTS}
    return render_template(
        "ruchigo_promotions/dashboard.html", result=result, status=status, selected_location=location,
        locations=_locations(), labels=_location_labels(), counts=counts,
        active=active, paid_value=value, totals=totals
    )


def _save(campaign=None):
    try:
        data, locations = _read_campaign(request.form, campaign)
        keep, new, positions = _prepare_images(campaign)
        _booking_lock()
        # Recheck after acquiring the lock; no simultaneous booking can win.
        _check_booking(data, locations, campaign.id if campaign else None)
        if campaign is None:
            campaign = PromotionCampaign(**data)
            db.session.add(campaign)
        else:
            if campaign.archived:
                raise ValueError("Archived campaigns cannot be edited.")
            for key, value in data.items():
                setattr(campaign, key, value)
        old_targets = {t.location_id: t for t in campaign.targets}
        for location_id, target in old_targets.items():
            if location_id not in locations:
                campaign.targets.remove(target)
        for location_id in locations - old_targets.keys():
            campaign.targets.append(PromotionTarget(location_id=location_id))
        _apply_images(campaign, keep, new, positions)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc) + " Re-select any new image files before saving again.", "error")
        return False
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Promotion save failed")
        flash("Could not save the promotion. No changes were committed.", "error")
        return False
    flash("Promotion saved successfully.", "success")
    return True


@bp.route("/admin/promotions/new", methods=["GET", "POST"])
@admin_required
def create():
    if request.method == "POST":
        if _save():
            return redirect(url_for("ruchigo_promotions.dashboard"))
        return _form(None, posted=True, status=400)
    return _form(None)


@bp.route("/admin/promotions/<int:campaign_id>/edit", methods=["GET", "POST"])
@admin_required
def edit(campaign_id):
    if request.method == "POST":
        _booking_lock()
    campaign = db.get_or_404(PromotionCampaign, campaign_id)
    if campaign.archived:
        abort(404)
    if request.method == "POST":
        if _save(campaign):
            return redirect(url_for("ruchigo_promotions.dashboard"))
        return _form(campaign, posted=True, status=400)
    return _form(campaign)


@bp.post("/admin/promotions/<int:campaign_id>/toggle")
@admin_required
def toggle(campaign_id):
    _booking_lock()
    c = db.get_or_404(PromotionCampaign, campaign_id)
    if c.archived:
        abort(404)
    try:
        enable = not c.enabled
        if enable:
            data = dict(slot=c.slot, mode=c.mode, starts_at=c.starts_at, ends_at=c.ends_at,
                        enabled=True, payment_status=c.payment_status)
            if not c.location_ids or not any(i.role == "banner" for i in c.images):
                raise ValueError("A campaign requires a target location and banner.")
            _check_booking(data, c.location_ids, c.id)
        c.enabled = enable
        db.session.commit()
        flash("Campaign enabled." if enable else "Campaign paused.", "success")
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), "error")
    return redirect(url_for("ruchigo_promotions.dashboard"))


@bp.post("/admin/promotions/<int:campaign_id>/archive")
@admin_required
def archive(campaign_id):
    _booking_lock()
    c = db.get_or_404(PromotionCampaign, campaign_id)
    c.archived = True
    c.enabled = False
    db.session.commit()
    flash("Campaign archived. Historical analytics retained.", "success")
    return redirect(url_for("ruchigo_promotions.dashboard"))


@bp.route("/admin/promotions/pricing", methods=["GET", "POST"])
@admin_required
def pricing():
    prices = PromotionPrice.query.order_by(PromotionPrice.slot, PromotionPrice.mode, PromotionPrice.days).all()
    if request.method == "POST":
        try:
            amounts = {p.id: _money(request.form.get(f"price_{p.id}", "")) for p in prices}
            for p in prices:
                p.amount_paise = amounts[p.id]
            db.session.commit()
            flash("Rates updated. Existing campaign amounts are unchanged.", "success")
            return redirect(url_for("ruchigo_promotions.pricing"))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), "error")
    return render_template("ruchigo_promotions/pricing.html", prices=prices)


def _event_counts(ids=None, starts=None, ends=None):
    q = db.session.query(PromotionEvent.campaign_id, PromotionEvent.kind, func.count(PromotionEvent.id))
    if ids is not None:
        if not ids:
            return {}
        q = q.filter(PromotionEvent.campaign_id.in_(ids))
    if starts:
        q = q.filter(PromotionEvent.occurred_at >= starts)
    if ends:
        q = q.filter(PromotionEvent.occurred_at < ends)
    counts = {}
    for cid, kind, count in q.group_by(PromotionEvent.campaign_id, PromotionEvent.kind).all():
        counts.setdefault(cid, {})[kind] = count
    return counts


@bp.get("/admin/promotions/analytics")
@admin_required
def analytics():
    start = request.args.get("start", "")
    end = request.args.get("end", "")
    selected = request.args.get("campaign_id", type=int)
    start_at = end_at = None
    try:
        if start:
            start_at = parse_ist(start + "T00:00")
        if end:
            end_at = parse_ist(end + "T00:00") + timedelta(days=1)
        if start_at and end_at and end_at <= start_at:
            raise ValueError
    except ValueError:
        flash("Invalid analytics date range.", "error")
        return redirect(url_for("ruchigo_promotions.analytics"))
    all_campaigns = PromotionCampaign.query.order_by(PromotionCampaign.created_at.desc()).all()
    campaigns = [c for c in all_campaigns if not selected or c.id == selected]
    counts = _event_counts([c.id for c in campaigns], start_at, end_at)
    return render_template(
        "ruchigo_promotions/analytics.html", campaigns=campaigns, all_campaigns=all_campaigns,
        counts=counts, start=start, end=end, selected=selected
    )


def _media_url(image):
    return url_for("ruchigo_promotions.media", image_id=image.id)


@bp.get("/api/promotions/images/<int:image_id>")
def media(image_id):
    image = db.get_or_404(PromotionImage, image_id)
    c = db.get_or_404(PromotionCampaign, image.campaign_id)
    if not session.get("admin_logged_in") and not is_live(c, utc_now()):
        abort(404)
    response = send_file(BytesIO(image.content), mimetype=image.mime, download_name=image.filename, max_age=0)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _api_response(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def _owned_order(ref):
    auth = current_app.extensions["ruchigo_promotions_auth"]
    if auth["customer"]() is None:
        return None, _api_response({"success": False, "message": "Login required"}, 401)
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 64:
        return None, _api_response({"success": False, "message": "Order ID is required"}, 400)
    order = Order.query.filter_by(order_id=ref.strip()).first()
    if order is None or not auth["owns_order"](order):
        return None, _api_response({"success": False, "message": "Order not found"}, 404)
    return order, None


def _eligible_order_location(order):
    if str(order.status or "").strip().lower() in {"cancelled", "canceled", "cna", "failed", "refunded"}:
        return None
    if str(order.payment_type or "").strip().lower() == "online" and str(order.payment_status or "").strip().lower() != "paid":
        return None
    if not order.delivery_location_id:
        return None
    loc = db.session.get(DeliveryLocationSettings, order.delivery_location_id)
    return loc if loc and loc.is_active else None


def _actions(c):
    return {
        "phone": f"tel:+{c.phone}" if c.phone else None,
        "whatsapp": f"https://wa.me/{c.whatsapp}" if c.whatsapp else None,
        "website": c.website_url or None,
        "directions": c.maps_url or None,
    }


def _serialize(c, location):
    images = {}
    gallery = []
    for image in sorted(c.images, key=lambda i: (i.sort_order, i.id)):
        item = {"url": _media_url(image), "width": image.width, "height": image.height}
        if image.role == "gallery":
            gallery.append(item)
        else:
            images[image.role] = item
    return {
        "id": c.id, "slot": c.slot, "mode": c.mode,
        "business_name": c.business_name, "category": c.category,
        "title": c.title, "headline": c.headline, "description": c.description,
        "terms": c.terms, "address": c.address, "location": location.location,
        "banner_image": images.get("banner"), "mobile_image": images.get("mobile"),
        "cover_image": images.get("cover") or images.get("banner"), "logo_image": images.get("logo"),
        "gallery": gallery, "actions": _actions(c), "label": "Sponsored",
        "starts_at_ist": ist_value(c.starts_at, "%Y-%m-%dT%H:%M:%S+05:30"),
        "ends_at_ist": ist_value(c.ends_at, "%Y-%m-%dT%H:%M:%S+05:30"),
    }


@bp.get("/api/promotions/active")
def active():
    order, error = _owned_order(request.args.get("order_id"))
    if error is not None:
        return error
    loc = _eligible_order_location(order)
    if not loc:
        return _api_response({"success": True, "banners": []})
    try:
        _order_lock(order)
        now = utc_now()
        candidates = PromotionCampaign.query.filter(
            PromotionCampaign.archived.is_(False), PromotionCampaign.enabled.is_(True),
            PromotionCampaign.payment_status == "paid",
            PromotionCampaign.starts_at <= now, PromotionCampaign.ends_at > now,
            PromotionCampaign.targets.any(PromotionTarget.location_id == loc.id),
        ).all()
        candidates = [c for c in candidates if any(i.role == "banner" for i in c.images)]
        banners = []
        for slot in (1, 2):
            placement = db.session.get(PromotionPlacement, (order.id, slot))
            picked = choose_campaign(
                [c for c in candidates if c.slot == slot],
                order.id, slot, loc.id,
                placement.campaign_id if placement and placement.location_id == loc.id else None,
            )
            if not picked:
                if placement:
                    db.session.delete(placement)
                continue
            if placement is None:
                placement = PromotionPlacement(order_pk=order.id, slot=slot, campaign_id=picked.id, location_id=loc.id)
                db.session.add(placement)
            elif placement.campaign_id != picked.id or placement.location_id != loc.id:
                placement.campaign_id = picked.id
                placement.location_id = loc.id
                placement.assigned_at = now
            banners.append(_serialize(picked, loc))
        db.session.commit()
        return _api_response({"success": True, "banners": banners})
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Promotion lookup failed")
        return _api_response({"success": False, "banners": [], "message": "Promotions temporarily unavailable"}, 503)


@bp.post("/api/promotions/event")
def event():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _api_response({"success": False, "message": "JSON object required"}, 400)
    kind = data.get("event")
    if kind not in EVENTS:
        return _api_response({"success": False, "message": "Invalid event"}, 400)
    cid = data.get("campaign_id")
    if type(cid) is not int or not 0 < cid <= 2147483647:
        return _api_response({"success": False, "message": "Invalid campaign ID"}, 400)
    order, error = _owned_order(data.get("order_id"))
    if error is not None:
        return error
    loc = _eligible_order_location(order)
    if not loc:
        return _api_response({"success": False, "message": "Promotion not available"}, 404)
    try:
        _order_lock(order)
        c = db.session.get(PromotionCampaign, cid)
        if not c or not is_live(c, utc_now()) or loc.id not in c.location_ids:
            return _api_response({"success": False, "message": "Promotion not available"}, 404)
        placement = db.session.get(PromotionPlacement, (order.id, c.slot))
        if not placement or placement.campaign_id != cid or placement.location_id != loc.id:
            return _api_response({"success": False, "message": "Promotion was not assigned to this order"}, 404)
        if kind in ("phone", "whatsapp", "website", "directions") and not _actions(c)[kind]:
            return _api_response({"success": False, "message": "This action is not available"}, 400)
        previous = PromotionEvent.query.filter_by(campaign_id=cid, order_pk=order.id, kind=kind).first()
        if previous:
            db.session.commit()
            return _api_response({"success": True, "recorded": False})
        db.session.add(PromotionEvent(campaign_id=cid, order_pk=order.id, slot=c.slot, kind=kind))
        db.session.commit()
        return _api_response({"success": True, "recorded": True})
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception("Promotion tracking failed")
        return _api_response({"success": False, "message": "Tracking temporarily unavailable"}, 503)


def register_promotions(app, *, csrf, get_authenticated_customer, customer_owns_order):
    """Register once, after the existing app's customer helpers are defined."""
    if "ruchigo_promotions" in app.blueprints:
        return
    app.extensions["ruchigo_promotions_auth"] = {
        "customer": get_authenticated_customer, "owns_order": customer_owns_order
    }
    # Only the analytics event API is exempt; admin POSTs have independent
    # CSRF protection, plus the app's usual CSRF token when globally enabled.
    if csrf is not None:
        csrf.exempt(event)
    app.register_blueprint(bp)

    @app.cli.command("promotions-init")
    def promotions_init():
        """Create only the six promotion tables and seed missing prices."""
        try:
            with db.engine.begin() as connection:
                if db.engine.dialect.name == "postgresql":
                    connection.execute(text("SELECT pg_advisory_xact_lock(726430, 0)"))
                db.metadata.create_all(bind=connection, tables=list(PROMOTION_TABLES), checkfirst=True)
            _booking_lock()
            for (slot, mode), plans in DEFAULT_PRICES.items():
                for days, price in plans.items():
                    if not PromotionPrice.query.filter_by(slot=slot, mode=mode, days=days).first():
                        db.session.add(PromotionPrice(slot=slot, mode=mode, days=days, amount_paise=price * 100))
            db.session.commit()
            click.echo("Local promotions tables and missing price defaults are ready.")
        except SQLAlchemyError as exc:
            db.session.rollback()
            raise click.ClickException("Promotion initialization failed; check the database logs.") from exc
