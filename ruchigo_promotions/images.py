"""Validate, strip metadata and compress uploaded photos; never store raw files."""
from io import BytesIO
import warnings
from PIL import Image, ImageOps, UnidentifiedImageError

MAX_FILE = 5 * 1024 * 1024
MAX_PIXELS = 18_000_000
MAX_DIMENSION = 1600
MAX_GALLERY = 6


def encode_image(file_storage, role):
    data = file_storage.stream.read(MAX_FILE + 1)
    if not data or len(data) > MAX_FILE:
        raise ValueError("Each image must be between 1 byte and 5 MB.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as original:
                if original.format not in {"JPEG", "PNG", "WEBP"}:
                    raise ValueError("Only JPEG, PNG and WebP images are accepted.")
                if original.width * original.height > MAX_PIXELS:
                    raise ValueError("Image resolution is too high (18 megapixels maximum).")
                if getattr(original, "n_frames", 1) != 1:
                    raise ValueError("Animated images are not supported.")
                original.load()
                image = ImageOps.exif_transpose(original).convert("RGBA")
                max_size = 450 if role == "logo" else MAX_DIMENSION
                image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                rgb = Image.new("RGB", image.size, "white")
                rgb.paste(image, mask=image.getchannel("A"))
                output = BytesIO()
                rgb.save(output, "JPEG", quality=85, optimize=True)
                return output.getvalue(), rgb.width, rgb.height
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise ValueError("Invalid or unsupported image file.") from exc
