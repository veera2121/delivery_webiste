from models import MenuItem
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity


def normalize_text(value):
    return " ".join(
        str(value or "").lower().strip().split()
    )


def build_item_features(item):

    name = normalize_text(item.name)
    category = normalize_text(item.category)
    description = normalize_text(item.description)
    item_type = normalize_text(item.item_type)

    # Give product name and category more importance.
    return " ".join([
        name,
        name,
        category,
        category,
        item_type,
        description
    ])


def get_similar_items(menu_item_id, limit=8):

    source_item = MenuItem.query.filter_by(
        id=menu_item_id
    ).first()

    if not source_item:
        return []

    # Initial version: recommendations within
    # the same restaurant or store.
    items = MenuItem.query.filter_by(
        restaurant_id=source_item.restaurant_id,
        availability="yes"
    ).all()

    # Exclude manually configured checkout add-ons.
    items = [
        item for item in items
        if normalize_text(item.item_type) != "addon"
        and not (item.extra_data or {}).get("recommend_for")
    ]

    if len(items) < 2:
        return []

    item_ids = [item.id for item in items]

    if menu_item_id not in item_ids:
        return []

    features = [
        build_item_features(item)
        for item in items
    ]

    if not any(features):
        return []

    vectorizer = TfidfVectorizer(
        analyzer="char_wb",
        ngram_range=(2, 4),
        sublinear_tf=True
    )

    try:
        feature_matrix = vectorizer.fit_transform(
            features
        )
    except ValueError:
        return []

    source_index = item_ids.index(menu_item_id)

    similarity_scores = cosine_similarity(
        feature_matrix[source_index],
        feature_matrix
    ).flatten()

    ranked_indices = sorted(
        range(len(items)),
        key=lambda index: similarity_scores[index],
        reverse=True
    )

    recommendations = []

    for index in ranked_indices:

        item = items[index]

        if item.id == menu_item_id:
            continue

        score = float(similarity_scores[index])

        if score <= 0:
            continue

        recommendations.append({
            "id": item.id,
            "name": item.name,
            "restaurant_id": item.restaurant_id,
            "category": item.category,
            "item_type": item.item_type,
            "price": float(item.price or 0),
            "image_url": item.image_url,
            "similarity_score": round(score, 4)
        })

    return recommendations[:max(0, min(limit, 30))]