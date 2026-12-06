import json
from copy import deepcopy

from flask import (
    request,
    abort,
    render_template,
    redirect,
    url_for,
    session
)

from models import (
    db,
    DeliveryLocationSettings,
    RiderEarningSettings
)

from rider_earnings_service import DEFAULT, validate


def register_rider_earnings_admin(app):

    @app.route(
        '/admin/rider-earnings',
        methods=['GET', 'POST']
    )
    def rider_earnings_admin():

        # Existing admin login verification
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))

        # Load service locations
        locations = DeliveryLocationSettings.query.order_by(
            DeliveryLocationSettings.location
        ).all()

        lid = request.values.get(
            'location_id',
            type=int
        ) or (locations[0].id if locations else None)

        if not lid or not db.session.get(
            DeliveryLocationSettings, lid
        ):
            abort(404)

        # Load rider earnings settings
        row = db.session.get(
            RiderEarningSettings, lid
        )

        config = deepcopy(
            row.config if row else DEFAULT
        )

        enabled = bool(row and row.enabled)

        error = ''

        # Save rider earnings settings
        if request.method == 'POST':

            try:

                config_new = validate(
                    json.loads(request.form['config'])
                )

                if not row:

                    row = RiderEarningSettings(
                        location_id=lid
                    )

                    db.session.add(row)

                row.config = config_new

                row.enabled = (
                    request.form.get('enabled') == 'on'
                )

                db.session.commit()

                return redirect(
                    url_for(
                        'rider_earnings_admin',
                        location_id=lid,
                        saved=1
                    )
                )

            except (
                ValueError,
                TypeError,
                KeyError,
                ArithmeticError
            ):

                db.session.rollback()

                error = (
                    'Invalid configuration. Check amounts, '
                    'increasing distance slabs and schedule times.'
                )

            except Exception:

                db.session.rollback()

                app.logger.exception(
                    'Rider earnings settings save failed'
                )

                error = (
                    'Unable to save settings. Please try again.'
                )

        # Render admin template
        return render_template(
            'admin_rider_earnings.html',
            locations=locations,
            lid=lid,
            enabled=enabled,
            config=config,
            error=error,
            saved=(
                request.args.get('saved') == '1'
                and not error
            )
        )