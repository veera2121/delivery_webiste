from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import jsonify
from models import DeliveryLocationSettings, RiderEarningSettings
from rider_earnings_service import money

def register_surge_status(app):
    @app.get('/api/delivery/surge-status')
    def delivery_surge_status():
        hhmm = datetime.now(timezone.utc).astimezone(ZoneInfo('Asia/Kolkata')).strftime('%H:%M')
        areas = []
        rows = RiderEarningSettings.query.join(DeliveryLocationSettings, DeliveryLocationSettings.id == RiderEarningSettings.location_id).filter(RiderEarningSettings.enabled.is_(True), DeliveryLocationSettings.is_active.is_(True), DeliveryLocationSettings.delivery_enabled.is_(True)).all()
        for row in rows:
            remaining = money(row.config['cap'])
            rules = []
            for rule in row.config['rules']:
                if not rule['enabled']:
                    continue
                a, b = rule.get('start'), rule.get('end')
                if a and not (a <= hhmm < b if a < b else hhmm >= a or hhmm < b):
                    continue
                value = min(remaining, money(rule['amount']))
                remaining -= value
                if value > 0:
                    rules.append(dict(name=rule['name'], amount=value/100, end=b))
            if rules:
                location = DeliveryLocationSettings.query.get(row.location_id)
                areas.append(dict(location=location.location, rules=rules))
        response = jsonify(success=True, areas=areas)
        response.headers['Cache-Control'] = 'no-store'
        return response
