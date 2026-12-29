"""Unit tests for operational phase timings and run_id correlation."""
from datetime import datetime, timezone
from unittest.mock import patch

import worker
from sandbox import render_runner
from scoring import registry as task_registry
from scoring import score as scorer


class _FakeSandboxObj:
    def __init__(self, sandbox_id: str = "sbx-timing-1"):
        self.id = sandbox_id


class SandboxExecOutput:
    def __init__(self, stream: str, data: str):
        self.stream = stream
        self.data = data


class SandboxExecExit:
    def __init__(self, exit_code: int):
        self.exit_code = exit_code


class _FakeSandboxesAPI:
    def create(self, **kwargs):
        return _FakeSandboxObj()

    def wait_until_running(self, sandbox_id, timeout_seconds=60.0):
        return _FakeSandboxObj(sandbox_id)

    def copy_to(self, sandbox_id, local_path, remote_path):
        pass

    def exec(self, sandbox_id, command):
        yield SandboxExecOutput("stdout", "ok\n")
        yield SandboxExecExit(0)

    def terminate(self, sandbox_id):
        pass


class _FakeRenderClient:
    def __init__(self):
        self.sandboxes = _FakeSandboxesAPI()


def test_compute_queue_wait_ms():
    now = datetime(2026, 12, 30, 0, 30, 5, tzinfo=timezone.utc)
    assert worker._compute_queue_wait_ms({"startedAt": "2026-12-30T00:30:02Z"}, now_utc=now) == 3000
    assert worker._compute_queue_wait_ms({}, now_utc=now) is None
    assert worker._compute_queue_wait_ms({"startedAt": "not-a-timestamp"}, now_utc=now) is None
    assert worker._compute_queue_wait_ms(None, now_utc=now) is None
    # Future clock skew clamps to 0
    assert worker._compute_queue_wait_ms({"startedAt": "2026-12-30T00:30:10Z"}, now_utc=now) == 0


def test_render_runner_populates_setup_and_exec_timings():
    res = render_runner.run(
        "print('hi')\n",
        language="python",
        client=_FakeRenderClient(),
        run_id="run_timing_1",
    )
    assert res.infra_error is False
    assert isinstance(res.sandbox_setup_ms, int)
    assert res.sandbox_setup_ms >= 0
    assert isinstance(res.exec_ms, int)
    assert res.exec_ms >= 0
    assert res.duration_ms >= 0


def test_score_submission_returns_timings_and_forwards_run_id():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None

    fake_result = render_runner.RunResult(
        exit_code=0,
        stdout="5 passed in 0.05s\n",
        stderr="",
        duration_ms=500,
        oom_killed=False,
        timed_out=False,
        runtime="render",
        isolation="render-microvm",
        sandbox_id="sbx-t",
        sandbox_setup_ms=320,
        exec_ms=140,
    )

    with patch("sandbox.render_runner.run", return_value=fake_result) as mock_run:
        res = scorer.score_submission("def fizzbuzz(n): pass\n", task, backend="render", run_id="run_abc")

    assert mock_run.call_args.kwargs["run_id"] == "run_abc"
    assert res["timings"] == {
        "sandbox_setup_ms": 320,
        "exec_ms": 140,
        "total_ms": 500,
    }
