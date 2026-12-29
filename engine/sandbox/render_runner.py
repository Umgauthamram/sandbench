"""Render Sandboxes execution backend for SandBench.

Uses the official Render Python SDK (`render`) to run untrusted submissions
inside fresh, ephemeral Firecracker microVMs with:
  - deny-all outbound networking (`NetworkPolicy(type="deny-all")`)
  - no public ports (`expose_ports=[]`)
  - no injected credentials (`env={}`)
  - bounded output capture and execution timeout
  - backstop microVM lifetime (`timeout_seconds`)
  - sandbox ID recorded BEFORE waiting for readiness
  - guaranteed termination in `finally:`

Docker-specific monitoring evidence (`container_attrs`, `fs_diff`) is never
fabricated for Render runs.
"""
from __future__ import annotations

import logging
import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import config
from sandbox.runner import ISOLATION_RENDER, RunResult

logger = logging.getLogger(__name__)

# Run the deadline inside the sandbox so it also applies to a silent command.
# 124 is reserved for the wrapper; pytest's own exit codes are 0 through 6.
_TIMEOUT_EXIT_CODE = 124
_DEADLINE_SCRIPT = (
    "import subprocess, sys\n"
    "try:\n"
    "    result = subprocess.run(sys.argv[2:], timeout=int(sys.argv[1]))\n"
    "except subprocess.TimeoutExpired:\n"
    f"    sys.exit({_TIMEOUT_EXIT_CODE})\n"
    "sys.exit(result.returncode)\n"
)


class RenderConfigError(RuntimeError):
    """Raised when required Render Sandbox configuration is missing."""


def _validate_render_config() -> None:
    missing: List[str] = []
    if not config.RENDER_API_KEY:
        missing.append("RENDER_API_KEY")
    if not config.RENDER_WORKSPACE_ID:
        missing.append("RENDER_WORKSPACE_ID")
    if not (config.RENDER_SANDBOX_IMAGE_ID or config.RENDER_SANDBOX_SNAPSHOT_ID):
        missing.append("RENDER_SANDBOX_IMAGE_ID or RENDER_SANDBOX_SNAPSHOT_ID")
    if config.RENDER_SANDBOX_SNAPSHOT_ID and not config.RENDER_SANDBOX_GROUP_ID:
        missing.append("RENDER_SANDBOX_GROUP_ID")
    if missing:
        raise RenderConfigError(
            f"Missing required Render Sandbox setting(s): {', '.join(missing)}"
        )
    if config.RENDER_SANDBOX_IMAGE_ID and config.RENDER_SANDBOX_SNAPSHOT_ID:
        raise RenderConfigError("Configure either a Render sandbox image or a snapshot.")


def _create_default_client() -> Any:
    """Instantiate the official Render sync client."""
    from render import Render

    _validate_render_config()
    kwargs: Dict[str, Any] = {
        "token": config.RENDER_API_KEY,
        "owner_id": config.RENDER_WORKSPACE_ID,
    }
    if config.RENDER_SANDBOX_REGION:
        kwargs["region"] = config.RENDER_SANDBOX_REGION
    return Render(**kwargs)


def _make_deny_all_policy() -> Any:
    """Build a deny-all NetworkPolicy using the official SDK type."""
    from render.sandbox import NetworkPolicy

    return NetworkPolicy(type="deny-all")


def _append_capped(buf: List[str], current_bytes: int, chunk: str, cap: int) -> int:
    """Append chunk text while respecting the byte cap."""
    if current_bytes >= cap or not chunk:
        return current_bytes
    encoded = chunk.encode("utf-8", errors="replace")
    remaining = cap - current_bytes
    if len(encoded) <= remaining:
        buf.append(chunk)
        return current_bytes + len(encoded)
    buf.append(encoded[:remaining].decode("utf-8", errors="ignore"))
    return cap


def _build_remote_command(command: List[str], timeout_val: int) -> str:
    """Wrap a trusted command list with a shell-safe execution timeout."""
    argv = ["python", "-I", "-c", _DEADLINE_SCRIPT, str(timeout_val), *command]
    return f"cd /workspace && {shlex.join(argv)}"


def _write_staged_files(
    tmpdir: str,
    code: str,
    file_name: str,
    extra_files: Optional[Dict[str, str]],
) -> List[tuple[str, str]]:
    """Write submission and harness files to a temp dir.

    Returns list of (local_path, remote_path) tuples to copy into the sandbox.
    """
    mappings: List[tuple[str, str]] = []
    staged: Dict[str, str] = {f"/workspace/{file_name}": code}

    if extra_files:
        for remote_path, content in extra_files.items():
            norm = remote_path.replace("\\", "/")
            if not norm.startswith("/"):
                norm = f"/workspace/{norm.lstrip('/')}"
            staged[norm] = content

    for remote_path, content in sorted(staged.items()):
        # Map /workspace/foo/bar.py -> <tmpdir>/workspace/foo/bar.py
        rel = remote_path.lstrip("/")
        local_path = os.path.join(tmpdir, *rel.split("/"))
        Path(local_path).parent.mkdir(parents=True, exist_ok=True)
        with open(local_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        mappings.append((local_path, remote_path))

    return mappings


def run(
    code: str,
    language: str = "python",
    extra_files: Optional[Dict[str, str]] = None,
    command: Optional[List[str]] = None,
    timeout_seconds: Optional[int] = None,
    client: Any = None,
    on_sandbox_created: Optional[Callable[[str], None]] = None,
    run_id: Optional[str] = None,
    **_: Any,
) -> RunResult:
    """Execute code inside a fresh, deny-all Render Sandbox microVM.

    Args:
        code: Source code to execute.
        language: Language identifier (currently "python").
        extra_files: Mapping of absolute remote paths (e.g. /workspace/tests/...)
            to UTF-8 file contents.
        command: Trusted command list from the task definition.
        timeout_seconds: Wall-clock execution cap (clamped to [1, 60]).
        client: Optional pre-built Render client (for unit tests).
        on_sandbox_created: Optional callback invoked with sandbox_id immediately
            after creation and BEFORE waiting for readiness.
    """
    lang = (language or "python").lower()
    if lang != "python":
        return RunResult(
            exit_code=-1,
            stdout="",
            stderr=f"Unsupported language for Render Sandbox backend: {lang}",
            duration_ms=0,
            oom_killed=False,
            timed_out=False,
            fs_diff=[],
            container_attrs={},
            runtime="render",
            isolation=ISOLATION_RENDER,
            isolation_note="Render Sandbox backend currently supports Python only.",
            infra_error=True,
            error_message=f"Unsupported language for Render Sandbox backend: {lang}",
        )

    configured_timeout = config.SANDBOX_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    exec_timeout = min(max(1, int(configured_timeout)), 60)

    output_cap = max(1024, int(config.SANDBOX_OUTPUT_CAP_BYTES))
    file_name = "solution.py"
    run_cmd = command if command is not None else ["python", f"/workspace/{file_name}"]

    start_time = time.perf_counter()
    sandbox_setup_ms: Optional[int] = None
    exec_ms: Optional[int] = None
    sandbox_id: Optional[str] = None
    sandboxes = None
    stdout_parts: List[str] = []
    stderr_parts: List[str] = []
    stdout_bytes = 0
    stderr_bytes = 0
    exit_code = -1
    timed_out = False
    infra_error = False
    error_message: Optional[str] = None
    run_tag = run_id or "unknown"

    try:
        render_client = client if client is not None else _create_default_client()
        sandboxes = render_client.sandboxes

        create_kwargs: Dict[str, Any] = {
            "owner_id": config.RENDER_WORKSPACE_ID or None,
            "timeout_seconds": max(60, int(config.RENDER_SANDBOX_TIMEOUT_SECONDS)),
            "network_policy": _make_deny_all_policy(),
            "expose_ports": [],
            "env": {},
            "wait": False,
        }
        if config.RENDER_SANDBOX_SNAPSHOT_ID:
            create_kwargs["snapshot_id"] = config.RENDER_SANDBOX_SNAPSHOT_ID
        elif config.RENDER_SANDBOX_IMAGE_ID:
            create_kwargs["image"] = config.RENDER_SANDBOX_IMAGE_ID
        if config.RENDER_SANDBOX_GROUP_ID:
            create_kwargs["sandbox_group_id"] = config.RENDER_SANDBOX_GROUP_ID
        if config.RENDER_SANDBOX_PLAN:
            create_kwargs["plan"] = config.RENDER_SANDBOX_PLAN
        if config.RENDER_SANDBOX_REGION:
            create_kwargs["region"] = config.RENDER_SANDBOX_REGION

        sandbox = sandboxes.create(**create_kwargs)
        sandbox_id = getattr(sandbox, "id", None)
        if not sandbox_id:
            raise RuntimeError("Render sandbox creation returned no sandbox ID")

        # Record the sandbox ID BEFORE waiting for readiness so it can always
        # be audited or cleaned up if the worker stops or readiness times out.
        logger.info("run_id=%s created Render sandbox %s (waiting for running state)", run_tag, sandbox_id)
        if on_sandbox_created is not None:
            try:
                on_sandbox_created(sandbox_id)
            except Exception as cb_err:
                logger.warning("run_id=%s on_sandbox_created callback failed for %s: %s", run_tag, sandbox_id, cb_err)

        sandboxes.wait_until_running(
            sandbox_id,
            timeout_seconds=float(config.RENDER_SANDBOX_WAIT_SECONDS),
        )

        # Stage and upload submission + trusted harness files.
        with tempfile.TemporaryDirectory() as tmpdir:
            mappings = _write_staged_files(tmpdir, code, file_name, extra_files)
            for local_path, remote_path in mappings:
                sandboxes.copy_to(sandbox_id, local_path, remote_path)

        sandbox_setup_ms = int((time.perf_counter() - start_time) * 1000)

        # The command wrapper enforces the deadline independently of this stream.
        remote_cmd = _build_remote_command(run_cmd, exec_timeout)
        saw_exit = False
        exec_started = time.perf_counter()

        for event in sandboxes.exec(sandbox_id, remote_cmd):
            event_type = type(event).__name__
            if hasattr(event, "exit_code") and event_type == "SandboxExecExit":
                exit_code = int(event.exit_code)
                saw_exit = True
            elif hasattr(event, "data") and hasattr(event, "stream"):
                stream_name = str(event.stream).lower()
                chunk = str(event.data)
                if stream_name == "stderr":
                    stderr_bytes = _append_capped(stderr_parts, stderr_bytes, chunk, output_cap)
                else:
                    stdout_bytes = _append_capped(stdout_parts, stdout_bytes, chunk, output_cap)
            elif hasattr(event, "exit_code"):
                exit_code = int(event.exit_code)
                saw_exit = True
            elif hasattr(event, "data"):
                stdout_bytes = _append_capped(stdout_parts, stdout_bytes, str(event.data), output_cap)

        exec_ms = int((time.perf_counter() - exec_started) * 1000)
        timed_out = saw_exit and exit_code == _TIMEOUT_EXIT_CODE
        if not saw_exit:
            infra_error = True
            error_message = "Render sandbox command ended without an exit code"

    except Exception as exc:
        infra_error = True
        # Never expose raw provider exception payloads/secrets in user-facing errors.
        exc_type = type(exc).__name__
        error_message = f"Render sandbox error ({exc_type})"
        logger.error("run_id=%s Render sandbox infrastructure failure (sandbox_id=%s, type=%s)", run_tag, sandbox_id, exc_type)
    finally:
        if sandbox_id and sandboxes is not None:
            try:
                sandboxes.terminate(sandbox_id)
                logger.info("run_id=%s terminated Render sandbox %s", run_tag, sandbox_id)
            except Exception as term_err:
                logger.warning("run_id=%s failed to terminate Render sandbox %s: %s", run_tag, sandbox_id, term_err)

    duration_ms = int((time.perf_counter() - start_time) * 1000)
    stdout = "".join(stdout_parts)
    stderr = "".join(stderr_parts)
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
        runtime="render",
        isolation=ISOLATION_RENDER,
        isolation_note="Render Sandbox Firecracker microVM (deny-all network, no public ports, no credentials).",
        sandbox_id=sandbox_id,
        infra_error=infra_error,
        error_message=error_message,
        sandbox_setup_ms=sandbox_setup_ms,
        exec_ms=exec_ms,
    )
