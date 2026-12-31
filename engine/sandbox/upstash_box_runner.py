"""Upstash Box execution backend for SandBench.

Uses the official `upstash-box` Python SDK to run untrusted submissions inside
fresh, short-lived `EphemeralBox` containers with:
  - deny-all outbound networking (`network_policy={"mode": "deny-all"}`)
  - no injected credentials (`env={}`)
  - bounded output capture and in-sandbox execution timeout
  - TTL backstop for worker interruption
  - box ID recorded immediately after creation
  - guaranteed deletion in `finally:`

Docker-specific monitoring evidence (`container_attrs`, `fs_diff`) is never
fabricated for Upstash Box runs.
"""
from __future__ import annotations

import logging
import posixpath
import shlex
import time
from typing import Any, Callable, Dict, List, Optional

import config
from sandbox.runner import ISOLATION_UPSTASH_BOX, RunResult

logger = logging.getLogger(__name__)

# Reserved exit code for the in-box deadline wrapper; pytest exits 0..6.
_TIMEOUT_EXIT_CODE = 124
_DEADLINE_SCRIPT = (
    "import subprocess, sys\n"
    "try:\n"
    "    result = subprocess.run(sys.argv[2:], timeout=int(sys.argv[1]))\n"
    "except subprocess.TimeoutExpired:\n"
    f"    sys.exit({_TIMEOUT_EXIT_CODE})\n"
    "sys.exit(result.returncode)\n"
)


class UpstashBoxConfigError(RuntimeError):
    """Raised when required Upstash Box configuration is missing."""


def _validate_config() -> None:
    if not config.UPSTASH_BOX_API_KEY:
        raise UpstashBoxConfigError(
            "Missing required Upstash Box setting: UPSTASH_BOX_API_KEY"
        )


def _cap_text(text: str, cap_bytes: int) -> str:
    if not text:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= cap_bytes:
        return text
    return encoded[:cap_bytes].decode("utf-8", errors="ignore")


def _build_remote_command(command: List[str], timeout_val: int) -> str:
    argv = ["python", "-I", "-c", _DEADLINE_SCRIPT, str(timeout_val), *command]
    return f"mkdir -p /workspace && cd /workspace && {shlex.join(argv)}"


def _create_box(box_cls: Any, exec_timeout: int) -> Any:
    _validate_config()
    ttl = max(60, int(config.UPSTASH_BOX_TTL_SECONDS))
    network_policy = {"mode": "deny-all"}
    timeout_ms = float(max(exec_timeout + 30, 60) * 1000)
    if config.UPSTASH_BOX_SNAPSHOT_ID:
        return box_cls.from_snapshot(
            config.UPSTASH_BOX_SNAPSHOT_ID,
            api_key=config.UPSTASH_BOX_API_KEY,
            size=config.UPSTASH_BOX_SIZE or "small",
            ttl=ttl,
            env={},
            network_policy=network_policy,
            timeout=timeout_ms,
        )
    return box_cls.create(
        api_key=config.UPSTASH_BOX_API_KEY,
        runtime=config.UPSTASH_BOX_RUNTIME or "python",
        size=config.UPSTASH_BOX_SIZE or "small",
        ttl=ttl,
        env={},
        network_policy=network_policy,
        timeout=timeout_ms,
    )


def run(
    code: str,
    language: str = "python",
    extra_files: Optional[Dict[str, str]] = None,
    command: Optional[List[str]] = None,
    timeout_seconds: Optional[int] = None,
    box_cls: Any = None,
    on_sandbox_created: Optional[Callable[[str], None]] = None,
    run_id: Optional[str] = None,
    **_: Any,
) -> RunResult:
    """Execute code inside a fresh, deny-all Upstash EphemeralBox."""
    lang = (language or "python").lower()
    if lang != "python":
        return RunResult(
            exit_code=-1,
            stdout="",
            stderr=f"Unsupported language for Upstash Box backend: {lang}",
            duration_ms=0,
            oom_killed=False,
            timed_out=False,
            fs_diff=[],
            container_attrs={},
            runtime="upstash_box",
            isolation=ISOLATION_UPSTASH_BOX,
            isolation_note="Upstash Box backend currently supports Python only.",
            infra_error=True,
            error_message=f"Unsupported language for Upstash Box backend: {lang}",
        )

    configured_timeout = config.SANDBOX_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    exec_timeout = min(max(1, int(configured_timeout)), 60)
    output_cap = max(1024, int(config.SANDBOX_OUTPUT_CAP_BYTES))
    file_name = "solution.py"
    run_cmd = command if command is not None else ["python", f"/workspace/{file_name}"]
    run_tag = run_id or "unknown"

    start_time = time.perf_counter()
    sandbox_setup_ms: Optional[int] = None
    exec_ms: Optional[int] = None
    box = None
    box_id: Optional[str] = None
    stdout = ""
    stderr = ""
    exit_code = -1
    timed_out = False
    infra_error = False
    error_message: Optional[str] = None

    try:
        if box_cls is None:
            from upstash_box import EphemeralBox
            box_cls = EphemeralBox

        box = _create_box(box_cls, exec_timeout)
        box_id = getattr(box, "id", None)
        if not box_id:
            raise RuntimeError("Upstash Box creation returned no box ID")

        logger.info("run_id=%s created Upstash Box %s", run_tag, box_id)
        if on_sandbox_created is not None:
            try:
                on_sandbox_created(box_id)
            except Exception as cb_err:
                logger.warning("run_id=%s on_sandbox_created callback failed for %s: %s", run_tag, box_id, cb_err)

        # Stage submission and trusted harness files inside /workspace.
        staged: Dict[str, str] = {f"/workspace/{file_name}": code}
        if extra_files:
            for remote_path, content in extra_files.items():
                norm = remote_path.replace("\\", "/")
                if not norm.startswith("/"):
                    norm = f"/workspace/{norm.lstrip('/')}"
                staged[norm] = content

        created_dirs = set()
        for remote_path in sorted(staged):
            parent = posixpath.dirname(remote_path)
            if parent and parent not in created_dirs:
                box.files.mkdir(parent, recursive=True)
                created_dirs.add(parent)
            box.files.write(path=remote_path, content=staged[remote_path])

        sandbox_setup_ms = int((time.perf_counter() - start_time) * 1000)

        remote_cmd = _build_remote_command(run_cmd, exec_timeout)
        exec_started = time.perf_counter()
        exec_run = box.exec.command(remote_cmd)
        exec_ms = int((time.perf_counter() - exec_started) * 1000)

        exit_code = int(exec_run.exit_code) if exec_run.exit_code is not None else -1
        stdout = _cap_text(str(getattr(exec_run, "stdout", "") or ""), output_cap)
        stderr = _cap_text(str(getattr(exec_run, "stderr", "") or ""), output_cap)
        timed_out = exit_code == _TIMEOUT_EXIT_CODE

    except Exception as exc:
        infra_error = True
        exc_type = type(exc).__name__
        error_message = f"Upstash Box error ({exc_type})"
        logger.error("run_id=%s Upstash Box infrastructure failure (box_id=%s, type=%s)", run_tag, box_id, exc_type)
    finally:
        if box is not None:
            try:
                box.delete()
                logger.info("run_id=%s deleted Upstash Box %s", run_tag, box_id)
            except Exception as del_err:
                logger.warning("run_id=%s failed to delete Upstash Box %s: %s", run_tag, box_id, del_err)
                try:
                    box.close()
                except Exception:
                    pass

    duration_ms = int((time.perf_counter() - start_time) * 1000)
    if timed_out and "timed out" not in stderr.lower():
        stderr = (stderr + f"\n[sandbox] execution timed out after {exec_timeout}s").strip()

    return RunResult(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration_ms,
        oom_killed=False,
        timed_out=timed_out,
        fs_diff=[],          # Never fabricate Docker filesystem diff evidence.
        container_attrs={},  # Never fabricate Docker container inspection attrs.
        runtime="upstash_box",
        isolation=ISOLATION_UPSTASH_BOX,
        isolation_note="Upstash Box ephemeral container (deny-all network, no credentials).",
        sandbox_id=box_id,
        infra_error=infra_error,
        error_message=error_message,
        sandbox_setup_ms=sandbox_setup_ms,
        exec_ms=exec_ms,
    )
