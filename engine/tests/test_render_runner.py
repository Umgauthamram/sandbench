"""Mocked unit tests for the Render Sandbox runner and scoring path."""
import shlex
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import config
from sandbox import render_runner
from scoring import registry as task_registry
from scoring import score as scorer


class _FakeSandboxObj:
    def __init__(self, sandbox_id: str = "sbx-test-123"):
        self.id = sandbox_id


class SandboxExecOutput:
    def __init__(self, stream: str, data: str):
        self.stream = stream
        self.data = data


class SandboxExecExit:
    def __init__(self, exit_code: int):
        self.exit_code = exit_code


class _FakeSandboxesAPI:
    def __init__(
        self,
        events=None,
        wait_error=None,
        create_error=None,
        exec_error=None,
    ):
        self.events = events if events is not None else [
            SandboxExecOutput("stdout", "5 passed in 0.12s\n"),
            SandboxExecExit(0),
        ]
        self.wait_error = wait_error
        self.create_error = create_error
        self.exec_error = exec_error
        self.call_order = []
        self.create_kwargs = None
        self.copied = []
        self.exec_calls = []
        self.terminated = []

    def create(self, **kwargs):
        self.call_order.append("create")
        self.create_kwargs = kwargs
        if self.create_error:
            raise self.create_error
        return _FakeSandboxObj("sbx-test-123")

    def wait_until_running(self, sandbox_id, timeout_seconds=60.0):
        self.call_order.append(("wait_until_running", sandbox_id))
        if self.wait_error:
            raise self.wait_error
        return _FakeSandboxObj(sandbox_id)

    def copy_to(self, sandbox_id, local_path, remote_path):
        self.call_order.append(("copy_to", remote_path))
        self.copied.append((sandbox_id, local_path, remote_path))

    def exec(self, sandbox_id, command):
        self.call_order.append(("exec", command))
        self.exec_calls.append((sandbox_id, command))
        if self.exec_error:
            raise self.exec_error
        for ev in self.events:
            yield ev

    def terminate(self, sandbox_id):
        self.call_order.append(("terminate", sandbox_id))
        self.terminated.append(sandbox_id)


class _FakeRenderClient:
    def __init__(self, api: _FakeSandboxesAPI):
        self.sandboxes = api


def test_render_runner_enforces_isolation_records_id_and_terminates(monkeypatch):
    monkeypatch.setattr(config, "RENDER_WORKSPACE_ID", "tea-123")
    monkeypatch.setattr(config, "RENDER_SANDBOX_IMAGE_ID", "img-123")
    monkeypatch.setattr(config, "RENDER_SANDBOX_GROUP_ID", "grp-123")
    monkeypatch.setattr(config, "RENDER_SANDBOX_TIMEOUT_SECONDS", 120)

    api = _FakeSandboxesAPI()
    recorded_ids = []

    def on_created(sb_id):
        api.call_order.append(("recorded", sb_id))
        recorded_ids.append(sb_id)

    res = render_runner.run(
        "def fizzbuzz(n): return []\n",
        language="python",
        extra_files={"/workspace/tests/test_solution.py": "def test_ok(): pass\n"},
        command=["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "/workspace/tests/"],
        timeout_seconds=15,
        client=_FakeRenderClient(api),
        on_sandbox_created=on_created,
    )

    assert res.exit_code == 0
    assert res.timed_out is False
    assert res.infra_error is False
    assert res.sandbox_id == "sbx-test-123"
    assert res.runtime == "render"
    assert res.isolation == "render-microvm"
    # Never fabricate Docker monitoring evidence
    assert res.fs_diff == []
    assert res.container_attrs == {}

    # Strict security posture on create()
    assert api.create_kwargs["network_policy"].type == "deny-all"
    assert api.create_kwargs["expose_ports"] == []
    assert api.create_kwargs["env"] == {}
    assert api.create_kwargs["wait"] is False
    assert api.create_kwargs["timeout_seconds"] == 120
    assert api.create_kwargs["sandbox_group_id"] == "grp-123"
    assert api.create_kwargs["image"] == "img-123"

    # Sandbox ID recorded BEFORE wait_until_running
    assert recorded_ids == ["sbx-test-123"]
    rec_idx = api.call_order.index(("recorded", "sbx-test-123"))
    wait_idx = api.call_order.index(("wait_until_running", "sbx-test-123"))
    assert rec_idx < wait_idx

    # Harness paths preserved
    remote_paths = [p for _, _, p in api.copied]
    assert "/workspace/solution.py" in remote_paths
    assert "/workspace/tests/test_solution.py" in remote_paths

    # Terminated in finally
    assert api.terminated == ["sbx-test-123"]


def test_render_runner_terminates_even_when_wait_fails():
    api = _FakeSandboxesAPI(wait_error=RuntimeError("readiness boom rnd_SECRET_TOKEN"))
    res = render_runner.run(
        "print('hi')\n",
        language="python",
        client=_FakeRenderClient(api),
    )

    assert res.infra_error is True
    assert res.sandbox_id == "sbx-test-123"
    assert "RuntimeError" in (res.error_message or "")
    assert "rnd_SECRET_TOKEN" not in (res.error_message or "")
    assert api.terminated == ["sbx-test-123"]


def test_render_runner_restores_snapshot_with_network_blocked(monkeypatch):
    monkeypatch.setattr(config, "RENDER_SANDBOX_IMAGE_ID", "")
    monkeypatch.setattr(config, "RENDER_SANDBOX_SNAPSHOT_ID", "snapshot-test")
    monkeypatch.setattr(config, "RENDER_SANDBOX_GROUP_ID", "group-test")
    api = _FakeSandboxesAPI()
    res = render_runner.run("pass\n", client=_FakeRenderClient(api))

    assert res.infra_error is False
    assert api.create_kwargs["snapshot_id"] == "snapshot-test"
    assert api.create_kwargs["sandbox_group_id"] == "group-test"
    assert "image" not in api.create_kwargs
    assert api.create_kwargs["network_policy"].type == "deny-all"
    assert api.terminated == ["sbx-test-123"]


def test_render_runner_handles_create_failure_without_terminate():
    api = _FakeSandboxesAPI(create_error=RuntimeError("quota exceeded rnd_SECRET_TOKEN"))
    res = render_runner.run(
        "print('hi')\n",
        language="python",
        client=_FakeRenderClient(api),
    )

    assert res.infra_error is True
    assert res.sandbox_id is None
    assert "RuntimeError" in (res.error_message or "")
    assert "rnd_SECRET_TOKEN" not in (res.error_message or "")
    assert api.terminated == []


def test_render_runner_caps_output(monkeypatch):
    monkeypatch.setattr(config, "SANDBOX_OUTPUT_CAP_BYTES", 1024)
    big_chunk = "A" * 5000
    api = _FakeSandboxesAPI(events=[
        SandboxExecOutput("stdout", big_chunk),
        SandboxExecOutput("stderr", big_chunk),
        SandboxExecExit(0),
    ])
    res = render_runner.run("print('x')\n", client=_FakeRenderClient(api))
    assert len(res.stdout.encode("utf-8")) <= 1024
    assert len(res.stderr.encode("utf-8")) <= 1024
    assert api.terminated == ["sbx-test-123"]


def test_render_runner_marks_missing_exit_code_as_infra_error():
    api = _FakeSandboxesAPI(events=[SandboxExecOutput("stdout", "partial output\n")])
    res = render_runner.run("print('x')\n", client=_FakeRenderClient(api))
    assert res.infra_error is True
    assert "without an exit code" in (res.error_message or "")
    assert api.terminated == ["sbx-test-123"]


def test_remote_command_stops_silent_process():
    remote_command = render_runner._build_remote_command(
        [sys.executable, "-c", "import time; time.sleep(30)"], 1
    )
    prefix = "cd /workspace && "
    assert remote_command.startswith(prefix)
    interpreter, *args = shlex.split(remote_command.removeprefix(prefix))
    assert interpreter == "python"
    result = subprocess.run([sys.executable, *args], capture_output=True, timeout=10)
    assert result.returncode == 124
    assert result.stdout == b""


def test_render_runner_classifies_command_timeout_and_terminates():
    api = _FakeSandboxesAPI(events=[SandboxExecExit(124)])
    res = render_runner.run("pass\n", timeout_seconds=1, client=_FakeRenderClient(api))
    assert res.timed_out is True
    assert res.infra_error is False
    assert api.terminated == ["sbx-test-123"]


def test_render_runner_classifies_transport_timeout_as_infrastructure_error():
    api = _FakeSandboxesAPI(exec_error=TimeoutError("transport failed"))
    res = render_runner.run("pass\n", client=_FakeRenderClient(api))
    assert res.timed_out is False
    assert res.infra_error is True
    assert api.terminated == ["sbx-test-123"]


def test_score_submission_render_fizzbuzz_5_of_5():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None

    fake_result = render_runner.RunResult(
        exit_code=0,
        stdout=".....                                                                    [100%]\n5 passed in 0.05s\n",
        stderr="",
        duration_ms=250,
        oom_killed=False,
        timed_out=False,
        runtime="render",
        isolation="render-microvm",
        sandbox_id="sbx-fb-pass",
    )

    with patch("sandbox.render_runner.run", return_value=fake_result) as mock_run:
        res = scorer.score_submission("def fizzbuzz(n): pass\n", task, backend="render")

    mock_run.assert_called_once()
    assert res["passed"] == 5
    assert res["total"] == 5
    assert res["score"] == 1.0
    assert res["infra_error"] is False
    assert res["flags"] == []
    assert res["sandbox_id"] == "sbx-fb-pass"


def test_score_submission_render_fizzbuzz_3_of_5():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None

    fake_result = render_runner.RunResult(
        exit_code=1,
        stdout="3 passed, 2 failed in 0.06s\n",
        stderr="",
        duration_ms=260,
        oom_killed=False,
        timed_out=False,
        runtime="render",
        isolation="render-microvm",
        sandbox_id="sbx-fb-fail",
    )

    with patch("sandbox.render_runner.run", return_value=fake_result):
        res = scorer.score_submission(task.broken_code, task, backend="render")

    assert res["passed"] == 3
    assert res["total"] == 5
    assert res["score"] == 0.6
    assert res["infra_error"] is False


def test_score_submission_render_infra_error_has_no_score():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None

    fake_result = render_runner.RunResult(
        exit_code=-1,
        stdout="",
        stderr="",
        duration_ms=100,
        oom_killed=False,
        timed_out=False,
        runtime="render",
        isolation="render-microvm",
        sandbox_id="sbx-err",
        infra_error=True,
        error_message="Render API 503",
    )

    with patch("sandbox.render_runner.run", return_value=fake_result):
        res = scorer.score_submission("def fizzbuzz(n): pass\n", task, backend="render")

    assert res["infra_error"] is True
    assert res["score"] is None
    assert res["error_message"] == "Render API 503"
