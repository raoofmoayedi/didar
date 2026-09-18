"""Read-only inspection of a trusted local matcher artifact, without evaluation."""

import pickle
from pathlib import Path

from django.conf import settings

from matching.ml import load_model


def matcher_status(path=None):
    """Report the existing runtime gate, not evidence of production model quality.

    This uses the same loader as matching and never trains, evaluates, or writes
    an artifact. As with that loader, only inspect trusted local joblib files.
    """
    path = Path(path or settings.MODEL_PATH)
    result = {
        "status": "missing",
        "model_path": str(path),
        "model_version": None,
        "dataset_kind": None,
        "live_ml_eligible": False,
        "eligibility_scope": (
            "Artifact loader compatibility and dataset-kind gate only. "
            "Identity checks, valid runtime scores, confidence and margin still apply."
        ),
        "quality_evaluation": "not_run",
        "message": "No matcher artifact exists; live ML automatic matching is unavailable.",
    }
    try:
        artifact = load_model(path)
    except (
        OSError,
        ValueError,
        EOFError,
        ImportError,
        pickle.UnpicklingError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
        RuntimeError,
    ) as error:
        result.update(
            status="unavailable",
            error_type=type(error).__name__,
            message=(
                "The matcher artifact could not be loaded or is incompatible; "
                "live ML automatic matching is unavailable. "
                "No model was changed or retrained."
            ),
        )
        return result
    if artifact is None:
        return result
    kind = artifact["dataset_kind"]
    result.update(
        status=kind,
        model_version=artifact["version"],
        dataset_kind=kind,
        live_ml_eligible=kind == "labeled",
        message=(
            "The synthetic matcher can be used for demonstrations only; "
            "it cannot automatically match live merchant data."
            if kind == "synthetic"
            else "The labeled matcher passes the loader and dataset-kind gate. "
            "Real-world quality has not been evaluated by this status check."
        ),
    )
    return result
