import hashlib
import hmac
import os
import secrets
from functools import lru_cache
from time import monotonic
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

import click
import requests
from flask import redirect, url_for, abort, jsonify, render_template_string, request, session
from sqlalchemy import text


def summary(rows):
    captured = rows[0]["captured_paise"]
    processed = sum(r["amount_paise"] for r in rows if r["status"] == "processed")
    return {
        "order_id": rows[0]["order_id"],
        "captured_paise": captured,
        "processed_paise": processed,
        "refund_type": ("Full refund" if processed == captured else
                        "Partial refund" if processed else "No processed refund"),
        "refunds": [{
            "amount_paise": r["amount_paise"], "status": r["status"],
            "reason": r["reason"] or "Reason not provided",
            "created_at": r["created_at"].isoformat(), "refund_id": r["refund_id"],
        } for r in rows],
    }


def register_refunds(app, db, Order, client, get_customer, admin_required):
    from models import OrderRefund

    table = OrderRefund.__table__

    def locked_order(payment_id):
        if not payment_id:
            return None
        return (Order.query.filter_by(payment_id=payment_id)
                .populate_existing().with_for_update().one_or_none())

    def save(order, payment, refund):
        if (refund["payment_id"] != order.payment_id or payment["id"] != order.payment_id
                or payment["currency"] != "INR" or refund["currency"] != "INR"
                or payment.get("order_id") != order.payment_order_id
                or not order.payment_order_id):
            raise ValueError("Gateway payment does not match the order")
        notes = refund.get("notes") or {}
        reason = notes.get("customer_reason") if isinstance(notes, dict) else None
        db.session.execute(text("""
            INSERT INTO ruchigo_order_refund
              (refund_id,order_pk,payment_id,captured_paise,amount_paise,status,reason,created_at)
            VALUES (:id,:pk,:payment,:captured,:amount,:status,:reason,:created)
            ON CONFLICT (refund_id) DO UPDATE SET
              status=EXCLUDED.status, reason=COALESCE(EXCLUDED.reason,ruchigo_order_refund.reason)
        """), dict(id=refund["id"], pk=order.id, payment=payment["id"],
                   captured=payment["amount"], amount=refund["amount"],
                   status=refund["status"], reason=str(reason)[:250] if reason else None,
                   created=datetime.fromtimestamp(refund["created_at"], timezone.utc)))

    @lru_cache(maxsize=1024)
    def lookup_refund(refund_id, payment_id, amount_paise, time_bucket):
        # The time bucket limits repeat reads in the same worker for 30 seconds.
        try:
            response = requests.get(
                f"https://api.razorpay.com/v1/refunds/{refund_id}",
                auth=tuple(client.auth), timeout=(1.5, 2.5),
            )
            response.raise_for_status()
            refund = response.json()
        except (requests.RequestException, ValueError):
            app.logger.warning("Could not refresh Razorpay refund %s", refund_id)
            return None
        if (isinstance(refund, dict) and refund.get("id") == refund_id
                and refund.get("payment_id") == payment_id and refund.get("currency") == "INR"
                and refund.get("amount") == amount_paise and refund.get("status") in ("processed", "failed")):
            return refund["status"]
        return None

    @app.get("/api/app/customer/refunds")
    def customer_refunds():
        customer = get_customer()
        if customer is None:
            return jsonify(message="Please log in to view refunds"), 401
        # Use model metadata for installations with different Order table names.
        owner = Order.customer_id == customer.id
        phone = str(customer.mobile or "").strip()
        if phone.startswith("+91"):
            phone = phone[3:]
        if len(phone) == 10 and phone.isascii() and phone.isdigit():
            owner |= Order.customer_id.is_(None) & Order.phone.in_([phone, "+91"+phone, "91"+phone])
        query = (db.select(table, Order.order_id)
                 .join_from(table, Order, table.c.order_pk == Order.id).where(owner))
        ref = request.args.get("order_id")
        if ref:
            query = query.where(Order.order_id == ref)
        query = query.order_by(table.c.created_at.desc(), table.c.refund_id)
        rows = db.session.execute(query).mappings().all()
        pending = [row for row in rows if row["status"] == "pending"]
        if pending:
            bucket = int(monotonic() // 30)
            # Rotate through large histories, with at most two gateway calls per visit.
            offset = (bucket * 2) % len(pending) if len(pending) > 2 else 0
            updates = []
            for i in range(min(len(pending), 2)):
                row = pending[(offset + i) % len(pending)]
                status = lookup_refund(row["refund_id"], row["payment_id"], row["amount_paise"], bucket)
                if status:
                    updates.append((row["refund_id"], status))
            for refund_id, status in updates:
                db.session.execute(table.update().where(
                    table.c.refund_id == refund_id, table.c.status == "pending"
                ).values(status=status))
            if updates:
                db.session.commit()
            rows = db.session.execute(query).mappings().all()
        groups = {}
        for row in rows:
            groups.setdefault((row["order_pk"], row["payment_id"]), []).append(row)
        response = jsonify(orders=[summary(items) for items in groups.values()])
        response.cache_control.no_store = True
        return response

    @app.post("/api/razorpay/refunds/webhook")
    def ruchigo_refund_webhook():
        secret = os.environ["RAZORPAY_REFUND_WEBHOOK_SECRET"]
        if not secret:
            abort(503)
        expected = hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, request.headers.get("X-Razorpay-Signature", "")):
            abort(400)
        event = request.get_json()
        if event.get("event") in ("refund.created", "refund.processed", "refund.failed"):
            entity = event["payload"]["refund"]["entity"]
            order = locked_order(entity["payment_id"])
            if order is None:
                # Request redelivery if local payment verification is still in flight.
                return jsonify(message="Payment not linked to a RucHiGo order"), 503
            # Fetch current state to handle duplicate and out-of-order deliveries.
            refund = client.refund.fetch(entity["id"])
            save(order, client.payment.fetch(order.payment_id), refund)
            db.session.commit()
        return "", 204

    @app.cli.command("sync-order-refunds")
    @click.argument("order_ref")
    def sync_order_refunds(order_ref):
        order = Order.query.filter_by(order_id=order_ref).with_for_update().one_or_none()
        if order is None or not order.payment_id:
            raise click.ClickException("Order or gateway payment ID missing")
        payment = client.payment.fetch(order.payment_id)
        offset = 0
        while True:
            response = requests.get(
                f"https://api.razorpay.com/v1/payments/{order.payment_id}/refunds",
                auth=tuple(client.auth), params={"count": 100, "skip": offset}, timeout=(5, 20),
            )
            response.raise_for_status()
            page = response.json()
            for refund in page["items"]:
                save(order, payment, refund)
            offset += len(page["items"])
            if len(page["items"]) < 100:
                break
        db.session.commit()
        click.echo(f"Synced {offset} refund(s)")

    @app.get("/admin/refunds")
    @admin_required
    def admin_refunds():
        search = request.args.get("order_id", "").strip()
        page = max(1, request.args.get("page", 1, type=int))
        query = Order.query.filter(Order.payment_status == "Paid", Order.payment_id.isnot(None),
                                   Order.payment_id != "")
        if search:
            query = query.filter(Order.order_id == search.upper())
        batch = query.order_by(Order.id.desc()).offset((page - 1) * 25).limit(26).all()
        orders = batch[:25]
        history = {}
        if orders:
            refunds = (OrderRefund.query.filter(OrderRefund.order_pk.in_([o.id for o in orders]))
                       .order_by(OrderRefund.created_at.desc()).all())
            for refund in refunds:
                history.setdefault(refund.order_pk, []).append(refund)
        return render_template_string(ADMIN_REFUNDS, orders=orders, history=history,
                                      search=search, page=page, more=len(batch) > 25)

    @app.route("/admin/order-refunds/<order_ref>", methods=["GET", "POST"])
    @admin_required
    def admin_order_refund(order_ref):
        order = Order.query.filter_by(order_id=order_ref).with_for_update().one_or_none()
        if order is None or not order.payment_id:
            abort(404)
        token = session.setdefault("refund_csrf", secrets.token_urlsafe(32))
        if request.method == "GET":
            return render_template_string(FORM, order=order, token=token, key=str(uuid4()))
        if not secrets.compare_digest(token, request.form.get("refund_csrf", "")):
            abort(403)
        reason = request.form.get("reason", "").strip()
        try:
            key = str(UUID(request.form["request_key"]))
            value = Decimal(request.form["amount"]) * 100
            if not value.is_finite() or value != value.to_integral_value() or not 0 < value < 10**13:
                raise ValueError
            amount = int(value)
        except (KeyError, ValueError, InvalidOperation):
            abort(400, "Enter a positive rupee amount with at most two decimal places")
        if not 1 <= len(reason) <= 250:
            abort(400, "Enter a customer-facing reason (up to 250 characters)")
        payment = client.payment.fetch(order.payment_id)
        if (not order.payment_order_id or payment.get("order_id") != order.payment_order_id
                or payment.get("currency") != "INR" or payment.get("status") not in ("captured","refunded")
                or amount > payment["amount"]):
            abort(409, "Payment is not eligible for this refund")
        # Razorpay enforces the remaining refundable balance, including concurrent dashboard refunds.
        try:
            result = requests.post(
                f"https://api.razorpay.com/v1/payments/{order.payment_id}/refund",
                auth=tuple(client.auth), timeout=(5, 20),
                headers={"X-Refund-Idempotency": key},
                json={"amount": amount, "speed": "normal", "notes": {"customer_reason": reason}},
            )
        except requests.RequestException:
            abort(503, "Result unknown. Retry the same submitted form, retaining its request key.")
        if not result.ok:
            try:
                body = result.json()
            except ValueError:
                body = {}
            error = body.get("error") if isinstance(body, dict) else None
            error = error if isinstance(error, dict) else {}
            code = str(error.get("code") or "No error code")[:100]
            description = str(error.get("description") or "No error description supplied.")[:600]
            app.logger.warning("Refund request for %s: Razorpay HTTP %s (%s)",
                               order.order_id, result.status_code, code)
            status = result.status_code if result.status_code in (400, 409, 422, 429) else 502
            return render_template_string(
                REFUND_ERROR, order=order, gateway_status=result.status_code,
                code=code, description=description,
            ), status
        refund = client.refund.fetch(result.json()["id"])
        save(order, payment, refund)
        db.session.commit()
        if request.form.get("return_to") == "refund_history" or request.accept_mimetypes.best == "text/html":
            return redirect(url_for("admin_refunds", order_id=order.order_id), code=303)
        return jsonify(refund_id=refund["id"], amount_paise=refund["amount"], status=refund["status"])

    return ruchigo_refund_webhook


FORM = """
<!doctype html><html lang="en"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Issue refund</title><main style="max-width:36rem;margin:3rem auto;font:1rem system-ui">
<a href="{{ url_for('admin_refunds') }}">← Refunds</a><h1>Issue refund</h1><p>Order {{ order.order_id }}</p>
<form method="post">
<input type="hidden" name="return_to" value="refund_history">
{% if csrf_token is defined %}<input type="hidden" name="csrf_token" value="{{ csrf_token() }}">{% endif %}
<input type="hidden" name="refund_csrf" value="{{ token }}">
<input type="hidden" name="request_key" value="{{ key }}">
<p><label>Refund amount (₹) <input required type="number" step=".01" min=".01" name="amount"></label></p>
<p><label>Reason shown to customer<br><textarea required maxlength="250" name="reason"></textarea></label></p>
<button type="submit">Issue refund to original payment method</button>
</form></main></html>
"""

ADMIN_REFUNDS = """
<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Refunds · RucHiGo Admin</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f2f6f6;color:#143444;font:16px/1.5 system-ui,sans-serif}
main{max-width:850px;margin:auto;padding:22px 14px}header{background:#143d48;color:white;padding:20px;border-radius:16px}
h1,h2,p{margin:0}h2{font-size:18px}form,article{margin-top:14px;padding:16px;background:white;border:1px solid #d7e3e3;border-radius:14px}
input,button,.action{font:inherit;padding:8px 12px;border-radius:8px}input{border:1px solid #84989d;max-width:100%}
button,.action{background:#126453;color:white;border:0;cursor:pointer;text-decoration:none}
.line,nav{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px}
a{color:#175b64}ul{padding-left:20px}li{overflow-wrap:anywhere}nav{margin:16px 0}
</style><main><header><h1>Refunds</h1><p>RucHiGo Admin</p></header>
<form method="get"><label>Order ID <input name="order_id" value="{{ search }}" placeholder="ORD-…" maxlength="80"></label>
<button>Search</button> {% if search %}<a href="{{ url_for('admin_refunds') }}">Clear</a>{% endif %}</form>
{% for order in orders %}
<article><div class="line"><div><h2>{{ order.order_id }}</h2>
<p>Order total ₹{{ '%.2f'|format(order.final_total or 0) }} · {{ order.status }}</p></div>
<a class="action" href="{{ url_for('admin_order_refund',order_ref=order.order_id) }}">Open refund form</a></div>
{% set records = history.get(order.id, []) %}
{% if records %}<ul>{% for refund in records %}
<li><strong>₹{{ '%d.%02d'|format(refund.amount_paise // 100,refund.amount_paise % 100) }}</strong> · {{ refund.status|capitalize }} · {{ refund.reason or 'Reason not provided' }}
<br><small>{{ refund.refund_id }} · {{ refund.created_at.strftime('%Y-%m-%d') }}</small></li>
{% endfor %}</ul>{% else %}<p>No refunds recorded.</p>{% endif %}</article>
{% else %}<article>No matching paid orders.</article>{% endfor %}
<nav>{% if page > 1 %}<a href="{{ url_for('admin_refunds',order_id=search,page=page-1) }}">Previous</a>{% endif %}
{% if more %}<a href="{{ url_for('admin_refunds',order_id=search,page=page+1) }}">Next</a>{% endif %}</nav>
</main></html>
"""
REFUND_ERROR = """
<!doctype html><html lang="en"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Refund request · RucHiGo Admin</title>
<main style="max-width:40rem;margin:3rem auto;padding:1rem;font:1rem/1.5 system-ui">
<h1>Refund request needs review</h1><p>Order {{ order.order_id }}</p>
<p>Razorpay HTTP {{ gateway_status }} · {{ code }}</p><p>{{ description }}</p>
<p>Check this payment in the Razorpay Dashboard before submitting another refund.</p>
<a href="{{ url_for('admin_refunds', order_id=order.order_id) }}">View locally recorded refunds</a>
</main></html>
"""

