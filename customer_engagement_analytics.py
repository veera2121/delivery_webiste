from datetime import datetime,timedelta
from sqlalchemy import text
from extensions import db

def analytics():
    # Last-touch attribution, delivered orders only; one order credited once.
    return db.session.execute(text('''WITH eligible AS (
      SELECT id,customer_id,split_part(key,':',1) AS kind,opened_at,target_restaurant_id,state
      FROM engagement_message WHERE platform='android' AND created_at >= :since
    ), attributed AS (
      SELECT DISTINCT ON (o.id) o.id AS order_id,e.id AS message_id
      FROM "order" o JOIN eligible e ON e.customer_id=o.customer_id
      WHERE o.status='Delivered' AND o.created_at>=e.opened_at AND o.created_at<e.opened_at+interval '24 hours'
      AND (e.target_restaurant_id IS NULL OR e.target_restaurant_id=o.restaurant_id)
      ORDER BY o.id,e.opened_at DESC,e.id DESC
    ) SELECT kind,count(*) FILTER (WHERE state='accepted') AS accepted,
      count(*) FILTER (WHERE opened_at IS NOT NULL) AS opened,
      count(*) FILTER (WHERE EXISTS (SELECT 1 FROM attributed a WHERE a.message_id=eligible.id)) AS converted,
      sum((SELECT count(*) FROM attributed a WHERE a.message_id=eligible.id)) AS attributed_orders
      FROM eligible GROUP BY kind ORDER BY kind'''),{'since':datetime.utcnow()-timedelta(days=30)}).mappings().all()
