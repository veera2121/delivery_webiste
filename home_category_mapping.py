"""Opt-in persistent category mappings for restaurant and bakery Home feeds."""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone

SECTION_MAP = {
    "restaurant": {"food"},
    "bakery": {"snacks", "bakery", "beverage", "beverages", "dessert", "desserts"},
}
MAX_GROUPS = 100
MAX_NAMES = 250
MAX_CATALOG = 5000
TABLE_NAME = "rg_home_category_mapping"


def normalized(value):
    return str(value or "").strip().lower()


def clean_selection(values, max_count, max_length):
    values = sorted({normalized(v) for v in values if normalized(v)})
    if len(values) > max_count or any(len(v) > max_length for v in values):
        raise ValueError("Too many selections or a label is too long.")
    return values


def make_config(mode, groups, names):
    if mode not in {"automatic", "extend", "replace"}:
        raise ValueError("Invalid matching mode.")
    groups = clean_selection(groups, MAX_GROUPS, 100)
    names = clean_selection(names, MAX_NAMES, 200)
    if mode == "automatic":
        return {"mode": mode, "groups": [], "names": []}
    if not groups and not names:
        raise ValueError("Select at least one menu group or exact item name.")
    return {"mode": mode, "groups": groups, "names": names}


def decode_config(value):
    v = json.loads(value)
    if not isinstance(v, dict) or not isinstance(v.get("groups"), list) or not isinstance(v.get("names"), list):
        raise ValueError("Invalid stored mapping.")
    if any(not isinstance(x,str) for x in v["groups"] + v["names"]):
        raise ValueError("Invalid stored mapping.")
    return make_config(v.get("mode"), v["groups"], v["names"])


def register_category_mapping(app, *, db, Restaurant, MenuItem, Category,
                              CategoryLocation, DeliveryLocationSettings,
                              category_roots):
    """Register table metadata, admin and CLI. Never performs DDL at import."""
    from flask import abort, flash, redirect, request, session, url_for
    from flask_wtf.csrf import generate_csrf, validate_csrf
    from wtforms.validators import ValidationError
    from sqlalchemy import func, case, select, or_, insert, update
    from sqlalchemy.exc import SQLAlchemyError, IntegrityError
    import click

    table = db.Table(
        TABLE_NAME,
        db.Column("category_id", db.Integer, db.ForeignKey("category.id", ondelete="CASCADE"), primary_key=True),
        db.Column("location_key", db.String(100), primary_key=True),
        db.Column("service", db.String(20), primary_key=True),
        db.Column("config_json", db.Text, nullable=False),
        db.Column("revision", db.String(32), nullable=False),
        db.Column("updated_at", db.DateTime(timezone=True), nullable=False),
    )

    app.config.setdefault("RG_CATEGORY_MAPPING_ENABLED",
                          normalized(os.getenv("RUCHIGO_CATEGORY_MAPPING_ENABLED")) in {"1", "true", "yes"})

    def enabled():
        return bool(app.config["RG_CATEGORY_MAPPING_ENABLED"])

    def key_filter(category_id, location, service):
        return (table.c.category_id == category_id, table.c.location_key == normalized(location),
                table.c.service == service)

    def get_config(roots, location, service):
        if not enabled() or not roots or service not in SECTION_MAP:
            return None, ""
        # If the same Home label appears in multiple sections, old API treats
        # it as one category. Use the same deterministic representative in admin.
        key = min(roots)
        row = db.session.execute(select(table.c.config_json, table.c.revision)
                                 .where(*key_filter(key, location, service))).first()
        if not row:
            return None, ""
        return decode_config(row.config_json), row.revision

    def predicate(config):
        return or_(
            func.lower(func.trim(MenuItem.category)).in_(config["groups"]),
            func.lower(func.trim(MenuItem.name)).in_(config["names"]),
        )

    def master_rows(location, service):
        return (Category.query.join(CategoryLocation, CategoryLocation.category_id == Category.id)
                .filter(Category.is_active.is_(True),
                        func.lower(func.trim(Category.section)).in_(sorted(SECTION_MAP[service])),
                        func.lower(func.trim(CategoryLocation.location)) == normalized(location))
                .distinct().all())

    def catalog(location, service):
        rows = DeliveryLocationSettings.query.filter(
            func.lower(func.trim(DeliveryLocationSettings.location)) == normalized(location)).all()
        ids = [r.id for r in rows if r.is_active]
        if rows and not ids:
            return [], []
        shops = Restaurant.query.filter(
            Restaurant.category_type == service,
            func.lower(func.trim(Restaurant.status)) == "active")
        shops = shops.filter(Restaurant.delivery_location_id.in_(ids)) if ids else shops.filter(
            func.lower(func.trim(Restaurant.location)) == normalized(location))
        shop_ids = [r[0] for r in shops.with_entities(Restaurant.id).all()]
        # Only metadata, grouped; no full item objects, images or customer data.
        group_expr = func.lower(func.trim(MenuItem.category))
        name_expr = func.lower(func.trim(MenuItem.name))
        records = (db.session.query(group_expr.label("group_key"), name_expr.label("name_key"),
                                    func.min(MenuItem.category).label("group_name"),
                                    func.min(MenuItem.name).label("item_name"),
                                    func.count(MenuItem.id).label("total"),
                                    func.sum(case((func.lower(func.trim(MenuItem.availability)) == "yes", 1),
                                                  else_=0)).label("available"))
                   .filter(MenuItem.restaurant_id.in_(shop_ids), MenuItem.item_type != "grocery",
                           MenuItem.category.isnot(None))
                   .group_by(group_expr, name_expr)
                   .order_by(group_expr, name_expr).limit(MAX_CATALOG + 1).all())
        if len(records) > MAX_CATALOG:
            raise ValueError("Catalog exceeds the admin page limit. Contact support before saving.")
        groups, names = {}, {}
        for row in records:
            for dest, key, label in ((groups,row.group_key,row.group_name),
                                     (names,row.name_key,row.item_name)):
                if not key:
                    continue
                entry = dest.setdefault(key, {"key": key, "label": label, "total": 0, "available": 0})
                entry["total"] += int(row.total)
                entry["available"] += int(row.available or 0)
            if row.group_key and row.name_key:
                names[row.name_key].setdefault("groups", set()).add(row.group_name)
        return sorted(groups.values(),key=lambda x:x["label"].lower()), sorted(names.values(),key=lambda x:x["label"].lower())

    @app.cli.command("home-category-mapping-init")
    def init_table():
        """Create only the new mapping table; no menu records are changed."""
        table.create(bind=db.engine, checkfirst=True)
        click.echo("READY: " + TABLE_NAME)

    def return_to_categories(location="", service="restaurant", category=""):
        return url_for("manage_categories", mapping_open="1", location=location,
                       service=service, category=category, _anchor="rg-home-category-mapping")

    def build_state(args):
        location = (args.get("location") or "").strip()
        service = normalized(args.get("service") or "restaurant")
        category = (args.get("category") or "").strip()
        if service not in SECTION_MAP or len(location) > 100 or len(category) > 100:
            raise ValueError("Choose a valid service and location.")
        locations = sorted({r[0] for r in db.session.query(CategoryLocation.location)
                            .join(Category, Category.id == CategoryLocation.category_id)
                            .filter(Category.is_active.is_(True)).distinct().all() if r[0]})
        if not location and locations:
            location = locations[0]
        if location and normalized(location) not in {normalized(x) for x in locations}:
            raise ValueError("Unknown location.")
        master = master_rows(location, service) if location else []
        categories = sorted({r.name for r in master if r.name}, key=str.lower)
        if not category and categories:
            category = categories[0]
        roots = category_roots(master,category) if category else set()
        if category and not roots:
            raise ValueError("Category not assigned to this service area.")
        config, revision = {"mode":"automatic","groups":[],"names":[]}, ""
        groups, names, problem = [], [], ""
        ready = enabled()
        if ready and roots:
            try:
                stored, revision = get_config(roots, location, service)
                if stored:
                    config=stored
                groups, names = catalog(location, service)
            except (SQLAlchemyError, ValueError):
                db.session.rollback()
                app.logger.exception("Category mapping admin unavailable")
                problem="Mapping storage or catalog unavailable. Check setup and server logs."
                ready=False
        # Keep previously selected stale labels visible and removable.
        for collection, selected in ((groups, config["groups"]),(names,config["names"])):
            present={v["key"] for v in collection}
            collection.extend({"key":v,"label":v+" (not currently listed)","total":0,"available":0}
                              for v in selected if v not in present)
        return dict(locations=locations,location=location,categories=categories,category=category,
                    service=service,groups=groups,names=names,config=config,revision=revision,
                    ready=ready,problem=problem,csrf=generate_csrf(),roots=roots)

    # RUCHIGO_INTEGRATED_CATEGORY_MAPPING_V5: keep existing category page.
    @app.context_processor
    def category_mapping_context():
        if request.endpoint != "manage_categories" or session.get("admin_logged_in") is not True:
            return {}
        if request.method != "GET" or request.args.get("mapping_open") != "1":
            return {"rg_mapping_visible": True, "rg_mapping": None}
        try:
            state = build_state(request.args)
        except ValueError as exc:
            state = {"problem":str(exc),"ready":False}
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Category mapping panel unavailable")
            state = {"problem":"Mapping storage unavailable. Check setup and server logs.","ready":False}
        return {"rg_mapping_visible":True,"rg_mapping":state}

    @app.after_request
    def category_mapping_no_store(response):
        if request.endpoint == "manage_categories" and request.args.get("mapping_open") == "1":
            response.headers["Cache-Control"]="no-store"
        return response

    def admin_page():
        if session.get("admin_logged_in") is not True:
            return redirect(url_for("admin_login"))
        if request.method == "GET":
            # Preserve old links/bookmarks, never render a second dashboard.
            return redirect(return_to_categories(request.args.get("location",""),
                            request.args.get("service","restaurant"),request.args.get("category","")))
        try:
            validate_csrf(request.form.get("csrf_token"))
        except ValidationError:
            abort(400, description="Invalid or expired form. Reload the page.")
        try:
            state=build_state(request.form)
        except ValueError as exc:
            abort(400, description=str(exc))
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Category mapping admin unavailable")
            abort(503, description="Mapping setup unavailable.")
        location,service,category=(state[x] for x in ("location","service","category"))
        groups,names,config,revision,roots,ready=(state[x] for x in
            ("groups","names","config","revision","roots","ready"))
        if not ready or not roots:
            abort(503, description="Mapping setup is unavailable.")
        try:
            candidate = make_config(request.form.get("mode"),
                                     request.form.getlist("menu_category"),request.form.getlist("item_name"))
            if not set(candidate["groups"]).issubset({v["key"] for v in groups} | set(config["groups"])):
                raise ValueError("A menu group is no longer present. Reload the page.")
            if not set(candidate["names"]).issubset({v["key"] for v in names} | set(config["names"])):
                raise ValueError("An item name is no longer present. Reload the page.")
            if request.form.get("revision","") != revision:
                abort(409, description="Mapping changed. Reload the page.")
            data = dict(config_json=json.dumps(candidate,ensure_ascii=False),revision=uuid.uuid4().hex,
                        updated_at=datetime.now(timezone.utc))
            criteria = key_filter(min(roots),location,service)
            if not revision:
                db.session.execute(insert(table).values(category_id=min(roots),location_key=normalized(location),
                                                        service=service,**data))
            else:
                result=db.session.execute(update(table).where(*criteria,table.c.revision==revision).values(**data))
                if result.rowcount != 1:
                    db.session.rollback()
                    abort(409, description="Mapping changed. Reload the page.")
            db.session.commit()
            flash("Category mapping saved. Refresh the customer app to see results.","success")
            return redirect(return_to_categories(location,service,category))
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc),"error")
            return redirect(return_to_categories(location,service,category))
        except IntegrityError:
            db.session.rollback()
            abort(409, description="Mapping changed. Reload the page.")
        except SQLAlchemyError:
            db.session.rollback()
            app.logger.exception("Category mapping save failed")
            abort(503, description="Could not save mapping.")
    app.add_url_rule("/admin/home-category-mapping","rg_category_mapping_admin",admin_page,methods=["GET","POST"])
    return get_config, predicate
