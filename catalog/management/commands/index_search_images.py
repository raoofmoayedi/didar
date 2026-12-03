import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

import numpy as np
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from PIL import Image, ImageOps

from catalog.models import CatalogProduct, RetailerVariant
from catalog.services.visibility import live_data
from catalog.services.visual_search import (
    DIMENSIONS,
    image_id,
    index_path,
    load_encoder,
    read_index,
    unit_vectors,
)
from ingestion.product_images import cached_image_file


class Command(BaseCommand):
    help = "Incrementally index locally cached product photos for CPU search"

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, help="Maximum new or changed photos to encode")

    def handle(self, *args, **options):
        directory = settings.SEARCH_VISUAL_IMAGE_MODEL
        if not directory or not Path(directory).is_dir():
            raise CommandError("Set SEARCH_VISUAL_IMAGE_MODEL to a local CLIP image model.")
        limit = options["limit"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be positive.")
        version = settings.SEARCH_VISUAL_MODEL_VERSION
        path = index_path()
        try:
            stat = path.stat()
            old, vectors = read_index(path, (stat.st_mtime_ns, stat.st_size), version)
        except (OSError, ValueError, KeyError, EOFError, BadZipFile):
            old, vectors = {}, None

        source_photos = RetailerVariant.objects.filter(
            live_data("page__source__store__"),
            is_current=True,
            page__source__enabled=True,
            page__source__store__is_active=True,
        )
        product_photos = CatalogProduct.objects.filter(live_data(), is_active=True)
        urls = set(source_photos.exclude(image_url="").values_list("image_url", flat=True))
        urls.update(product_photos.exclude(image_url="").values_list("image_url", flat=True))

        entries = []
        encoded = reused = skipped = 0
        encoder = None
        for url in sorted(urls):
            try:
                photo = cached_image_file(url)
                if not photo:
                    continue
                stat = photo.stat()
                metadata = (photo.name, stat.st_mtime_ns, stat.st_size)
                if (existing := old.get(image_id(url))) and existing[1:] == metadata:
                    entries.append((*metadata, vectors[existing[0]]))
                    reused += 1
                    continue
                if limit is not None and encoded >= limit:
                    continue
                with Image.open(photo) as opened:
                    if opened.width * opened.height > 20_000_000:
                        skipped += 1
                        continue
                    image = ImageOps.exif_transpose(opened).convert("RGB")
            except (OSError, ValueError, Image.DecompressionBombError):
                skipped += 1
                continue
            with image:
                try:
                    if encoder is None:
                        encoder = load_encoder(directory)
                    vector = unit_vectors(encoder.encode([image], show_progress_bar=False), 1)[0]
                except Exception as error:
                    raise CommandError(
                        f"CPU image encoder failed ({type(error).__name__})."
                    ) from error
            entries.append((*metadata, vector))
            encoded += 1

        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, suffix=".npz", delete=False) as stream:
                temporary = Path(stream.name)
                np.savez_compressed(
                    stream,
                    version=version,
                    names=np.array([entry[0] for entry in entries], dtype=str),
                    stamps=np.array([entry[1] for entry in entries], dtype=np.int64),
                    sizes=np.array([entry[2] for entry in entries], dtype=np.int64),
                    vectors=np.array([entry[3] for entry in entries], dtype=np.float32).reshape(
                        -1, DIMENSIONS
                    ),
                )
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.stdout.write(
            f"indexed={encoded} reused={reused} skipped={skipped} total={len(entries)}"
        )
