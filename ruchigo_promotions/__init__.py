def register_promotions(app, **kwargs):
    # Import at registration, after the existing Flask app and models load.
    from .routes import register_promotions as register
    return register(app, **kwargs)


__all__ = ["register_promotions"]
