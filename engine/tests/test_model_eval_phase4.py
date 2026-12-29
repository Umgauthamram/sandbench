"""Unit tests for Phase 4 Model Evaluation (stub model, secret refs, no retry billing)."""
import json
from unittest.mock import patch

import worker


class _FakeRedisKV:
    def __init__(self):
        self.kv = {}

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value):
        self.kv[key] = value
        return True

    def delete(self, key):
        self.kv.pop(key, None)
        return 1


SYNTHETIC_SECRET = "sk-FAKE-SYNTHETIC-TEST-KEY-987654321"


def test_model_eval_success_consumes_secret_ref_and_hides_key(monkeypatch):
    fake_r = _FakeRedisKV()
    monkeypatch.setattr(worker, "r", fake_r)

    fake_r.set("sandbench:secret:sec_abc", SYNTHETIC_SECRET)
    run_data = {"id": "run_me1", "status": "running", "logs": []}
    fake_r.set("run:run_me1", json.dumps(run_data))

    job = {
        "runId": "run_me1",
        "type": "model_eval",
        "taskId": "fizzbuzz",
        "provider": "openai",
        "modelName": "stub-repair-model",
        "modelApiKeyRef": "sec_abc",
        "payload": "def fizzbuzz(n): return []\n",
    }

    fake_eval = {
        "status": "done",
        "score_before": 0.6,
        "score_after": 1.0,
        "reward": 0.4,
        "patch_applied": True,
        "method": "patch-ng",
        "model_review_text": "Added multiples-of-15 branch.",
    }

    with patch("rl_env.model_eval.run_model_eval", return_value=fake_eval) as mock_eval:
        worker._handle_model_eval(job, "run_me1", "run:run_me1", run_data, "python")

    mock_eval.assert_called_once()
    # Secret ref consumed and deleted immediately
    assert fake_r.get("sandbench:secret:sec_abc") is None
    assert fake_r.get("sandbench:model_eval:called:run_me1") == "1"

    stored_run = fake_r.get("run:run_me1")
    stored_res = fake_r.get("sandbench:run:run_me1")
    assert SYNTHETIC_SECRET not in stored_run
    assert SYNTHETIC_SECRET not in stored_res

    res = json.loads(stored_res)
    assert res["status"] == "done"
    assert res["score"] == 1.0
    assert res["outcome"] == "passed"
    assert res["model_name"] == "stub-repair-model"
    assert res["repair"]["score_before"] == 0.6
    assert res["repair"]["score_after"] == 1.0
    assert res["repair"]["applied"] is True
    assert res["repair"]["reward"] == 0.4


def test_model_eval_does_not_auto_retry_already_called_run(monkeypatch):
    fake_r = _FakeRedisKV()
    monkeypatch.setattr(worker, "r", fake_r)

    fake_r.set("sandbench:model_eval:called:run_me2", "1")
    fake_r.set("sandbench:secret:sec_def", SYNTHETIC_SECRET)
    run_data = {"id": "run_me2", "status": "running", "logs": []}
    job = {
        "runId": "run_me2",
        "type": "model_eval",
        "taskId": "fizzbuzz",
        "provider": "openai",
        "modelName": "stub-model",
        "modelApiKeyRef": "sec_def",
        "payload": "def fizzbuzz(n): pass\n",
    }

    with patch("rl_env.model_eval.run_model_eval") as mock_eval:
        worker._handle_model_eval(job, "run_me2", "run:run_me2", run_data, "python")

    mock_eval.assert_not_called()
    res = json.loads(fake_r.get("sandbench:run:run_me2"))
    assert res["status"] == "error"
    assert res["score"] is None
    assert "double billing" in res["stderr"].lower()


def test_model_eval_invalid_patch(monkeypatch):
    fake_r = _FakeRedisKV()
    monkeypatch.setattr(worker, "r", fake_r)

    fake_r.set("sandbench:secret:sec_inv", SYNTHETIC_SECRET)
    run_data = {"id": "run_me3", "status": "running", "logs": []}
    job = {
        "runId": "run_me3",
        "type": "model_eval",
        "taskId": "fizzbuzz",
        "provider": "openai",
        "modelName": "stub-bad-patch",
        "modelApiKeyRef": "sec_inv",
        "payload": "def fizzbuzz(n): return []\n",
    }
    fake_eval = {
        "status": "done",
        "score_before": 0.6,
        "score_after": 0.6,
        "reward": 0.0,
        "patch_applied": False,
        "method": "none",
        "model_review_text": "Could not produce valid diff.",
    }

    with patch("rl_env.model_eval.run_model_eval", return_value=fake_eval):
        worker._handle_model_eval(job, "run_me3", "run:run_me3", run_data, "python")

    res = json.loads(fake_r.get("sandbench:run:run_me3"))
    assert res["status"] == "done"
    assert res["verdict"] == "broken"
    assert res["score"] == 0.6
    assert res["repair"]["applied"] is False
    assert res["repair"]["reward"] == 0.0


def test_model_eval_provider_failure_returns_system_error_no_score(monkeypatch):
    fake_r = _FakeRedisKV()
    monkeypatch.setattr(worker, "r", fake_r)

    fake_r.set("sandbench:secret:sec_fail", SYNTHETIC_SECRET)
    run_data = {"id": "run_me4", "status": "running", "logs": []}
    job = {
        "runId": "run_me4",
        "type": "model_eval",
        "taskId": "fizzbuzz",
        "provider": "openai",
        "modelName": "stub-fail",
        "modelApiKeyRef": "sec_fail",
        "payload": "def fizzbuzz(n): return []\n",
    }
    fake_eval = {
        "status": "quarantined",
        "reason": "HTTPError",
        "reward": None,
        "score_before": None,
        "score_after": None,
        "patch_applied": False,
    }

    with patch("rl_env.model_eval.run_model_eval", return_value=fake_eval):
        worker._handle_model_eval(job, "run_me4", "run:run_me4", run_data, "python")

    stored_res = fake_r.get("sandbench:run:run_me4")
    assert SYNTHETIC_SECRET not in stored_res
    res = json.loads(stored_res)
    assert res["status"] == "error"
    assert res["verdict"] is None
    assert res["score"] is None
    assert res["outcome"] == "system_error"
    assert fake_r.get("sandbench:secret:sec_fail") is None


def test_run_model_eval_propagates_baseline_scoring_infra_error():
    from rl_env.model_eval import run_model_eval

    model_response = json.dumps({"review_text": "fix", "patch": ""})
    infra_score = {
        "score": None,
        "passed": 0,
        "total": 0,
        "raw_output": "",
        "infra_error": True,
        "error_message": "Render sandbox error (RuntimeError)",
    }

    with patch("sandbox.model_client.call_user_model", return_value=(True, model_response)), \
         patch("scoring.score.score_submission", return_value=infra_score) as mock_score:
        res = run_model_eval("fizzbuzz", "def fizzbuzz(n): pass\n", "https://api.openai.com/v1", SYNTHETIC_SECRET)

    # Should stop after baseline failure without wasting a second sandbox run.
    assert mock_score.call_count == 1
    assert res["status"] == "error"
    assert res["score_before"] is None
    assert res["score_after"] is None
    assert res["reward"] is None
    assert SYNTHETIC_SECRET not in json.dumps(res)


def test_run_model_eval_propagates_patched_scoring_infra_error():
    from rl_env.model_eval import run_model_eval

    model_response = json.dumps({"review_text": "fix", "patch": ""})
    baseline_score = {"score": 0.6, "passed": 3, "total": 5, "raw_output": "3 passed, 2 failed", "infra_error": False}
    patched_infra_score = {
        "score": None,
        "passed": 0,
        "total": 0,
        "raw_output": "",
        "infra_error": True,
        "error_message": "Render sandbox error (TimeoutError)",
    }

    with patch("sandbox.model_client.call_user_model", return_value=(True, model_response)), \
         patch("scoring.score.score_submission", side_effect=[baseline_score, patched_infra_score]), \
         patch("analysis.patch_apply.apply_patch", return_value=("def fizzbuzz(n): return []\n", "patch-ng")):
        res = run_model_eval("fizzbuzz", "def fizzbuzz(n): pass\n", "https://api.openai.com/v1", SYNTHETIC_SECRET)

    assert res["status"] == "error"
    assert res["score_before"] == 0.6
    assert res["score_after"] is None
    assert res["reward"] is None

