"""Offline, content-versioned card images. Never download or alter an original."""
import hashlib
import os
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings
from PIL import Image, ImageOps

THUMBNAIL_SIZE = 320
MAX_PIXELS = 20_000_000


def thumbnail_file(key, version):
    return Path(settings.DATA_DIR) / "product-thumbnails" / f"{key}-{version}.webp"


def thumbnail_version(original):
    stat = original.stat()
    # A changed original or a changed transform gets a different browser URL.
    evidence = f"v1:{original.suffix}:{stat.st_size}:{stat.st_mtime_ns}"
    return hashlib.sha256(evidence.encode()).hexdigest()[:16]


def cached_thumbnail_file(original):
    try:
        version = thumbnail_version(original)
        path = thumbnail_file(original.stem, version)
        if path.is_file() and path.stat().st_size > 0:
            return version, path
    except OSError:
        pass
    return None


def build_thumbnail(original):
    """Return a status, leaving all source files intact even on decoding failure."""
    temporary = None
    try:
        if cached_thumbnail_file(original):
            return "cached"
        version = thumbnail_version(original)
        original_size = original.stat().st_size
        if original_size < 8192:
            return "skipped"
        with Image.open(original) as image:
            if image.width * image.height > MAX_PIXELS:
                return "skipped"
            # Preserve animated photos and unfamiliar color spaces unchanged.
            if getattr(image, "n_frames", 1) != 1:
                return "skipped"
            icc = image.info.get("icc_profile")
            if image.mode not in {"RGB", "RGBA", "L", "LA", "P"}:
                return "skipped"
            if icc and image.mode not in {"RGB", "RGBA", "P"}:
                return "skipped"
            picture = ImageOps.exif_transpose(image)
            alpha = "A" in picture.getbands() or "transparency" in picture.info
            picture = picture.convert("RGBA" if alpha else "RGB")
            picture.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
            output = BytesIO()
            options = {"icc_profile": icc} if icc else {}
            picture.save(output, format="WEBP", quality=85, method=3, **options)
        if output.tell() >= original_size:
            return "skipped"
        # Publish atomically, and do not publish an obsolete version after a refresh.
        if thumbnail_version(original) != version:
            return "skipped"
        destination = thumbnail_file(original.stem, version)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(output.getvalue())
        os.replace(temporary, destination)
        return "created"
    except (OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError):
        return "failed"
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
