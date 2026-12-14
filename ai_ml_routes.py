import os

from flask import Blueprint, request, jsonify
from extensions import db
from models import DeliveryLocationSettings


def register_ai_ml_routes(app, get_authenticated_customer):

    bp = Blueprint("ruchigo_ml", __name__)

    app.config.setdefault(
        "RUCHIGO_ML_ENABLED",
        os.getenv("RUCHIGO_ML_ENABLED", "false").strip().lower()
        in {"true", "1", "yes", "on"}
    )

    @bp.get("/api/app/ml/recommendations")
    def ml_recommendations():

        def respond(payload, status=200):
            response = jsonify(payload)
            response.headers["Cache-Control"] = "private, no-store"
            return response, status

        if not app.config.get("RUCHIGO_ML_ENABLED", False):
            return respond({
                "success": True,
                "enabled": False,
                "personalized": False,
                "items": [],
                "order_again": []
            })

        customer = get_authenticated_customer()

        if customer is None:
            return respond({
                "success": False,
                "message": "Please login."
            }, 401)

        try:

            location_id = int(
                request.args.get("location_id", "")
            )

            service = request.args.get(
                "service", "restaurant"
            ).strip().lower()

            limit = int(
                request.args.get("limit", 10)
            )

        except (ValueError, TypeError):

            return respond({
                "success": False,
                "message": "Invalid request parameters."
            }, 400)

        if location_id <= 0 or not 1 <= limit <= 30:
            return respond({
                "success": False,
                "message": "Invalid location or limit."
            }, 400)

        if service not in {
            "restaurant",
            "bakery",
            "grocery"
        }:
            return respond({
                "success": False,
                "message": "Invalid service type."
            }, 400)

        try:

            location = db.session.get(
                DeliveryLocationSettings,
                location_id
            )

            if location is None or not location.is_active:
                return respond({
                    "success": False,
                    "message": "Location unavailable."
                }, 404)

            from ai_ml.recommendation_engine import (
                get_personalized_recommendations
            )

            result = get_personalized_recommendations(
                customer_id=customer.id,
                location_id=location_id,
                service=service,
                limit=limit,
                live_only=True
            )

            result["success"] = True
            result["enabled"] = True

            return respond(result)

        except Exception:

            db.session.rollback()

            app.logger.exception(
                "RUCHIGO ML RECOMMENDATION API FAILED"
            )

            return respond({
                "success": False,
                "enabled": True,
                "message": "Recommendations temporarily unavailable.",
                "items": [],
                "order_again": []
            }, 500)

    app.register_blueprint(bp)

