"""Targeted helpers for Home API. No database mutations or global caches."""
import gzip
from pathlib import Path
import re
from urllib.parse import urlsplit

_STORE_LISTS = ("restaurants", "grocery_shops", "limited_restaurants")
_NESTED_LISTS = ("popular_items", "budget_items", "top_restaurants", "trending_items")
IMAGE_EXTS = ("webp", "png", "jpg")
PAYLOAD_FORMAT = "compact_v1"


def resolve_category_image(category_id, name, image, *, static_root, build_url, cache):
    """Resolve the same legacy candidate order against local static files.

    Explicit remote HTTP(S) URLs are passed through; the backend does not
    contact external image hosts. Cache lifetime is one Home request.
    """
    key = (category_id, str(name or ""), str(image or ""))
    if key in cache:
        return cache[key]

    def remember(value):
        cache[key] = value
        return value

    root = Path(static_root).resolve() if static_root else None
    original = str(image or "").strip().replace("\\", "/")
    candidates = []
    if original:
        try:
            parsed = urlsplit(original)
        except ValueError:
            parsed = None
        if parsed and parsed.scheme in ("http", "https") and parsed.netloc:
            # Old development URLs pointing at a local static path should
            # be resolved against the active app's real static directory.
            if parsed.hostname in ("localhost", "127.0.0.1", "::1") and parsed.path.startswith("/static/"):
                candidates.append(parsed.path[len("/static/"):])
            else:
                return remember(original)
        elif parsed and not parsed.scheme and not parsed.netloc:
            relative = original
            if relative.startswith("/static/"):
                relative = relative[len("/static/"):]
            elif relative.startswith("static/"):
                relative = relative[len("static/"):]
            candidates.append(relative)
            # Some older rows contain a bare file name.
            if "/" not in relative and relative not in (".", ".."):
                candidates.append("images/categories/" + relative)

    raw_id = str(category_id or "")
    if raw_id.isascii() and raw_id.isdigit():
        candidates.extend(f"images/categories/{raw_id}.{ext}" for ext in IMAGE_EXTS)
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    if slug:
        candidates.extend(f"images/categories/{slug}.{ext}" for ext in IMAGE_EXTS)
        candidates.extend(f"images/food_categories/{slug}.{ext}" for ext in ("webp", "png"))

    if root:
        for candidate in dict.fromkeys(candidates):
            try:
                if not candidate or Path(candidate).is_absolute() or ".." in Path(candidate).parts:
                    continue
                path = (root / candidate).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            return remember(build_url(candidate))
    return remember(None)


def _same_json_value(left, right):
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right)
        )
    return left == right


def compact_home_payload(data):
    """Replace only identical duplicate nested store dicts with references.

    Old clients receive the original full representation, as this helper is
    invoked only on explicit compact_v1 opt-in. Never drops fields or items.
    No extra store table is needed; canonical stores remain in their lists.
    """
    result = dict(data)
    result["home_payload_format"] = PAYLOAD_FORMAT
    canonical = {}
    for section in _STORE_LISTS:
        for store in data.get(section) or []:
            if isinstance(store, dict) and type(store.get("id")) is int and store["id"] > 0:
                canonical.setdefault(str(store["id"]), store)
    refs = 0
    for section in _NESTED_LISTS:
        rows = data.get(section)
        if not isinstance(rows, list):
            continue
        new_rows = []
        for item in rows:
            if isinstance(item, dict) and isinstance(item.get("restaurant"), dict):
                store = item["restaurant"]
                rid = store.get("id")
                if type(rid) is int and rid > 0 and _same_json_value(canonical.get(str(rid)), store):
                    item = dict(item)
                    item["restaurant"] = {"_home_store_ref": str(rid)}
                    refs += 1
            new_rows.append(item)
        result[section] = new_rows
    return result, refs


def compress_public_home(response, request, *, authenticated):
    """Gzip only successful public Home JSON, when the client accepts it.

    Authenticated responses can contain personalized rewards/payment fields;
    leave them uncompressed here. Compact mode still works for both users.
    Never compress already-encoded, ranged, streamed, or ETagged responses.
    """
    if authenticated or request.method != "GET" or response.status_code != 200 or not response.is_json:
        return response
    response.vary.add("Accept-Encoding")
    if (
        request.accept_encodings.quality("gzip") <= 0
        or response.headers.get("Content-Encoding")
        or response.headers.get("Content-Range")
        or response.headers.get("ETag")
        or response.cache_control.no_transform
        or response.direct_passthrough
        or response.is_streamed
    ):
        return response
    raw = response.get_data()
    if len(raw) < 1024:
        return response
    packed = gzip.compress(raw, compresslevel=3, mtime=0)
    if len(packed) >= len(raw):
        return response
    response.set_data(packed)
    response.headers["Content-Encoding"] = "gzip"
    print(f"[HOME WIRE PERF] gzip raw={len(raw)} compressed={len(packed)}")
    return response
