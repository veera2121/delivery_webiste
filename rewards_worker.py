"""Run separately from web service. Defaults to rollback-only."""
import argparse
import logging
import time
from app import app
from extensions import db
from rewards_lifecycle import run_batch

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--once',action='store_true')
    p.add_argument('--commit',action='store_true')
    args=p.parse_args()
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    cursor={}
    while True:
        with app.app_context():
            try:
                cursor=run_batch(cursor,commit=args.commit)
                logging.info('Lifecycle cycle complete; commit=%s',args.commit)
            finally:
                db.session.remove()
        if args.once: break
        time.sleep(30)

if __name__=='__main__': main()
