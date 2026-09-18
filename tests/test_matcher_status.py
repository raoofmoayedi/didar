import json
import pickle
from io import StringIO
from unittest.mock import Mock

import joblib
import pytest
from django.core.management import call_command

from matching.ml import synthetic_dataset, train_model
from matching.status import matcher_status


@pytest.fixture
def artifact_path(tmp_path):
    path = tmp_path / "model.joblib"
    # This is a test fixture, never production quality evidence.
    train_model(synthetic_dataset(families=20), path, dataset_kind="synthetic")
    return path


def test_missing_model_status_uses_configured_path_without_creating_it(settings, tmp_path):
    settings.MODEL_PATH = tmp_path / "absent-directory" / "model.joblib"
    result = matcher_status()
    assert result["status"] == "missing"
    assert result["model_path"] == str(settings.MODEL_PATH)
    assert result["model_version"] is None
    assert result["live_ml_eligible"] is False
    assert result["quality_evaluation"] == "not_run"
    assert not settings.MODEL_PATH.parent.exists()


@pytest.mark.parametrize("kind,eligible", [("synthetic", False), ("labeled", True)])
def test_loadable_artifact_reports_dataset_gate_without_quality_claim(
    artifact_path, kind, eligible
):
    artifact = joblib.load(artifact_path)
    artifact["dataset_kind"] = kind
    joblib.dump(artifact, artifact_path)
    result = matcher_status(artifact_path)
    assert result["status"] == kind
    assert result["dataset_kind"] == kind
    assert result["model_version"] == artifact["version"]
    assert result["live_ml_eligible"] is eligible
    assert result["quality_evaluation"] == "not_run"
    assert "metrics" not in result
    assert "runtime scores" in result["eligibility_scope"]


@pytest.mark.parametrize(
    "contents", [b"", b"0.", b"not-a-joblib-artifact", pickle.dumps({"schema_version": 1})]
)
def test_corrupt_or_incompatible_artifact_is_unavailable_without_mutation(tmp_path, contents):
    path = tmp_path / "broken.joblib"
    path.write_bytes(contents)
    before = path.stat()
    result = matcher_status(path)
    assert result["status"] == "unavailable"
    assert result["live_ml_eligible"] is False
    assert result["error_type"]
    assert result["quality_evaluation"] == "not_run"
    assert path.read_bytes() == contents
    assert path.stat().st_mtime_ns == before.st_mtime_ns


def test_changed_policy_invalidates_existing_artifact(artifact_path, monkeypatch):
    assert matcher_status(artifact_path)["status"] == "synthetic"
    monkeypatch.setattr("matching.ml.policy_fingerprint", lambda: "changed-policy")
    result = matcher_status(artifact_path)
    assert result["status"] == "unavailable"
    assert result["error_type"] == "ValueError"
    assert result["live_ml_eligible"] is False


@pytest.mark.parametrize("error", [PermissionError("denied"), ImportError("missing dependency")])
def test_unreadable_or_unloadable_artifact_is_reported(monkeypatch, tmp_path, error):
    monkeypatch.setattr("matching.status.load_model", Mock(side_effect=error))
    result = matcher_status(tmp_path / "model.joblib")
    assert result["status"] == "unavailable"
    assert result["error_type"] == type(error).__name__
    assert result["live_ml_eligible"] is False


def test_status_command_returns_json_without_evaluation_training_or_writes(
    artifact_path, monkeypatch
):
    before = artifact_path.read_bytes()
    before_stat = artifact_path.stat()
    prohibited = Mock(side_effect=AssertionError("Status must not train, evaluate, or persist"))
    monkeypatch.setattr("matching.ml.train_model", prohibited)
    monkeypatch.setattr("matching.ml.evaluate_model", prohibited)
    monkeypatch.setattr("joblib.dump", prohibited)
    stdout, stderr = StringIO(), StringIO()
    # No django_db marker: pytest-django also rejects any attempted database access.
    call_command("matcher_status", model=str(artifact_path), stdout=stdout, stderr=stderr)
    result = json.loads(stdout.getvalue())
    assert result["status"] == "synthetic"
    assert result["live_ml_eligible"] is False
    assert stderr.getvalue() == ""
    prohibited.assert_not_called()
    assert artifact_path.read_bytes() == before
    assert artifact_path.stat().st_mtime_ns == before_stat.st_mtime_ns


@pytest.mark.parametrize("contents,expected", [(None, "missing"), (b"", "unavailable")])
def test_status_command_reports_unavailable_artifact_without_command_error(
    tmp_path, contents, expected
):
    stdout = StringIO()
    path = tmp_path / "model.joblib"
    if contents is not None:
        path.write_bytes(contents)
    call_command("matcher_status", model=str(path), stdout=stdout)
    assert json.loads(stdout.getvalue())["status"] == expected
    if contents is None:
        assert not path.exists()
    else:
        assert path.read_bytes() == contents
