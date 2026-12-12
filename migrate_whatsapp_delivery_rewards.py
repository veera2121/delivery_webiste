"""Run inside the intended Flask application context."""
from sqlalchemy import text
from extensions import db

def migrate():
    with db.engine.begin() as conn:
        conn.execute(text('''CREATE TABLE IF NOT EXISTS ruchigo_wa_marketing_consent (
            customer_id integer PRIMARY KEY REFERENCES customer(id), phone varchar(20) NOT NULL,
            opted_in boolean NOT NULL DEFAULT false, source varchar(200) NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now())'''))
        conn.execute(text('''CREATE TABLE IF NOT EXISTS ruchigo_wa_delivery_log (
            order_id integer PRIMARY KEY REFERENCES "order"(id), state varchar(20) NOT NULL,
            template_name varchar(200) NOT NULL, message_id varchar(255), error_code varchar(100),
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())'''))
