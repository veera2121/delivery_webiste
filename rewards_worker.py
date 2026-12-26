"""Run separately from web service. Defaults to rollback-only."""
import argparse
import logging
import time
from app import app
from extensions import db
from rewards_lifecycle import run_batch

def main():
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    p=argparse.ArgumentParser()
    p.add_argument('--once',action='store_true')
    p.add_argument('--commit',action='store_true')
    args=p.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    cursor={}
    retry_delay = 30
    while True:
        try:
            with app.app_context():
                try:
                    cursor=run_batch(cursor,commit=args.commit)
                    logging.info('Lifecycle cycle complete; commit=%s',args.commit)
                finally:
                    db.session.remove()
        except PoolTimeout:
            # A pool timeout is transient, not an instruction to bypass
            # payment checks or commit/replay an uncertain transaction.
            # Ordinary lifecycle processing resumes after bounded backoff.
            logging.exception('Rewards database pool timeout; retry in %ss', retry_delay)
            if args.once:
                raise
            time.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 300)
            continue
        if args.once: break
        retry_delay = 30
        time.sleep(30)

if __name__=='__main__': main()
