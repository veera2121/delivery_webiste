from models import MenuItem

def get_recommendations(cart, restaurant_id):
    from cart_addon_optimization import get_recommendations as fast_recommendations
    return fast_recommendations(cart, restaurant_id)
