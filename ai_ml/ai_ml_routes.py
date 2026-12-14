"""Customer-facing RucHiGo ML recommendations; register once at startup."""
import os

from flask import Blueprint, current_app, jsonify, request


def register_ai_ml_routes(app, get_authenticated_customer):
    bp = Blueprint("ruchigo_ml", __name__)
    app.config.setdefault(
        "RUCHIGO_ML_ENABLED",
        os.getenv("RUCHIGO_ML_ENABLED", "false").strip().lower()
        in {"1", "true", "yes", "on"},
    )

    @bp.after_request
    def private_response(response):
        response.headers["Cache-Control"] = "private, no-store"
        response.vary.add("Cookie")
        return response

    @bp.get("/api/app/ml/recommendations")
    def recommendations():
        customer = get_authenticated_customer()
        if customer is None:
            return jsonify(success=False, message="Please sign in."), 401

        if not current_app.config.get("RUCHIGO_ML_ENABLED", False):
            return jsonify(success=True, enabled=False, personalized=False,
                           items=[], order_again=[], total_recommendations=0)

        if "customer_id" in request.args:
            return jsonify(success=False, message="Customer ID is determined by your session."), 400

        service = request.args.get("service", "restaurant").strip().lower()
        try:
            location_id = int(request.args.get("location_id", ""))
            limit = int(request.args.get("limit", "10"))
        except (ValueError, TypeError, OverflowError):
            return jsonify(success=False, message="Invalid location_id or limit."), 400

        if service not in {"restaurant", "bakery", "grocery"}:
            return jsonify(success=False, message="Invalid service."), 400
        if not 1 <= location_id <= 2147483647 or not 1 <= limit <= 30:
            return jsonify(success=False, message="Invalid location_id or limit (1–30)."), 400

        # Lazy imports keep the disabled feature independent of ML startup.
        from extensions import db
        from models import DeliveryLocationSettings

        try:
            location = db.session.get(DeliveryLocationSettings, location_id)
            if location is None or not location.is_active:
                return jsonify(success=False, message="Location unavailable."), 404

            from ai_ml.recommendation_engine import get_personalized_recommendations

            result = get_personalized_recommendations(
                customer_id=customer.id,
                location_id=location_id,
                service=service,
                limit=limit,
                live_only=True,
            )
            # Expose only fields needed by the customer UI.
            return jsonify(
                success=True, enabled=True,
                location_id=location_id, service=service,
                personalized=bool(result.get("personalized", False)),
                items=result["items"], order_again=result["order_again"],
                total_recommendations=len(result["items"]),
            )
        except Exception:
            db.session.rollback()
            current_app.logger.exception("ML recommendation request failed")
            return jsonify(success=False, message="Recommendations temporarily unavailable.",
                           items=[], order_again=[]), 503

    app.register_blueprint(bp)
