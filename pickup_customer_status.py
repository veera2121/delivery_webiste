"""Public delivery progress, without changing the dispatch state machine."""
from collections.abc import Mapping

VERIFIED = frozenset({"qr_verified", "restaurant_confirmed", "picked_up"})
TRAVEL = frozenset({"out for delivery", "picked up", "started", "rider accepted"})


def field(order, key, default=None):
    return order.get(key, default) if isinstance(order, Mapping) else getattr(order, key, default)


def normalized(value):
    return " ".join(str(value or "").strip().lower().replace("_", " ").split())


def pickup_is_verified(order):
    return str(field(order, "pickup_status") or "").strip().lower() in VERIFIED


def customer_is_out_for_delivery(order):
    return normalized(field(order, "status")) in TRAVEL and pickup_is_verified(order)


def pickup_status_fields(order):
    raw = str(field(order, "status") or "Pending")
    state = normalized(raw)
    accepted = normalized(field(order, "rider_response")) == "accepted"
    rider_id = field(order, "delivery_person_id") or field(order, "rider_id")
    verified = pickup_is_verified(order)
    status = display = raw
    if state in TRAVEL:
        if verified:
            status = display = "Out for Delivery"
        else:
            # Ready is understood by existing Flutter progress bars; expose a
            # more specific display label without adding a new workflow state.
            status = "Ready"
            display = "Rider Accepted" if accepted else (
                "Delivery Partner Assigned" if rider_id else "Ready")
    elif state == "assignment pending":
        status = "Ready"
        display = "Rider Accepted" if accepted else "Awaiting Delivery Partner"
    elif state == "ready" and accepted and rider_id and not verified:
        display = "Rider Accepted"
    assignment = ("Accepted" if accepted else "Pending" if state == "assignment pending"
                  or (rider_id and state in TRAVEL and not verified)
                  else "Searching" if state == "ready" and not rider_id
                  else "Accepted" if rider_id and verified else "Not Required")
    return {
        "status": status,
        "display_status": display,
        "customer_status": status,
        "workflow_status": raw,
        "pickup_status": field(order, "pickup_status"),
        "pickup_verified": verified,
        "rider_response": field(order, "rider_response"),
        "delivery_assignment_status": assignment,
        "delivery_partner_found": bool(rider_id),
    }


def pickup_display_status(order):
    return pickup_status_fields(order)["display_status"]


class CustomerOrderView:
    """Read-only presentation wrapper; never sets an SQLAlchemy status."""
    __slots__ = ("_order",)

    def __init__(self, order):
        self._order = order

    @property
    def status(self):
        return pickup_status_fields(self._order)["status"]

    @property
    def display_status(self):
        return pickup_display_status(self._order)

    @property
    def workflow_status(self):
        return field(self._order, "status")

    def __getattr__(self, name):
        return getattr(self._order, name)


def customer_order_view(order):
    return CustomerOrderView(order) if order is not None else None


def emit_pickup_customer_status(socketio, order):
    fields = pickup_status_fields(order)
    fields.update(public_order_id=order.order_id,
                  delivery_person_id=order.delivery_person_id,
                  restaurant_id=order.restaurant_id)
    # Both older numeric and newer public-ID tracking rooms are in use.
    for reference in (order.order_id, order.id):
        if reference is not None:
            socketio.emit("order_status_update", dict(fields, order_id=reference),
                          room=f"order_{reference}")
