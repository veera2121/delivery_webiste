"""Admin-only live diagnostics, no new DB tables or provider test calls."""
import os
import time
from datetime import datetime, timedelta, timezone
from threading import RLock
from flask import Blueprint, g, jsonify, redirect, render_template, request, session, url_for
from flask_wtf.csrf import validate_csrf
from wtforms.validators import ValidationError
from server_monitor_service import (
    Collector, KNOWN_INTEGRATIONS, dashboard_data, route_key, wrap_integration
)

bp = Blueprint("ruchigo_monitor", __name__)

def _authorized():
    # Same super-admin login verified in the current RucHiGo app.py.
    return bool(session.get("admin_logged_in"))

def _private(response):
    response.headers["Cache-Control"] = "no-store, private, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Vary"] = "Cookie"
    return response

@bp.after_request
def _headers(response):
    return _private(response)

def _collector():
    from flask import current_app
    return current_app.extensions["ruchigo_server_monitor"]()

@bp.get("/admin/server-monitor")
def page():
    if not _authorized():
        return redirect(url_for("admin_login"))
    return render_template("admin_server_monitor.html")

@bp.get("/admin/server-monitor/data")
def data():
    if not _authorized():
        return jsonify(success=False, message="Admin login required"), 401
    collector = _collector()
    try:
        return jsonify(success=True, **dashboard_data(collector))
    except Exception:
        # Do not leak stack traces, credentials, DB errors, or filesystem paths.
        return jsonify(success=False, message="Monitoring snapshot unavailable"), 503

def probe_database(collector):
    """Explicit admin-triggered read-only checks; NOT executed on each poll."""
    from sqlalchemy import text
    now = time.time()
    with collector.lock:
        if collector.probe_busy:
            return {"state": "running", "time": now}
        if collector.probe and now - collector.probe["time"] < 60:
            return collector.probe
        collector.probe_busy = True
    result = {"state": "unavailable", "time": now, "detail": "Database probe unavailable", "operations": {}}
    started = time.perf_counter()
    try:
        engine = collector.db.engine
        if engine.dialect.name != "postgresql":
            result["detail"] = "Operational query checks require PostgreSQL"
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
                result["state"] = "connected"
            return result
        with engine.connect() as connection:
            tx = connection.begin()
            try:
                connection.execute(text("SET TRANSACTION READ ONLY"))
                connection.execute(text("SET LOCAL statement_timeout = '1500ms'"))
                connection.execute(text("SELECT 1"))
                result.update(state="connected", detail="Read-only SELECT succeeded",
                              connect_check_ms=round((time.perf_counter()-started)*1000,1))
                current = datetime.now(timezone.utc).replace(tzinfo=None)
                params = {"now": current, "day": current-timedelta(hours=24),
                          "two_hours": current-timedelta(hours=2),
                          "five_min": current-timedelta(minutes=5)}
                queries = {
                    "database": """SELECT
                        (SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()) AS current_database_connections,
                        current_setting('max_connections')::integer AS server_max_connections,
                        pg_database_size(current_database()) AS database_size_bytes""",
                    "orders": """SELECT
                        count(*) FILTER (WHERE created_at >= :day) AS orders_last_24h,
                        count(*) FILTER (WHERE status IN ('Pending Payment','Pending','Placed','Confirmed','Accepted','Preparing','Ready','Assignment Pending','Assigned','Out for Delivery','Picked Up','Started','Delivery Started')) AS active_orders,
                        count(*) FILTER (WHERE status IN ('Pending Payment','Pending','Placed','Confirmed','Accepted','Preparing','Ready','Assignment Pending','Assigned','Out for Delivery','Picked Up','Started','Delivery Started') AND created_at < :two_hours) AS active_older_than_2h,
                        count(*) FILTER (WHERE created_at >= :day AND lower(payment_type) = 'online' AND lower(payment_status) = 'failed') AS online_payment_failed_24h,
                        count(*) FILTER (WHERE created_at >= :day AND payment_review_required IS TRUE) AS payment_review_24h
                        FROM "order" """,
                    "riders": """SELECT count(*) FILTER (WHERE is_active IS TRUE AND is_online IS TRUE) AS flagged_online,
                        count(*) FILTER (WHERE is_active IS TRUE AND is_online IS TRUE AND last_seen >= :five_min) AS heartbeat_within_5min
                        FROM delivery_person""",
                    "customer_activity": """SELECT count(DISTINCT user_id) FILTER (WHERE last_active >= :five_min) AS customers_with_recent_token_activity FROM fcm_token""",
                    "assignments": """SELECT count(*) AS attempts_24h,
                        count(*) FILTER (WHERE status='Expired') AS expired_24h,
                        count(*) FILTER (WHERE status='Rejected') AS rejected_24h,
                        count(*) FILTER (WHERE status='Pending') AS pending_24h
                        FROM delivery_assignment_attempts WHERE assigned_at >= :day""",
                }
                for name, sql in queries.items():
                    try:
                        # A missing column/table must not break other diagnostics.
                        with connection.begin_nested():
                            row = connection.execute(text(sql), params).mappings().one()
                            result["operations"][name] = {k: int(v) for k,v in row.items()}
                    except Exception:
                        result["operations"][name] = None
            finally:
                tx.rollback()
    except Exception:
        result.update(state="unavailable", detail="Database connection or read-only probe failed")
    finally:
        result["time"] = time.time()
        result["duration_ms"] = round((time.perf_counter()-started)*1000,1)
        with collector.lock:
            collector.probe = result
            collector.probe_busy = False
    return result

@bp.post("/admin/server-monitor/database")
def database():
    if not _authorized():
        return jsonify(success=False, message="Admin login required"), 401
    # RucHiGo's existing global CSRF config may be disabled. Validate this
    # admin action independently even if the application-wide check is off.
    try:
        validate_csrf(request.headers.get("X-CSRFToken"))
    except ValidationError:
        return jsonify(success=False, message="Refresh the admin page and try again"), 400
    collector = _collector()
    probe = probe_database(collector)
    collector.flush(force=True)
    return jsonify(success=True, probe=probe)

def register_server_monitor(app, db, namespace):
    """Register once; lazy per-process collector. Existing routes untouched."""
    if "ruchigo_server_monitor" in app.extensions:
        return
    state = [None]
    guard = RLock()
    wrapped_names = []
    sql_observed = [False]

    def get_collector():
        if state[0] is None or state[0].pid != os.getpid():
            with guard:
                if state[0] is None or state[0].pid != os.getpid():
                    worker = Collector(app, db)
                    worker.db_hooked = sql_observed[0]
                    worker.wrapped = list(wrapped_names)
                    state[0] = worker
        return state[0]

    def before():
        try:
            rule = request.url_rule.rule if request.url_rule else None
            if (rule and (rule.startswith("/static") or rule.startswith("/admin/server-monitor"))) or request.path.startswith("/static/"):
                # Don't count static/image traffic or monitoring polls as business requests.
                if rule and rule.startswith("/admin/server-monitor"):
                    get_collector().ensure_sampler()
                return
            c = get_collector()
            c.ensure_sampler()
            service = request.args.get("service", "restaurant") if rule == "/api/app/home" else None
            key = route_key(request.method, rule, service)
            g._ruchigo_monitor_request = (c, key, c.begin())
        except Exception:
            pass

    def after(response):
        try:
            if getattr(g, "_ruchigo_monitor_request", None):
                g._ruchigo_monitor_status = response.status_code
        except Exception:
            pass
        return response

    def teardown(error):
        try:
            record = getattr(g, "_ruchigo_monitor_request", None)
            if record:
                del g._ruchigo_monitor_request
                c, key, started = record
                status = getattr(g, "_ruchigo_monitor_status", 500)
                c.finish(key, started, status)
        except Exception:
            pass

    # Use the existing application lifecycle. Register timing at the beginning
    # of before_request to include earlier auth/location checks and short-circuits.
    app.before_request(before)
    hooks = app.before_request_funcs[None]
    hooks.insert(0, hooks.pop())
    app.after_request(after)
    app.teardown_request(teardown)
    app.register_blueprint(bp)
    app.extensions["ruchigo_server_monitor"] = get_collector

    # SQLAlchemy cursor events count executed statements only; never copy SQL,
    # bind parameters, error strings, or customer data.
    try:
        from sqlalchemy import event
        with app.app_context():
            engine = db.engine
        def sql_before(conn, cursor, statement, parameters, context, executemany):
            try:
                from flask import has_request_context
                if has_request_context() and request.blueprint == "ruchigo_monitor":
                    return
                context._ruchigo_query_start = time.perf_counter()
            except Exception: pass
        def sql_finish(ctx, failed):
            try:
                started = getattr(ctx, "_ruchigo_query_start", None)
                if started is not None:
                    ctx._ruchigo_query_start = None
                    get_collector().sql((time.perf_counter() - started) * 1000, failed)
            except Exception: pass
        def sql_after(conn, cursor, statement, parameters, context, executemany):
            sql_finish(context, False)
        def sql_error(exception_context):
            sql_finish(exception_context.execution_context, True)
        event.listen(engine, "before_cursor_execute", sql_before)
        event.listen(engine, "after_cursor_execute", sql_after)
        event.listen(engine, "handle_error", sql_error)
        sql_observed[0] = True
    except Exception:
        # Mark unobserved capability without interrupting normal transactions.
        sql_observed[0] = False

    # Conservative allowlist of helpers verified in RucHiGo's source. No global
    # Requests/Firebase/SQL monkeypatch, no outbound probes, no new API charges.
    for name, (label, mode) in KNOWN_INTEGRATIONS.items():
        fn = namespace.get(name)
        if callable(fn):
            namespace[name] = wrap_integration(fn, label, mode, get_collector)
            wrapped_names.append(label)
    return get_collector
