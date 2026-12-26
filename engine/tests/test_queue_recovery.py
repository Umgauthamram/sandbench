"""Unit tests for Phase 3 recoverable queue and equivalent input scoring."""
import io
import json
import zipfile
from unittest.mock import patch

import fakeredis
import pytest
from redis.exceptions import ConnectionError, ResponseError

import queue_state
from sandbox import archive, render_runner
from scoring import registry as task_registry
from scoring import score as scorer


def test_claim_and_ack_lifecycle():
    r = fakeredis.FakeRedis(decode_responses=True)
    raw = json.dumps({"runId": "run_1", "taskId": "fizzbuzz"})
    r.lpush(queue_state.JOBS_KEY, raw)

    claimed = queue_state.claim_job(r, timeout=1, now=100.0)
    assert claimed is not None
    c_raw, c_job = claimed
    assert c_job["runId"] == "run_1"
    assert r.lrange(queue_state.JOBS_KEY, 0, -1) == []
    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == [raw]
    assert r.hget(queue_state.ATTEMPTS_KEY, "run_1") == "1"

    queue_state.ack_job(r, c_raw, "run_1", mark_completed=True)
    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == []
    assert r.hget(queue_state.LEASES_KEY, "run_1") is None
    assert queue_state.is_completed(r, "run_1") is True


def test_requeue_stale_job_and_dlq_after_max_attempts():
    r = fakeredis.FakeRedis(decode_responses=True)
    raw = json.dumps({"runId": "run_2", "taskId": "fizzbuzz"})
    r.lpush(queue_state.JOBS_KEY, raw)
    r.set("run:run_2", json.dumps({"id": "run_2", "status": "running", "logs": []}))

    # Attempt 1 claimed at t=100
    queue_state.claim_job(r, timeout=1, now=100.0)
    # Not expired at t=200 (lease 180s)
    stats_early = queue_state.requeue_stale_jobs(r, lease_seconds=180, max_attempts=2, now=200.0)
    assert stats_early == {"requeued": 0, "acked_completed": 0, "dlq": 0}

    # Expired at t=300 -> requeued for attempt 2
    stats_requeue = queue_state.requeue_stale_jobs(r, lease_seconds=180, max_attempts=2, now=300.0)
    assert stats_requeue["requeued"] == 1
    assert r.lrange(queue_state.JOBS_KEY, 0, -1) == [raw]

    # Attempt 2 claimed at t=310, then expires at t=500 -> moved to DLQ
    queue_state.claim_job(r, timeout=1, now=310.0)
    assert r.hget(queue_state.ATTEMPTS_KEY, "run_2") == "2"
    stats_dlq = queue_state.requeue_stale_jobs(r, lease_seconds=180, max_attempts=2, now=500.0)
    assert stats_dlq["dlq"] == 1
    assert r.lrange(queue_state.DLQ_KEY, 0, -1) == [raw]
    assert queue_state.is_completed(r, "run_2") is True
    err_res = json.loads(r.get("sandbench:run:run_2"))
    assert err_res["status"] == "error"
    assert err_res["score"] is None


def test_duplicate_completed_job_is_acked_not_requeued():
    r = fakeredis.FakeRedis(decode_responses=True)
    raw = json.dumps({"runId": "run_3", "taskId": "fizzbuzz"})
    r.lpush(queue_state.PROCESSING_KEY, raw)
    r.set("sandbench:run:run_3", json.dumps({"run_id": "run_3", "status": "done", "score": 1.0}))

    stats = queue_state.requeue_stale_jobs(r, lease_seconds=180, max_attempts=2, now=999.0)
    assert stats["acked_completed"] == 1
    assert r.lrange(queue_state.JOBS_KEY, 0, -1) == []
    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == []
    # Existing result preserved
    assert json.loads(r.get("sandbench:run:run_3"))["score"] == 1.0


@pytest.mark.parametrize("max_attempts", [1, 2])
def test_recovery_survives_lost_redis_response(max_attempts):
    r = fakeredis.FakeRedis(decode_responses=True)
    run_id = "run_lost_response"
    raw = json.dumps({"runId": run_id})
    r.lpush(queue_state.JOBS_KEY, raw)
    r.set(f"run:{run_id}", json.dumps({"status": "running", "logs": []}))
    queue_state.claim_job(r, now=100.0)
    run_eval = r.eval

    def execute_then_disconnect(*args):
        run_eval(*args)
        raise ConnectionError("response lost after Redis executed the script")

    with patch.object(r, "eval", side_effect=execute_then_disconnect):
        with pytest.raises(ConnectionError):
            queue_state.requeue_stale_jobs(r, max_attempts=max_attempts, now=300.0)

    assert queue_state.requeue_stale_jobs(r, max_attempts=max_attempts, now=301.0) == {
        "requeued": 0, "acked_completed": 0, "dlq": 0,
    }
    destination = queue_state.DLQ_KEY if max_attempts == 1 else queue_state.JOBS_KEY
    assert r.lrange(destination, 0, -1) == [raw]
    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == []
    if max_attempts == 1:
        assert queue_state.is_completed(r, run_id)
        assert json.loads(r.get(f"run:{run_id}"))["outcome"] == "system_error"


def test_recovery_failed_destination_write_keeps_processing_job():
    r = fakeredis.FakeRedis(decode_responses=True)
    raw = json.dumps({"runId": "run_write_error"})
    r.lpush(queue_state.JOBS_KEY, raw)
    queue_state.claim_job(r, now=100.0)
    r.set(queue_state.JOBS_KEY, "wrong Redis type")

    with pytest.raises(ResponseError, match="WRONGTYPE"):
        queue_state.requeue_stale_jobs(r, now=300.0)

    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == [raw]
    assert r.hget(queue_state.LEASES_KEY, "run_write_error") == "100.0"
    r.delete(queue_state.JOBS_KEY)
    assert queue_state.requeue_stale_jobs(r, now=301.0)["requeued"] == 1
    assert r.lrange(queue_state.JOBS_KEY, 0, -1) == [raw]


def test_recovery_rechecks_lease_before_moving_job():
    r = fakeredis.FakeRedis(decode_responses=True)
    raw = json.dumps({"runId": "run_changed_lease"})
    r.lpush(queue_state.JOBS_KEY, raw)
    queue_state.claim_job(r, now=100.0)
    run_eval = r.eval

    def refresh_lease_then_execute(*args):
        r.hset(queue_state.LEASES_KEY, "run_changed_lease", "300.0")
        return run_eval(*args)

    with patch.object(r, "eval", side_effect=refresh_lease_then_execute):
        assert queue_state.requeue_stale_jobs(r, now=300.0)["requeued"] == 0

    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == [raw]
    assert r.lrange(queue_state.JOBS_KEY, 0, -1) == []


@pytest.mark.parametrize("raw", ["", "not JSON", "[]", '{"taskId":"fizzbuzz"}'])
def test_claim_moves_malformed_job_to_dlq(raw):
    r = fakeredis.FakeRedis(decode_responses=True)
    r.lpush(queue_state.JOBS_KEY, raw)
    assert queue_state.claim_job(r, now=100.0) is None
    assert r.lrange(queue_state.DLQ_KEY, 0, -1) == [raw]
    assert r.lrange(queue_state.PROCESSING_KEY, 0, -1) == []


def test_equivalent_inputs_paste_rawfile_zip_same_scoring_path():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None
    code = "def fizzbuzz(n):\n    return []\n"

    # Build a valid ZIP containing solution.py AND a malicious attempt to override tests/
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("solution.py", code)
        zf.writestr("tests/test_solution.py", "def test_fake(): assert True\n")
        zf.writestr("conftest.py", "# attempt override\n")
    extracted, reason = archive.extract_archive(buf.getvalue(), "zip")
    assert extracted is not None, reason
    assert "/workspace/solution.py" in extracted

    fake_result = render_runner.RunResult(
        exit_code=1,
        stdout="3 passed, 2 failed in 0.05s\n",
        stderr="",
        duration_ms=100,
        oom_killed=False,
        timed_out=False,
        runtime="render",
        isolation="render-microvm",
        sandbox_id="sbx-eq",
    )

    with patch("sandbox.render_runner.run", return_value=fake_result) as mock_run:
        res_paste = scorer.score_submission(code, task, project_files=None, backend="render")
        res_raw = scorer.score_submission(code, task, project_files={"/workspace/solution.py": code}, backend="render")
        res_zip = scorer.score_submission(code, task, project_files=extracted, backend="render")

    assert mock_run.call_count == 3
    assert res_paste["score"] == res_raw["score"] == res_zip["score"] == 0.6
    assert res_paste["passed"] == res_raw["passed"] == res_zip["passed"] == 3
    assert res_paste["total"] == res_raw["total"] == res_zip["total"] == 5

    # Verify platform test file was NEVER overridden by ZIP contents
    zip_call_extra = mock_run.call_args_list[2].kwargs["extra_files"]
    assert "test_fake" not in zip_call_extra["/workspace/tests/test_solution.py"]
    assert "/workspace/conftest.py" not in zip_call_extra


def test_invalid_zip_traversal_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.py", "print(1)\n")
    extracted, reason = archive.extract_archive(buf.getvalue(), "zip")
    assert extracted is None
    assert "traversal" in reason.lower()
