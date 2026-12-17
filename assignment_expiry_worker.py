"""Dedicated Railway delivery worker; run one replica outside Gunicorn."""
import logging
import time
from app import app
from models import db
from dispatch_service import cleanup_all_expired_assignments, dispatch_waiting_orders

INTERVAL_SECONDS = 5
BATCH_LIMIT = 50
logger = logging.getLogger('delivery_worker')


def run_cycle():
    with app.app_context():
        try:
            released = cleanup_all_expired_assignments()
            db.session.rollback()
            from rider_route_sequence import reconcile_routes
            reconcile_routes()
            assigned = dispatch_waiting_orders(limit=BATCH_LIMIT)
            if released or assigned:
                logger.info('Delivery cycle: released=%s assigned=%s', released, assigned)
        except Exception:
            db.session.rollback()
            logger.exception('Delivery worker cycle failed')
        finally:
            db.session.remove()


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logger.info('Delivery worker started; interval=%ss batch=%s rotating_queue=True', INTERVAL_SECONDS, BATCH_LIMIT)
    try:
        while True:
            run_cycle()
            time.sleep(INTERVAL_SECONDS)
    except KeyboardInterrupt:
        logger.info('Delivery worker stopped')


if __name__ == '__main__':
    main()
