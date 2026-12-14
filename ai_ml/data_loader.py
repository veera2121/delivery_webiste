# ============================================================
# RUCHIGO ML DATA LOADER
# ============================================================

import pandas as pd

from sqlalchemy import text
from extensions import db


def load_menu_items():

    sql = text("""
        SELECT
            mi.id AS menu_item_id,
            mi.restaurant_id,
            mi.name,
            mi.category,
            mi.description,
            mi.item_type,
            mi.price,
            mi.availability,
            mi.image_url,
            r.category_type AS service,
            r.delivery_location_id AS location_id

        FROM menu_items mi

        JOIN restaurant r
            ON r.id = mi.restaurant_id
    """)

    return pd.read_sql(
        sql,
        db.session.connection()
    )


def load_order_history():

    sql = text("""
        SELECT
            o.id AS order_id,
            o.customer_id,
            o.restaurant_id,

            COALESCE(
                o.delivery_location_id,
                r.delivery_location_id
            ) AS location_id,

            CASE
                WHEN o.delivery_location_id IS NOT NULL
                    THEN 'order'
                WHEN r.delivery_location_id IS NOT NULL
                    THEN 'restaurant_fallback'
                ELSE 'missing'
            END AS location_source,

            r.category_type AS service,

            o.created_at,

            oi.id AS order_item_id,
            oi.food_item_id AS menu_item_id,
            oi.item_name,
            oi.category,
            oi.quantity,
            oi.price

        FROM order_item oi

        JOIN "order" o
            ON o.id = oi.order_id

        LEFT JOIN restaurant r
            ON r.id = o.restaurant_id

        WHERE LOWER(TRIM(o.status)) = 'delivered'

        AND oi.is_removed = FALSE

        AND oi.quantity > 0
    """)

    return pd.read_sql(
        sql,
        db.session.connection()
    )


def load_favourites():

    sql = text("""
        SELECT
            customer_id,
            menu_item_id,
            created_at

        FROM menu_item_favourites
    """)

    return pd.read_sql(
        sql,
        db.session.connection()
    )


def load_item_ratings():

    sql = text("""
        SELECT
            customer_id,
            menu_item_id,
            restaurant_id,
            location_id,
            rating,
            created_at

        FROM menu_item_reviews

        WHERE moderation_status = 'visible'

        AND rating BETWEEN 1 AND 5
    """)

    return pd.read_sql(
        sql,
        db.session.connection()
    )