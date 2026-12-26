if __name__ == "__main__":
    from gevent import monkey
    monkey.patch_all()

import os
import time
from datetime import datetime, timedelta
from sqlalchemy import text, or_, func
from firebase_admin import messaging
from extensions import db
from customer_engagement_models import (
    EngagementPreference as Pref,
    EngagementDevice as Device,
    EngagementMessage as Message,
    EngagementSettings as Settings,
)
from models import Order
from customer_engagement_rules import enqueue_rules
from customer_engagement_smart import still_valid

_last_rule_minute = None


def suppression_reason(manual, active, previous, now):
    if manual:
        return None
    if active:
        return 'active order'
    if len(previous) >= 3:
        return 'daily limit'
    if any(t >= now - timedelta(hours=4) for t in previous):
        return 'four-hour gap'
    return None


def cycle():
    global _last_rule_minute
    if os.getenv('RUCHIGO_ENGAGEMENT_ENABLED') != '1':
        return

    now = datetime.utcnow()
    ist = now + timedelta(hours=5, minutes=30)
    live_mode = os.getenv('RUCHIGO_ENGAGEMENT_LIVE') == '1'
    allowed = None if live_mode else [
        int(x.strip()) for x in os.getenv('RUCHIGO_ENGAGEMENT_TEST_IDS', '').split(',')
        if x.strip().isdigit()
    ]
    if allowed == []:
        return
    test_mode = (
        os.getenv('RUCHIGO_ENGAGEMENT_TEST_MODE') == '1'
        and os.getenv('RUCHIGO_ENGAGEMENT_LIVE') == '0'
        and allowed == [34]
        and db.engine.url.host in ('localhost', '127.0.0.1')
        and db.engine.url.database == 'ruchigo_concurrency_test'
    )

    automatic_hours = test_mode or 7 <= ist.hour < 22

    if not db.session.execute(text('SELECT pg_try_advisory_xact_lock(78123901)')).scalar():
        db.session.rollback()
        return
    settings = db.session.get(Settings, 1)
    if not settings or settings.paused:
        db.session.rollback()
        return

    stale = Message.query.filter(Message.platform=='android', Message.state=='sending', Message.sent_at < now-timedelta(minutes=15))
    if allowed is not None:
        stale=stale.filter(Message.customer_id.in_(allowed))
    stale.update({Message.state: 'uncertain'}, synchronize_session=False)

    minute = now.replace(second=0, microsecond=0)
    if automatic_hours and _last_rule_minute != minute:
        enqueue_rules(settings, now, allowed)
        db.session.commit()
        _last_rule_minute = minute
        if not db.session.execute(text('SELECT pg_try_advisory_xact_lock(78123901)')).scalar():
            db.session.rollback()
            return
        settings = db.session.get(Settings, 1)
        if not settings or settings.paused:
            db.session.rollback()
            return

    # RUCHIGO_BROWSER_DEVICE_DISPATCH_V1
    web_enabled = os.getenv('CUSTOMER_WEB_ENABLE_PUSH', '').strip().lower() in ('1','true','yes','on')
    queued_platforms = ['android', 'both', 'web'] if web_enabled else ['android', 'both']
    q = Message.query.filter_by(state='queued').filter(Message.platform.in_(queued_platforms)).filter(
        or_(Message.scheduled_at.is_(None), Message.scheduled_at <= now)
    )
    if allowed is not None:
        q = q.filter(Message.customer_id.in_(allowed))
    if not automatic_hours:
        q = q.filter(Message.key.like('manual:%'))
    m = q.order_by(Message.id).with_for_update(skip_locked=True).first()
    if not m:
        db.session.commit()
        return

    p = db.session.get(Pref, m.customer_id)
    manual = m.key.startswith("manual:")
    if not p or not p.opted_in or (m.scheduled_at or m.created_at) < now - timedelta(days=1):
        m.state = 'skipped'
        print(f'[ENGAGEMENT] Notification {m.id} skipped: consent or expiry', flush=True)
        db.session.commit()
        return
    if not still_valid(m,p,settings,now):
        m.state = "skipped"
        db.session.commit()
        return
    active = Order.query.filter(
        Order.customer_id == m.customer_id,
        Order.status.in_(['Pending Payment', 'Pending', 'Placed', 'Accepted', 'Preparing', 'Ready', 'Out for Delivery', 'Started'])
    ).first()
    previous = Message.query.filter(
        Message.customer_id == m.customer_id,
        ~Message.key.like("manual:%"),
        Message.state.in_(['accepted', 'inbox_only', 'uncertain', 'sending']),
        func.coalesce(Message.sent_at, Message.created_at) >= now - timedelta(days=1)
    ).all()
    reason = suppression_reason(manual, bool(active), [x.sent_at or x.created_at for x in previous], now)
    if reason:
        if reason == 'four-hour gap' and m.platform == 'android' and m.key.split(':',1)[0] in ('abandoned','offers','wallet-expiry','inactive','nearby'):
            m.scheduled_at=max(x.sent_at or x.created_at for x in previous)+timedelta(hours=4)
            db.session.commit()
            return
        m.state = 'skipped'
        print(f'[ENGAGEMENT] Notification {m.id} skipped: {reason}', flush=True)
        db.session.commit()
        return

    q = Device.query.filter_by(customer_id=m.customer_id).filter(Device.platform.in_(['android','web'] if web_enabled else ['android']), Device.updated_at >= now - timedelta(days=30))
    if m.platform != 'both':
        q = q.filter_by(platform=m.platform)
    d = q.order_by(Device.updated_at.desc()).first()
    if not d:
        m.state = 'inbox_only'
        m.sent_at = now
        print(f'[ENGAGEMENT] Notification {m.id}: no eligible device', flush=True)
        db.session.commit()
        return

    # Persist the claim before sending; unknown outcomes are not blindly retried.
    mid, customer_id = m.id, m.customer_id
    token, platform, title, body = d.token, d.platform, m.title, m.body
    m.state = 'sending'
    m.sent_at = now
    db.session.commit()
    try:
        data = {'type': 'customer_engagement', 'notification_id': str(mid), 'title': title, 'body': body, 'url': '/notifications'}
        kwargs = dict(token=token, data=data)
        if platform == 'android':
            kwargs['notification'] = messaging.Notification(title=title, body=body)
            kwargs['android'] = messaging.AndroidConfig(ttl=timedelta(hours=1))
        else:
            kwargs['webpush'] = messaging.WebpushConfig(headers={'TTL': '3600'})
        messaging.send(messaging.Message(**kwargs))
        state = 'accepted'
        print(f'[ENGAGEMENT] Notification {mid} accepted by Firebase | Platform: {platform}', flush=True)
    except messaging.UnregisteredError:
        Device.query.filter_by(token=token, customer_id=customer_id).delete()
        state = 'inbox_only'
        print(f'[ENGAGEMENT] Notification {mid}: unregistered device', flush=True)
    except Exception as exc:
        state = 'uncertain'
        print(f'[ENGAGEMENT] Notification {mid} failed | Error: {type(exc).__name__}', flush=True)
    db.session.get(Message, mid).state = state
    db.session.commit()


if __name__ == '__main__':
    from app import app
    with app.app_context():
        print('[ENGAGEMENT] Worker started | interval=5s', flush=True)
        while True:
            try:
                cycle()
            except Exception:
                db.session.rollback()
                app.logger.exception('Engagement cycle failed')
            finally:
                db.session.remove()
            time.sleep(5)
