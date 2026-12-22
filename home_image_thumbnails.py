"""Public, bounded WebP derivatives of existing local static/images files only.

No network requests or database access. Originals are never written.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import tempfile
import threading
import time
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError

PRESETS = {"category": (240, 20_000), "item": (400, 35_000),
           "store": (720, 80_000), "banner": (1080, 150_000)}
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_PIXELS = 24_000_000
MAX_CACHE_BYTES = 256 * 1024 * 1024
MAX_CACHE_FILES = 4096
CACHE_FOLDER = "rg_home_image_cache_v1"
ENDPOINT = "rg_home_thumbnail_v1"
ROUTE = "/api/app/home-image/v1/<preset>"
_slots = threading.BoundedSemaphore(2)
_prune_lock = threading.Lock()
_last_prune = 0.0


class UnsupportedImage(ValueError):
    pass


def source_file(static_root, relative):
    if not isinstance(relative, str) or len(relative) > 1024 or "\\" in relative or "\x00" in relative:
        raise UnsupportedImage("Invalid path")
    parts = relative.split("/")
    if any(not p or p in (".", "..") or p.startswith(".") or ":" in p for p in parts):
        raise UnsupportedImage("Invalid path")
    root = (Path(static_root) / "images").resolve()
    path = (root / PurePosixPath(relative)).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() not in EXTENSIONS or not path.is_file():
        raise UnsupportedImage("Not a public source image")
    # Never allow an images/ symlink to expose anything outside static/.
    if not root.is_relative_to(Path(static_root).resolve()):
        raise UnsupportedImage("Invalid image root")
    return path


def thumbnail_path(source, preset, cache_root):
    if preset not in PRESETS:
        raise UnsupportedImage("Unknown preset")
    info = source.stat()
    if not 0 < info.st_size <= MAX_SOURCE_BYTES:
        raise UnsupportedImage("Source exceeds byte limit")
    identity = f"v1|{source}|{info.st_size}|{info.st_mtime_ns}|{preset}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return Path(cache_root) / (digest + ".webp")


def encode_thumbnail(source, preset):
    edge, target = PRESETS[preset]
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(source) as original:
            if original.format not in {"JPEG", "PNG", "WEBP", "AVIF"}:
                raise UnsupportedImage("Unsupported raster format")
            if original.width * original.height > MAX_PIXELS or getattr(original, "is_animated", False):
                raise UnsupportedImage("Large or animated source")
            # Preserve orientation, aspect ratio and transparency; never upscale.
            image = ImageOps.exif_transpose(original)
            image = image.convert("RGBA" if ("A" in image.getbands() or
                                  "transparency" in image.info) else "RGB")
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            import io
            data = b""
            for quality in (76, 66, 56, 46):
                out = io.BytesIO()
                image.save(out, "WEBP", quality=quality, method=3, alpha_quality=85)
                data = out.getvalue()
                if len(data) <= target:
                    break
            # Soft byte budget: retain useful quality, especially for text/alpha.
            return data


def prune_cache(cache_root, *, force=False):
    global _last_prune
    now = time.monotonic()
    if not force and now - _last_prune < 60:
        return
    if not _prune_lock.acquire(blocking=False):
        return
    try:
        _last_prune = now
        files = []
        for path in Path(cache_root).glob("*.webp"):
            try:
                if len(path.stem) == 64 and not path.is_symlink():
                    stat = path.stat()
                    files.append((stat.st_mtime, stat.st_size, path))
            except OSError:
                continue
        total = sum(f[1] for f in files)
        count = len(files)
        for _, size, path in sorted(files):
            if total <= MAX_CACHE_BYTES and count <= MAX_CACHE_FILES:
                break
            try:
                path.unlink()
                total -= size
                count -= 1
            except OSError:
                pass
    finally:
        _prune_lock.release()


def ensure_thumbnail(source, preset, cache_root):
    dest = thumbnail_path(source, preset, cache_root)
    if dest.is_file():
        return dest
    data = encode_thumbnail(source, preset)
    # Source could have been replaced during the decode. Do not cache under
    # obsolete metadata if that happens.
    if thumbnail_path(source, preset, cache_root) != dest:
        raise UnsupportedImage("Source changed while reading")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False) as f:
            temp = Path(f.name)
            f.write(data)
        os.replace(temp, dest)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return dest


def register_home_image_thumbnails(app):
    """Register once, isolated from order processing and the Home JSON."""
    from flask import request, send_file, current_app

    def render(source, preset, root):
        # gevent web processes should not do Pillow encoding on the event loop.
        try:
            from gevent import monkey, get_hub
        except ImportError:
            return ensure_thumbnail(source, preset, root)
        if monkey.is_module_patched("threading"):
            return get_hub().threadpool.apply(ensure_thumbnail, (source, preset, root))
        return ensure_thumbnail(source, preset, root)

    def unavailable(status):
        return ("", status, {"Cache-Control": "no-store"})

    def view(preset):
        if os.getenv("RUCHIGO_HOME_THUMBNAILS", "1").lower() in {"0", "false", "off"}:
            return unavailable(404)
        if preset not in PRESETS or len(request.args.getlist("path")) != 1 or not app.static_folder:
            return unavailable(404)
        root = Path(app.instance_path) / CACHE_FOLDER
        try:
            source = source_file(app.static_folder, request.args["path"])
            dest = thumbnail_path(source, preset, root)
            if not dest.is_file():
                if not _slots.acquire(blocking=False):
                    return unavailable(503)
                try:
                    dest = render(source, preset, root)
                finally:
                    _slots.release()
                prune_cache(root)
            # Flask conditional requests and ETag. A short TTL allows images at
            # unchanged URLs to be replaced. CDN must respect this header.
            response = send_file(dest, mimetype="image/webp", conditional=True,
                                 etag=dest.stem, max_age=3600)
            response.headers["Cache-Control"] = "public, max-age=3600"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        except (OSError, ValueError, Image.DecompressionBombError,
                Image.DecompressionBombWarning, UnidentifiedImageError):
            # No path details in public responses. Flutter retries original.
            current_app.logger.debug("Home thumbnail not available", exc_info=True)
            return unavailable(404)

    app.add_url_rule(ROUTE, ENDPOINT, view, methods=["GET", "HEAD"])


def prewarm(static_root, cache_root, limit):
    root = Path(static_root) / "images"
    if not root.is_dir():
        raise ValueError("static/images not found")
    success = skipped = 0
    for path in sorted(root.rglob("*")):
        if success + skipped >= limit:
            break
        if not path.is_file() or path.suffix.lower() not in EXTENSIONS:
            continue
        relative = path.relative_to(root).as_posix()
        directory = relative.lower()
        preset = ("category" if "categor" in directory else
                  "banner" if "banner" in directory else
                  "store" if "restaurant" in directory else "item")
        try:
            ensure_thumbnail(source_file(static_root, relative), preset, cache_root)
            prune_cache(cache_root)
            success += 1
        except (OSError, ValueError, Image.DecompressionBombError,
                Image.DecompressionBombWarning):
            skipped += 1
    prune_cache(cache_root, force=True)
    print(f"Cached/ready: {success}; skipped: {skipped}. Originals unchanged.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Optional local thumbnail prewarm")
    p.add_argument("--static-root", type=Path, default=Path("static"))
    p.add_argument("--cache-root", type=Path, default=Path("instance") / CACHE_FOLDER)
    p.add_argument("--limit", type=int, default=500)
    a = p.parse_args()
    prewarm(a.static_root, a.cache_root, max(0, a.limit))
