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
from flask import redirect, url_for, abort, jsonify, render_template, request, session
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
              status = CASE
                  WHEN ruchigo_order_refund.status = 'processed'
                  THEN 'processed'
                  ELSE EXCLUDED.status
              END,
              reason = COALESCE(EXCLUDED.reason, ruchigo_order_refund.reason)
        """), dict(id=refund["id"], pk=order.id, payment=payment["id"],
                   captured=payment["amount"], amount=refund["amount"],
                   status=refund["status"], reason=str(reason)[:250] if reason else None,
                   created=datetime.fromtimestamp(refund["created_at"], timezone.utc)))

    def preview_wallet_restoration(order):
        # Rollback-only until live redemption and refund policies are approved.
        if not order.wallet_reservation_id:
            return 0
        from wallet_refund_reconciliation import reconcile_processed_refunds
        with db.session.begin_nested() as tx:
            amount = reconcile_processed_refunds(order.id)
            tx.rollback()
        app.logger.info("Wallet restoration preview order=%s paise=%s", order.id, amount)
        return amount

    def restore_confirmed_wallet(order):
        # Gateway records are committed first; recovery worker can retry safely.
        if not order.wallet_reservation_id:
            return 0
        if os.environ.get("RUCHIGO_LIFECYCLE_COMMIT") != "1":
            return 0
        from wallet_refund_reconciliation import reconcile_processed_refunds
        try:
            amount = reconcile_processed_refunds(order.id)
            db.session.commit()
            return amount
        except Exception:
            db.session.rollback()
            app.logger.exception("Wallet restoration requires review; order=%s", order.id)
            return 0

    @app.cli.command("preview-wallet-refund")
    @click.argument("order_ref")
    def preview_wallet_refund(order_ref):
        try:
            order = Order.query.filter_by(order_id=order_ref).with_for_update().one_or_none()
            if order is None:
                raise click.ClickException("Order not found")
            amount = preview_wallet_restoration(order)
            click.echo(f"Wallet restoration preview: {amount} paise; no credits committed")
        finally:
            db.session.rollback()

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
                from late_payment_refunds import eligible, save_refund
                late = Order.query.filter_by(payment_review_payment_id=entity["payment_id"]).populate_existing().with_for_update().one_or_none()
                if late is not None and eligible(late):
                    save_refund(late, client.payment.fetch(entity["payment_id"]), client.refund.fetch(entity["id"]))
                    db.session.commit()
                    return "", 204
                # Request redelivery if local payment verification is still in flight.
                return jsonify(message="Payment not linked to a RucHiGo order"), 503
            # Fetch current state to handle duplicate and out-of-order deliveries.
            refund = client.refund.fetch(entity["id"])
            save(order, client.payment.fetch(order.payment_id), refund)
            db.session.commit()
            restore_confirmed_wallet(order)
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
        restore_confirmed_wallet(order)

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
        return render_template("refunds/admin_refunds.html", orders=orders, history=history,
                                      search=search, page=page, more=len(batch) > 25)

    @app.route("/admin/order-refunds/<order_ref>", methods=["GET", "POST"])
    @admin_required
    def admin_order_refund(order_ref):
        order = Order.query.filter_by(order_id=order_ref).with_for_update().one_or_none()
        if order is None or not order.payment_id:
            abort(404)
        token = session.setdefault("refund_csrf", secrets.token_urlsafe(32))
        if request.method == "GET":
            from wallet_checkout import paise
            from rewards_models import WalletTransaction
            cash = paise(order.final_total)
            wallet = int(order.wallet_discount_paise or 0)
            refunds = (OrderRefund.query.filter_by(order_pk=order.id, payment_id=order.payment_id)
                       .order_by(OrderRefund.created_at.desc()).all())
            processed = sum(r.amount_paise for r in refunds if r.status == "processed")
            pending = sum(r.amount_paise for r in refunds if r.status == "pending")
            restored = 0
            if order.wallet_reservation_id:
                restored = sum(t.amount_paise for t in WalletTransaction.query.filter(
                    WalletTransaction.customer_id == order.customer_id,
                    WalletTransaction.kind == "restoration",
                    WalletTransaction.reference.startswith(f"walletrestore:{order.wallet_reservation_id}:")
                ).all())
            remaining = max(0, cash - processed - pending)
            warning = ""
            try:
                payment = client.payment.fetch(order.payment_id)
                if (payment.get("id") != order.payment_id or not order.payment_order_id
                        or payment.get("order_id") != order.payment_order_id
                        or payment.get("currency") != "INR"
                        or payment.get("status") not in ("captured", "refunded")
                        or int(payment["amount"]) != cash):
                    raise ValueError("Payment mismatch")
                gateway_refunded = int(payment.get("amount_refunded") or 0)
                remaining = min(remaining, max(0, cash - gateway_refunded))
                if gateway_refunded > processed + pending:
                    warning = "Gateway has additional refunds. Synchronize refund history before continuing."
            except Exception:
                app.logger.exception("Refund page payment verification failed; order=%s", order.id)
                warning = "Unable to verify gateway payment. Refund submission is disabled."
            if processed + pending > cash or restored > wallet or restored < 0:
                warning = "Refund ledger mismatch. Manual review required."
            if wallet and (not order.wallet_reservation_id or os.environ.get("RUCHIGO_LIFECYCLE_COMMIT") != "1"
                           or order.payment_type != "Online" or not order.payment_verified
                           or order.payment_status != "Paid" or order.payment_review_required):
                warning = "Wallet payment requires review before refunding."
            if warning:
                remaining = 0
            stats = dict(cash=cash, wallet=wallet, processed=processed, pending=pending,
                         restored=restored, remaining=remaining, wallet_remaining=max(0, wallet-restored),
                         complete=(cash > 0 and processed == cash and pending == 0 and restored == wallet),
                         warning=warning)
            return render_template("refunds/refund_form.html", order=order, token=token,
                                   key=str(uuid4()), stats=stats, refunds=refunds)
        if not secrets.compare_digest(token, request.form.get("refund_csrf", "")):
            abort(403)
        wallet_funded = bool(order.wallet_reservation_id or order.wallet_discount_paise)
        if wallet_funded:
            from wallet_order_payment import _reservation
            from wallet_checkout import paise
            if os.environ.get("RUCHIGO_LIFECYCLE_COMMIT") != "1":
                abort(409, "Wallet reconciliation is disabled")
            try:
                row = _reservation(order)
                if (row.status != "captured" or order.payment_type != "Online"
                        or not order.payment_verified or order.payment_status != "Paid"
                        or order.payment_review_required
                        or paise(order.final_total) != paise(order.get_final_total())):
                    raise ValueError("Invalid wallet payment")
            except ValueError:
                abort(409, "Wallet payment requires review")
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
        local_reserved = sum(r.amount_paise for r in OrderRefund.query.filter_by(
            order_pk=order.id, payment_id=order.payment_id).all()
            if r.status in ("processed", "pending"))
        if amount > payment["amount"] - max(local_reserved, int(payment.get("amount_refunded") or 0)):
            abort(409, "Amount exceeds remaining online payment; synchronize refunds before retrying")
        if wallet_funded:
            if payment.get("id") != order.payment_id or payment.get("amount") != paise(order.final_total):
                abort(409, "Captured amount does not match wallet-adjusted payable")

            try:
                preview_wallet_restoration(order)
            except ValueError:
                abort(409, "Existing wallet refund ledger requires review")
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
            return render_template(
                "refunds/refund_error.html", order=order, gateway_status=result.status_code,
                code=code, description=description,
            ), status
        refund = client.refund.fetch(result.json()["id"])
        save(order, payment, refund)
        db.session.commit()
        restore_confirmed_wallet(order)
        if request.form.get("return_to") == "refund_history" or request.accept_mimetypes.best == "text/html":
            return redirect(url_for("admin_refunds", order_id=order.order_id), code=303)
        return jsonify(refund_id=refund["id"], amount_paise=refund["amount"], status=refund["status"])

    return ruchigo_refund_webhook




