"""Admin menu link management. Only sheet_edit_url is written."""
import re
from urllib.parse import urlsplit, parse_qs, urlencode

from flask import abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_wtf.csrf import generate_csrf, validate_csrf
from sqlalchemy.exc import SQLAlchemyError
from wtforms.validators import ValidationError
from extensions import db
from models import Restaurant

DOC_PATH = re.compile(r"^/spreadsheets/(?:u/[0-9]+/)?d/([A-Za-z0-9_-]+)(?:/.*)?$")
PUBLISHED_PATH = re.compile(r"^/spreadsheets/(?:u/[0-9]+/)?d/e/([A-Za-z0-9_-]+)(?:/.*)?$")
MAX_LINK_LENGTH = 1000

def safe_https(raw):
    raw = str(raw or "").strip()
    if not raw or len(raw) > MAX_LINK_LENGTH or any(ord(c) < 32 for c in raw):
        return None
    try:
        p = urlsplit(raw)
        if p.scheme.lower() != "https" or not p.hostname or p.username or p.password:
            return None
        # A malformed/non-HTTPS port is not an ordinary Sheets link.
        if p.port not in (None, 443):
            return None
    except ValueError:
        return None
    return p

def gid_and_key(p):
    query, frag = parse_qs(p.query), parse_qs(p.fragment)
    gid = query.get("gid", [""])[0] or frag.get("gid", [""])[0]
    key = query.get("resourcekey", [""])[0]
    return (gid if re.fullmatch(r"[0-9]{1,12}", gid) else "",
            key if re.fullmatch(r"[A-Za-z0-9_-]{1,200}", key) else "")

def editable_google_url(raw, *, allow_source=False):
    p = safe_https(raw)
    if not p or p.hostname.lower() != "docs.google.com":
        return ""
    if PUBLISHED_PATH.fullmatch(p.path):
        return ""
    match = DOC_PATH.fullmatch(p.path)
    if not match or match.group(1) == "e":
        return ""
    # A manually entered link should be a regular sheet/share URL, not an export.
    if not allow_source and not re.fullmatch(
        r"/spreadsheets/(?:u/[0-9]+/)?d/[A-Za-z0-9_-]+(?:/(?:edit|view))?/?", p.path
    ):
        return ""
    gid, key = gid_and_key(p)
    link = f"https://docs.google.com/spreadsheets/d/{match.group(1)}/edit"
    if key:
        link += "?" + urlencode({"resourcekey": key})
    if gid:
        link += "#gid=" + gid
    return link

def source_view(raw):
    p = safe_https(raw)
    if not p:
        return ""
    if p.hostname.lower() == "docs.google.com":
        match = PUBLISHED_PATH.fullmatch(p.path)
        if match:
            gid, _ = gid_and_key(p)
            url = f"https://docs.google.com/spreadsheets/d/e/{match.group(1)}/pubhtml"
            if gid:
                url += "?" + urlencode({"gid": gid, "single": "true"})
            return url
        doc = editable_google_url(raw, allow_source=True)
        if doc:
            return doc
    return str(raw).strip()

def selection(source):
    return {key: str(source.get(key, "")).strip()[:200]
            for key in ("q", "category", "location")}

def menu_links_page():
    if not session.get("admin_logged_in"):
        return redirect(url_for("admin_login"))

    if request.method == "POST":
        try:
            validate_csrf(request.form.get("csrf_token"))
        except ValidationError:
            abort(400, "Invalid or expired security token. Reload the menu links page.")
        filters = selection(request.form)
        def back():
            return redirect(url_for("admin_restaurant_menu_links", **filters), code=303)
        restaurant_id = request.form.get("restaurant_id", type=int)
        if not restaurant_id or restaurant_id < 1:
            abort(400, "Invalid restaurant.")
        raw = str(request.form.get("sheet_edit_url", "")).strip()
        if raw:
            link = editable_google_url(raw)
            if not link:
                flash("Paste the original Google Sheets edit or sharing link, not a published CSV link.", "error")
                return back()
        else:
            link = None
        try:
            restaurant = (
                Restaurant.query.filter_by(id=restaurant_id)
                .enable_eagerloads(False).with_for_update(of=Restaurant).first()
            )
            if restaurant is None:
                db.session.rollback()
                abort(404)
            name = restaurant.name
            # Stale forms must not overwrite a newer admin edit.
            if (restaurant.sheet_edit_url or "") != request.form.get("expected_edit_url", ""):
                db.session.rollback()
                flash("The edit link changed. Review the latest value before saving.", "error")
                return back()
            restaurant.sheet_edit_url = link
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            current_app.logger.exception("Restaurant menu edit link save failed: restaurant_id=%s", restaurant_id)
            flash("The edit link could not be saved. Please try again.", "error")
            return back()
        flash(f"{name}: editable menu link {'saved' if link else 'cleared'}. CSV source unchanged.", "success")
        return back()

    filters = selection(request.args)
    rows = []
    categories, locations = set(), set()
    for restaurant in Restaurant.query.order_by(Restaurant.name, Restaurant.id).all():
        raw = (restaurant.sheet_url or "").strip()
        explicit = (restaurant.sheet_edit_url or "").strip()
        saved = editable_google_url(explicit)
        inferred = editable_google_url(raw, allow_source=True)
        category = restaurant.category_type or "Other"
        location = restaurant.location or "Unassigned"
        categories.add(category)
        locations.add(location)
        rows.append(dict(id=restaurant.id, name=restaurant.name, category=category,
                         location=location, saved_edit_url=explicit,
                         edit_link=saved or inferred, explicit=bool(saved),
                         view_link=source_view(raw), source_link=raw if safe_https(raw) else ""))
    stats = dict(total=len(rows), available=sum(bool(r["edit_link"]) for r in rows),
                 missing=sum(not r["edit_link"] for r in rows))
    filtered = [r for r in rows if (
        (not filters["category"] or r["category"] == filters["category"])
        and (not filters["location"] or r["location"] == filters["location"])
        and (not filters["q"] or filters["q"].casefold() in
             f'{r["name"]} {r["location"]} {r["id"]}'.casefold())
    )]
    response = current_app.make_response(render_template("admin_restaurant_menu_links.html",
                    rows=filtered, stats=stats, categories=sorted(categories), locations=sorted(locations),
                    filters=filters, form_csrf_token=generate_csrf()))
    response.headers["Cache-Control"] = "private, no-store"
    return response
