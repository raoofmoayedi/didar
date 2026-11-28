"""CPU text-to-photo search over embeddings prepared from the existing image cache."""

import hashlib
import logging
from functools import lru_cache
from pathlib import Path
from threading import Lock
from zipfile import BadZipFile

import numpy as np
from django.conf import settings

logger = logging.getLogger(__name__)
DIMENSIONS = 512
_ENCODE_LOCK = Lock()


def image_id(url):
    return hashlib.sha256(url.encode()).hexdigest()


def index_path():
    return Path(settings.DATA_DIR) / "search-images.npz"


@lru_cache(maxsize=2)
def load_encoder(directory):
    import torch
    from sentence_transformers import SentenceTransformer

    torch.set_num_threads(2)
    return SentenceTransformer(directory, device="cpu", local_files_only=True)


def unit_vectors(vectors, count):
    array = np.asarray(vectors, dtype=np.float32)
    if array.shape != (count, DIMENSIONS) or not np.isfinite(array).all():
        raise ValueError("Invalid embedding shape or values")
    norms = np.linalg.norm(array, axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms <= 0):
        raise ValueError("Invalid embedding norm")
    return array / norms


@lru_cache(maxsize=2)
def read_index(path, signature, version):
    with np.load(path, allow_pickle=False) as index:
        if index["version"].item() != version:
            return {}, np.empty((0, DIMENSIONS), dtype=np.float32)
        names = index["names"].tolist()
        stamps = index["stamps"].tolist()
        sizes = index["sizes"].tolist()
        vectors = np.asarray(index["vectors"], dtype=np.float32)
    if len(names) != len(stamps) or len(names) != len(sizes):
        raise ValueError("Invalid photo metadata")
    rows = {}
    for i, (name, stamp, size) in enumerate(zip(names, stamps, sizes, strict=True)):
        key, _, extension = name.partition(".")
        if (
            len(key) == 64
            and all(char in "0123456789abcdef" for char in key)
            and extension in {"jpg", "png", "webp", "gif", "avif"}
        ):
            rows[key] = (i, name, stamp, size)
    return rows, unit_vectors(vectors, len(names))


@lru_cache(maxsize=96)
def _text_vectors(directory, version, texts):
    encoder = load_encoder(directory)
    return unit_vectors(encoder.encode(list(texts), show_progress_bar=False), len(texts))


class VisualSearch:
    def __init__(self, texts, rows, vectors, directory):
        self.texts = texts
        self.rows = rows
        self.vectors = vectors
        self.directory = directory
        self.query_vectors = None
        self.failed = False

    def scores(self, urls):
        if self.failed:
            return {}
        candidates = {
            url: row for url in set(urls) if url and (row := self.rows.get(image_id(url)))
        }
        if not candidates:
            return {}
        if self.query_vectors is None:
            if not _ENCODE_LOCK.acquire(blocking=False):
                self.failed = True
                return {}
            try:
                self.query_vectors = _text_vectors(
                    self.directory, settings.SEARCH_VISUAL_MODEL_VERSION, self.texts
                )
            except Exception as error:
                self.failed = True
                logger.warning("Visual query encoder unavailable (%s)", type(error).__name__)
                return {}
            finally:
                _ENCODE_LOCK.release()
        scores = self.vectors[[row[0] for row in candidates.values()]] @ self.query_vectors.T
        if scores.shape[1] > 1:
            # Always keep the original query dominant, including details a rewrite omitted.
            scores = scores[:, 0] * 0.75 + scores[:, 1] * 0.25
        else:
            scores = scores[:, 0]
        root = Path(settings.DATA_DIR) / "product-images"
        minimum = settings.SEARCH_VISUAL_MIN_SIMILARITY
        result = {}
        for (url, (_, name, stamp, size)), score in zip(candidates.items(), scores, strict=True):
            if score < minimum:
                continue
            try:
                stat = (root / name).stat()
            except OSError:
                continue
            if (stat.st_mtime_ns, stat.st_size) == (stamp, size):
                result[url] = float(score)
        return result


def visual_search(query, description=""):
    directory = settings.SEARCH_VISUAL_TEXT_MODEL
    if (
        not settings.SEARCH_VISUAL_ENABLED
        or not directory
        or not query
        or not Path(directory).is_dir()
    ):
        return None
    path = index_path()
    try:
        stat = path.stat()
        rows, vectors = read_index(
            path, (stat.st_mtime_ns, stat.st_size), settings.SEARCH_VISUAL_MODEL_VERSION
        )
    except (OSError, ValueError, KeyError, EOFError, BadZipFile):
        return None
    if not rows:
        return None
    texts = (query, description) if description and description != query else (query,)
    return VisualSearch(texts, rows, vectors, directory)


def visual_rank(text_score, similarity):
    return text_score + 0.9 * min(1, similarity * 2)
