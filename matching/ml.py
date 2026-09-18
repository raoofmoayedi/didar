"""Offline logistic baseline with entity-disjoint calibration and evaluation.

Only trusted local joblib artifacts should be loaded. No fitting occurs at import.
"""

import hashlib
import json
import os
import random
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from matching.features import FEATURE_NAMES, entity, hard_conflicts, pair_features

_CACHE = {}
_CACHE_LOCK = threading.RLock()


def policy_fingerprint():
    from catalog import profiles

    return hashlib.sha256(Path(profiles.__file__).read_bytes()).hexdigest()


def _family(value):
    value = entity(value)
    return json.dumps(
        [value[key] for key in ("category", "brand", "model")],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def group_rows(rows):
    """Union shared families on either side, preventing pair/entity leakage."""
    parents = {}

    def find(key):
        parents.setdefault(key, key)
        root = key
        while parents[root] != root:
            root = parents[root]
        while parents[key] != key:
            parent = parents[key]
            parents[key] = root
            key = parent
        return root

    for row in rows:
        left, right = _family(row["left"]), _family(row["right"])
        parents[find(right)] = find(left)
        if row.get("group") is not None:
            parents[find(left)] = find("declared:" + json.dumps(row["group"], ensure_ascii=False))
    return [find(_family(row["left"])) for row in rows]


def validate_dataset(rows):
    from catalog.profiles import PROFILES

    if not isinstance(rows, list) or not rows:
        raise ValueError("Dataset must be a nonempty JSON array or JSONL file.")
    validated, pair_labels = [], {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("left"), dict)
            or not isinstance(row.get("right"), dict)
        ):
            raise ValueError("Every labeled row needs left and right entity objects.")
        row = dict(row)
        label = row.get("label")
        if label in ("same", "match", "positive"):
            row["label"] = 1
        elif label in ("different", "reject", "negative"):
            row["label"] = 0
        elif type(label) not in (int, float, bool) or label not in (0, 1):
            raise ValueError("Labels must be 0/1 or same/different.")
        else:
            row["label"] = int(label)
        if row.get("group") is not None and type(row["group"]) not in (str, int):
            raise ValueError("An optional group must be a string or integer.")
        for side in ("left", "right"):
            category = row[side].get("category")
            if not isinstance(category, str) or category not in PROFILES:
                raise ValueError("Unknown category in labeled dataset.")
            if not isinstance(row[side].get("attributes", {}), dict):
                raise ValueError("Entity attributes must be an object.")
            if any(
                not isinstance(row[side].get(key, ""), str) for key in ("brand", "model", "title")
            ):
                raise ValueError("Entity brand, model and title must be strings.")
            # Validate all normalization paths before any split, fitting or artifact write.
            entity(row[side])
        if row["label"] == 1 and hard_conflicts(row["left"], row["right"]):
            raise ValueError("A positive label contradicts the hard identity policy.")
        canonical_pair = tuple(
            sorted(
                json.dumps(entity(row[side]), sort_keys=True, ensure_ascii=False)
                for side in ("left", "right")
            )
        )
        if canonical_pair in pair_labels and pair_labels[canonical_pair] != row["label"]:
            raise ValueError("Conflicting labels for the same normalized entity pair.")
        pair_labels[canonical_pair] = row["label"]
        validated.append(row)
    return validated


def load_dataset(path):
    path = Path(path)
    content = path.read_text(encoding="utf-8")
    rows = (
        [json.loads(line) for line in content.splitlines() if line.strip()]
        if path.suffix.lower() == ".jsonl"
        else json.loads(content)
    )
    return validate_dataset(rows)


def synthetic_dataset(seed=42, families=120):
    """Demo data only: held-out scores do not measure real merchant performance."""
    from catalog.profiles import NUMERIC, PROFILES

    rng = random.Random(seed)
    rows = []
    examples = {
        "storage": "256gb",
        "storage_gb": 256,
        "ram": "8gb",
        "ram_gb": 8,
        "network": "5g",
        "size": "55",
        "screen_size": "55",
        "screen_inches": 55,
        "refresh_hz": 144,
        "case_mm": 44,
        "pack_count": 1,
        "connection": "bluetooth",
        "anc": True,
        "network_standard": "wifi6",
        "case_material": "aluminum",
        "resolution": "4k",
        "panel": "oled",
        "cpu": "core i7 13700h",
        "gpu": "rtx 4060",
        "connectivity": "wifi",
        "generation": "3",
        "edition": "standard",
        "mount": "e",
        "kit": "body",
        "lens": "body",
        "capacity": "256gb",
        "type": "over ear",
        "network_type": "router",
        "speed": "ax3000",
        "ports": "4",
        "package": "standard",
        "case_size": "44mm",
        "refresh_rate": "144hz",
        "sensor": "aps c",
    }
    categories = list(PROFILES)
    for index in range(families):
        category = categories[index % len(categories)]
        profile = PROFILES[category]
        keys = set(profile["required"]) | set(profile["identity"]) | {"package"}
        attrs = {
            key: examples.get(key, "standard")
            for key in keys
            if key not in ("brand", "model", "category")
        }
        base = {
            "category": category,
            "brand": "demo brand " + str(index % 5),
            "model": "series " + str(index),
            "title": "Demo device series " + str(index),
            "attributes": attrs,
        }
        for variant_index in range(3):
            positive = json.loads(json.dumps(base))
            positive["title"] = (
                rng.choice(["Buy ", "فروش ", ""]) + base["title"] + " " + str(variant_index)
            )
            positive["attributes"]["color"] = rng.choice(["red", "black", "blue"])
            rows.append({"left": base, "right": positive, "label": 1, "group": str(index)})
            negative = json.loads(json.dumps(base))
            changed = rng.choice(sorted(keys - {"brand", "model", "category"}))
            negative["attributes"][changed] = (
                float(attrs[changed]) + variant_index + 1
                if changed in NUMERIC
                else "different configuration " + str(variant_index)
            )
            rows.append({"left": base, "right": negative, "label": 0, "group": str(index)})
    return rows


def _split_indices(rows, seed):
    import numpy as np
    from sklearn.model_selection import GroupShuffleSplit

    groups = np.array(group_rows(rows))
    labels = np.array([int(row["label"]) for row in rows])
    if len(set(groups)) < 6:
        raise ValueError(
            "At least six independent product-family groups are needed; connected families stay together."
        )
    for attempt in range(30):
        first = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=seed + attempt)
        development, test = next(first.split(labels, labels, groups))
        second = GroupShuffleSplit(n_splits=1, test_size=0.25, random_state=seed + attempt + 100)
        local_train, local_cal = next(
            second.split(labels[development], labels[development], groups[development])
        )
        train, calibration = development[local_train], development[local_cal]
        if all(len(set(labels[part])) == 2 for part in (train, calibration, test)):
            return train, calibration, test, groups
    raise ValueError("Both labels must occur in train, calibration and test family groups.")


def _metrics(labels, probabilities, threshold=0.96):
    import numpy as np
    from sklearn.metrics import (
        accuracy_score,
        average_precision_score,
        brier_score_loss,
        precision_score,
        recall_score,
        roc_auc_score,
    )

    predictions = np.array(probabilities) >= threshold
    result = {
        "rows": len(labels),
        "threshold": threshold,
        "accuracy": float(accuracy_score(labels, predictions)),
        "precision": float(precision_score(labels, predictions, zero_division=0)),
        "recall": float(recall_score(labels, predictions, zero_division=0)),
        "brier_score": float(brier_score_loss(labels, probabilities)),
        "auto_match_count": int(predictions.sum()),
    }
    if len(set(labels)) == 2:
        result.update(
            roc_auc=float(roc_auc_score(labels, probabilities)),
            average_precision=float(average_precision_score(labels, probabilities)),
        )
    return result


def train_model(rows, path, *, dataset_kind="labeled", seed=42):
    import joblib
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    if dataset_kind not in ("synthetic", "labeled"):
        raise ValueError("dataset_kind must be synthetic or labeled.")
    rows = validate_dataset(rows)
    train, calibration, test, groups = _split_indices(rows, seed)
    features = np.array([pair_features(row["left"], row["right"]) for row in rows], dtype=float)
    labels = np.array([int(row["label"]) for row in rows])
    estimator = make_pipeline(
        StandardScaler(),
        LogisticRegression(max_iter=1000, random_state=seed, class_weight="balanced"),
    )
    estimator.fit(features[train], labels[train])
    calibrator = LogisticRegression(C=1000, max_iter=1000, random_state=seed)
    calibrator.fit(
        estimator.decision_function(features[calibration]).reshape(-1, 1), labels[calibration]
    )
    probabilities = calibrator.predict_proba(
        estimator.decision_function(features[test]).reshape(-1, 1)
    )[:, 1]
    split_groups = {
        name: sorted(set(groups[part]))
        for name, part in (("train", train), ("calibration", calibration), ("test", test))
    }
    fingerprint = hashlib.sha256(
        json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    version = (
        datetime.now(timezone.utc).strftime("logistic-%Y%m%dT%H%M%S%f") + "-" + fingerprint[:8]
    )
    metrics = _metrics(labels[test], probabilities)
    metrics.update(
        dataset_kind=dataset_kind,
        evaluation="entity-disjoint holdout",
        synthetic_warning=(
            "Synthetic demo scores are not evidence of real-world accuracy."
            if dataset_kind == "synthetic"
            else ""
        ),
        train_rows=len(train),
        calibration_rows=len(calibration),
        test_rows=len(test),
        family_groups={name: len(values) for name, values in split_groups.items()},
        grouped_no_leakage=True,
    )
    artifact = {
        "version": version,
        "schema_version": 2,
        "policy_fingerprint": policy_fingerprint(),
        "feature_names": FEATURE_NAMES,
        "estimator": estimator,
        "calibrator": calibrator,
        "dataset_kind": dataset_kind,
        "metrics": metrics,
        "dataset_sha256": fingerprint,
        "split_groups": split_groups,
        "split_families": {
            name: sorted(
                {_family(rows[int(index)][side]) for index in part for side in ("left", "right")}
            )
            for name, part in (("train", train), ("calibration", calibration), ("test", test))
        },
        "evaluation_rows": [rows[int(index)] for index in test],
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="matcher-", suffix=".joblib", dir=path.parent)
    os.close(descriptor)
    try:
        joblib.dump(artifact, temporary)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    with _CACHE_LOCK:
        _CACHE.clear()
    return artifact


def load_model(path=None):
    import joblib
    from django.conf import settings

    path = Path(path or settings.MODEL_PATH)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    current_policy = policy_fingerprint()
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size, current_policy)
    with _CACHE_LOCK:
        if key in _CACHE:
            return _CACHE[key]
        artifact = joblib.load(path)
        if (
            not isinstance(artifact, dict)
            or artifact.get("schema_version") != 2
            or artifact.get("feature_names") != FEATURE_NAMES
            or artifact.get("policy_fingerprint") != current_policy
        ):
            raise ValueError("Matcher artifact has an incompatible feature schema; retrain it.")
        if (
            artifact.get("dataset_kind") not in ("synthetic", "labeled")
            or not isinstance(artifact.get("version"), str)
            or not 1 <= len(artifact.get("version", "")) <= 100
            or not callable(getattr(artifact.get("estimator"), "decision_function", None))
            or not callable(getattr(artifact.get("calibrator"), "predict_proba", None))
        ):
            raise ValueError("Matcher artifact is incomplete or malformed; retrain it.")
        _CACHE.clear()
        _CACHE[key] = artifact
        return artifact


def score_pairs(artifact, pairs):
    import numpy as np

    if not pairs:
        return []
    features = np.array([pair_features(left, right) for left, right in pairs], dtype=float)
    scores = artifact["estimator"].decision_function(features).reshape(-1, 1)
    classes = list(artifact["calibrator"].classes_)
    if classes != [0, 1]:
        raise ValueError("Matcher calibrator has incompatible classes.")
    probabilities = np.asarray(artifact["calibrator"].predict_proba(scores))
    if (
        probabilities.shape != (len(pairs), 2)
        or not np.isfinite(probabilities).all()
        or (probabilities < 0).any()
        or (probabilities > 1).any()
        or not np.allclose(probabilities.sum(axis=1), 1)
    ):
        raise ValueError("Matcher returned invalid probability values.")
    return [float(score) for score in probabilities[:, 1]]


def evaluate_model(artifact, rows=None):
    external = rows is not None
    rows = rows if external else artifact["evaluation_rows"]
    if not rows:
        raise ValueError("No labeled evaluation rows supplied.")
    rows = validate_dataset(rows)
    if external:
        seen = set(artifact["split_groups"]["train"]) | set(artifact["split_groups"]["calibration"])
        seen_families = set(artifact.get("split_families", {}).get("train", [])) | set(
            artifact.get("split_families", {}).get("calibration", [])
        )
        overlap = (set(group_rows(rows)) & seen) | (
            {_family(row[side]) for row in rows for side in ("left", "right")} & seen_families
        )
        if overlap:
            raise ValueError(
                "Evaluation contains training/calibration family groups; provide unseen families."
            )
    scores = score_pairs(artifact, [(row["left"], row["right"]) for row in rows])
    metrics = _metrics([int(row["label"]) for row in rows], scores)
    metrics.update(
        dataset_kind=("external_labeled" if external else artifact["dataset_kind"]),
        model_version=artifact["version"],
        model_dataset_kind=artifact["dataset_kind"],
        evaluation=("external labeled set" if external else "saved entity-disjoint holdout"),
        synthetic_warning=(
            artifact["metrics"].get("synthetic_warning", "") if not external else ""
        ),
    )
    return metrics
