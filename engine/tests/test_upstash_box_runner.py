"""Mocked unit tests for the Upstash Box sandbox backend."""
from types import SimpleNamespace
from unittest.mock import patch

import config
from sandbox import upstash_box_runner
from scoring import registry as task_registry
from scoring import score as scorer


class _FakeFiles:
    def __init__(self):
        self.dirs = []
        self.written = {}

    def mkdir(self, path, recursive=True):
        self.dirs.append((path, recursive))

    def write(self, *, path, content, encoding=None):
        self.written[path] = content


class _FakeExec:
    def __init__(self, exit_code=0, stdout="ok\n", stderr="", error=None):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.error = error
        self.commands = []

    def command(self, cmd):
        self.commands.append(cmd)
        if self.error:
            raise self.error
        return SimpleNamespace(exit_code=self.exit_code, stdout=self.stdout, stderr=self.stderr)


class _FakeBox:
    def __init__(self, box_id="box-test-123", exec_api=None):
        self.id = box_id
        self.files = _FakeFiles()
        self.exec = exec_api or _FakeExec()
        self.deleted = False
        self.closed = False

    def delete(self):
        self.deleted = True

    def close(self):
        self.closed = True


def _make_fake_box_cls(box: _FakeBox, recorded_kwargs: dict, create_error=None):
    class _FakeEphemeralBox:
        @staticmethod
        def create(**kwargs):
            recorded_kwargs.update(kwargs)
            recorded_kwargs["_method"] = "create"
            if create_error:
                raise create_error
            return box

        @staticmethod
        def from_snapshot(snapshot_id, **kwargs):
            recorded_kwargs.update(kwargs)
            recorded_kwargs["_method"] = "from_snapshot"
            recorded_kwargs["_snapshot_id"] = snapshot_id
            if create_error:
                raise create_error
            return box

    return _FakeEphemeralBox


def test_upstash_box_runner_enforces_isolation_and_deletes(monkeypatch):
    monkeypatch.setattr(config, "UPSTASH_BOX_API_KEY", "ubox_TEST_KEY")
    monkeypatch.setattr(config, "UPSTASH_BOX_SNAPSHOT_ID", "")
    monkeypatch.setattr(config, "UPSTASH_BOX_RUNTIME", "python")
    monkeypatch.setattr(config, "UPSTASH_BOX_SIZE", "small")
    monkeypatch.setattr(config, "UPSTASH_BOX_TTL_SECONDS", 120)

    box = _FakeBox()
    kwargs = {}
    recorded_ids = []

    res = upstash_box_runner.run(
        "def fizzbuzz(n): return []\n",
        language="python",
        extra_files={"/workspace/tests/test_solution.py": "def test_ok(): pass\n"},
        command=["python", "-m", "pytest", "-q", "/workspace/tests/"],
        timeout_seconds=15,
        box_cls=_make_fake_box_cls(box, kwargs),
        on_sandbox_created=recorded_ids.append,
        run_id="run_ub_1",
    )

    assert res.exit_code == 0
    assert res.infra_error is False
    assert res.timed_out is False
    assert res.sandbox_id == "box-test-123"
    assert res.runtime == "upstash_box"
    assert res.isolation == "upstash-box-container"
    assert res.fs_diff == []
    assert res.container_attrs == {}
    assert isinstance(res.sandbox_setup_ms, int)
    assert isinstance(res.exec_ms, int)

    assert kwargs["_method"] == "create"
    assert kwargs["network_policy"] == {"mode": "deny-all"}
    assert kwargs["env"] == {}
    assert kwargs["ttl"] == 120
    assert kwargs["timeout"] == 60000.0
    assert recorded_ids == ["box-test-123"]
    assert "/workspace/solution.py" in box.files.written
    assert "/workspace/tests/test_solution.py" in box.files.written
    assert box.deleted is True


def test_upstash_box_runner_timeout_exit_code_124(monkeypatch):
    monkeypatch.setattr(config, "UPSTASH_BOX_API_KEY", "ubox_TEST_KEY")
    monkeypatch.setattr(config, "UPSTASH_BOX_SNAPSHOT_ID", "")
    box = _FakeBox(exec_api=_FakeExec(exit_code=124, stdout="", stderr=""))
    kwargs = {}

    res = upstash_box_runner.run("while True: pass\n", box_cls=_make_fake_box_cls(box, kwargs))
    assert res.timed_out is True
    assert res.infra_error is False
    assert "timed out" in res.stderr.lower()
    assert box.deleted is True


def test_upstash_box_runner_redacts_errors_and_deletes(monkeypatch):
    monkeypatch.setattr(config, "UPSTASH_BOX_API_KEY", "ubox_TEST_KEY")
    monkeypatch.setattr(config, "UPSTASH_BOX_SNAPSHOT_ID", "")
    box = _FakeBox(exec_api=_FakeExec(error=RuntimeError("boom ubox_SECRET_TOKEN")))
    kwargs = {}

    res = upstash_box_runner.run("print('hi')\n", box_cls=_make_fake_box_cls(box, kwargs))
    assert res.infra_error is True
    assert "RuntimeError" in (res.error_message or "")
    assert "ubox_SECRET_TOKEN" not in (res.error_message or "")
    assert box.deleted is True


def test_score_submission_dispatches_to_upstash_box():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None

    fake_result = upstash_box_runner.RunResult(
        exit_code=0,
        stdout="5 passed in 0.05s\n",
        stderr="",
        duration_ms=400,
        oom_killed=False,
        timed_out=False,
        runtime="upstash_box",
        isolation="upstash-box-container",
        sandbox_id="box-fb-1",
        sandbox_setup_ms=250,
        exec_ms=110,
    )

    with patch("sandbox.upstash_box_runner.run", return_value=fake_result) as mock_run:
        res = scorer.score_submission("def fizzbuzz(n): pass\n", task, backend="upstash_box", run_id="run_ub_fb")

    mock_run.assert_called_once()
    assert res["passed"] == 5
    assert res["total"] == 5
    assert res["score"] == 1.0
    assert res["flags"] == []
    assert res["sandbox_id"] == "box-fb-1"
    assert res["timings"]["sandbox_setup_ms"] == 250
