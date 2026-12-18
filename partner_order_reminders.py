"""Durable, PostgreSQL-backed reminders for orders awaiting restaurant action."""
import os
import time
from datetime import datetime, timedelta, timezone

import click
from flask import current_app
from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert

from extensions import db
from models import Order, Restaurant


class PartnerOrderReminder(db.Model):
    __tablename__ = "partner_order_reminder"
    order_id = db.Column(db.Integer, db.ForeignKey("order.id", ondelete="CASCADE"),
                         primary_key=True)
    last_attempt_at = db.Column(db.DateTime, nullable=False)


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def configuration():
    # Seconds take priority over the legacy minutes setting.
    configured_seconds = os.getenv("PARTNER_REMINDER_SECONDS")
    legacy_minutes = os.getenv("PARTNER_REMINDER_MINUTES")
    if configured_seconds is not None:
        seconds = int(configured_seconds)
    elif legacy_minutes is not None:
        seconds = int(legacy_minutes) * 60
    else:
        seconds = 30
    max_age = int(os.getenv("PARTNER_REMINDER_MAX_AGE_MINUTES", "60"))
    if not 30 <= seconds <= 300 or not 1 <= max_age <= 1440 or max_age * 60 < seconds:
        raise ValueError("Choose 30–300 reminder seconds and a maximum age of 1–1440 minutes, at least as long as the interval.")
    return seconds, max_age


def status_key(value):
    return str(value or "").strip().lower()


def eligible_since(order):
    if status_key(order.status) not in {"pending", "placed", "new"}:
        return None
    if order.restaurant_accepted_at or order.payment_review_required:
        return None
    if status_key(order.payment_status) in {"refunded", "failed"} or status_key(order.refund_status) in {"refunded", "processing"}:
        return None
    payment_type = status_key(order.payment_type)
    if payment_type in {"cod", "cash", "cash on delivery"}:
        return order.created_at
    if payment_type == "online" and status_key(order.payment_status) in {"paid", "captured", "success"}:
        return order.payment_time or order.created_at
    return None


def run_reminders_once():
    from restaurant_partner_api import send_restaurant_partner_new_order_notification

    seconds, max_age = configuration()
    now = utc_now()
    cutoff = now - timedelta(minutes=max_age)
    due = now - timedelta(seconds=seconds)
    ids = [r[0] for r in db.session.query(Order.id).filter(
        func.lower(func.trim(Order.status)).in_(("pending", "placed", "new")),
        Order.restaurant_accepted_at.is_(None),
        or_(Order.created_at >= cutoff, Order.payment_time >= cutoff),
    ).all()]
    sent = 0
    for order_id in ids:
        try:
            order = db.session.get(Order, order_id)
            since = eligible_since(order) if order else None
            if not since or not cutoff <= since <= due:
                continue
            restaurant = db.session.get(Restaurant, order.restaurant_id)
            if not restaurant or status_key(restaurant.status) in {"suspended", "inactive", "disabled"}:
                continue

            # Atomic claim protects against multiple worker processes, restarts
            # and duplicate reminders. An attempted send consumes one interval;
            # the next interval can retry even if push delivery failed.
            stmt = insert(PartnerOrderReminder).values(
                order_id=order_id, last_attempt_at=now
            ).on_conflict_do_update(
                index_elements=[PartnerOrderReminder.order_id],
                set_={"last_attempt_at": now},
                where=PartnerOrderReminder.last_attempt_at <= due,
            ).returning(PartnerOrderReminder.order_id)
            claimed = db.session.execute(stmt).scalar_one_or_none()
            db.session.commit()
            if claimed is None:
                continue

            # Re-read current status after claiming. Never send future reminders
            # for accepted, preparing, cancelled or delivered orders.
            db.session.expire_all()
            order = db.session.get(Order, order_id)
            since = eligible_since(order) if order else None
            if not since or not cutoff <= since <= due:
                continue
            sent += send_restaurant_partner_new_order_notification(
                order.restaurant_id, order, reminder=True,
                reminder_seconds=seconds,
            )
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Partner reminder failed for order %s", order_id)
    db.session.remove()
    return sent


def register_partner_reminder_cli(app):
    if "partner-order-reminders" in app.cli.commands:
        return

    @app.cli.command("partner-order-reminders")
    @click.option("--loop", is_flag=True, help="Run continuously as a separate worker.")
    def command(loop):
        """Run the restaurant order reminder worker."""
        seconds, max_age = configuration()
        click.echo(f"Partner reminder worker: every {seconds} seconds, maximum order age {max_age} minutes")
        while True:
            try:
                sent = run_reminders_once()
                if sent:
                    click.echo(f"Partner reminder pushes delivered to {sent} device(s)")
            except Exception:
                db.session.rollback()
                db.session.remove()
                current_app.logger.exception("Partner reminder scan failed")
                if not loop:
                    raise
            if not loop:
                break
            time.sleep(5)
