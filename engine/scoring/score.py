"""Benchmark scoring engine for SandBench.

Runs the task's hidden test suite against a user submission INSIDE
a hardened sandbox container and computes a [0.0, 1.0] fraction score.
"""
import logging
import os
import re
from typing import Any, Dict, Optional

from scoring.registry import Task
from scoring import trusted_report
from sandbox import runner, monitor
import config

logger = logging.getLogger(__name__)

# Regex to parse pytest -q summary line, e.g. "3 passed, 2 failed in 0.12s"
_PYTEST_SUMMARY_RE = re.compile(
    r"(?:(\d+)\s+passed)?"
    r"(?:,?\s*(\d+)\s+failed)?"
    r"(?:,?\s*(\d+)\s+error)?"
)


def _parse_pytest_fraction(output: str) -> Dict[str, Any]:
    """Parse pytest -q output and return {score, passed, total}.

    Looks for the summary line pattern in the output. Falls back to 0.0
    if no recognizable summary is found.
    """
    passed = 0
    failed = 0
    errors = 0

    # Scan lines from the end for the summary
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line:
            continue

        # Match patterns like "5 passed", "3 passed, 2 failed", "1 error"
        p = re.search(r"(\d+)\s+passed", line)
        f = re.search(r"(\d+)\s+failed", line)
        e = re.search(r"(\d+)\s+error", line)

        if p or f or e:
            passed = int(p.group(1)) if p else 0
            failed = int(f.group(1)) if f else 0
            errors = int(e.group(1)) if e else 0
            break

    total = passed + failed + errors
    if total == 0:
        return {"score": 0.0, "passed": 0, "total": 0}

    score = max(0.0, min(1.0, passed / total))
    return {"score": score, "passed": passed, "total": total}


def score_submission(
    code: str,
    task: Task,
    project_files: Optional[Dict[str, str]] = None,
    backend: Optional[str] = None,
    on_sandbox_created=None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the task's hidden test suite against the submission and score it.

    Args:
        code: The user-submitted source code.
        task: The Task definition (includes test_command, tests_dir, etc.).
        project_files: Optional dictionary mapping container absolute paths to their file content string.

    Returns:
        Dictionary with keys: score (float 0-1), passed (int), total (int),
        raw_output (str, truncated to 4000 chars).
        On any failure returns score 0.0 with an error note.
    """
    try:
        # Build extra_files: map each file under task.tests_dir into
        # /workspace/tests/<relative_path>
        extra_files: Dict[str, str] = {}
        tests_dir = task.tests_dir

        if tests_dir.is_dir():
            for root, dirs, files in os.walk(tests_dir):
                # Prune __pycache__ directories
                if "__pycache__" in dirs:
                    dirs.remove("__pycache__")
                for fname in files:
                    if fname.endswith(".pyc") or fname.endswith(".pyo"):
                        continue
                    file_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(file_path, tests_dir)
                    # Normalize path separators for the container (Linux)
                    container_path = "/workspace/tests/" + rel_path.replace("\\", "/")
                    with open(file_path, "r", encoding="utf-8") as f:
                        extra_files[container_path] = f.read()
        else:
            logger.warning("Tests directory not found for task %s: %s", task.id, tests_dir)
            return {
                "score": 0.0,
                "passed": 0,
                "total": 0,
                "raw_output": f"Tests directory not found: {tests_dir}",
            }

        # Load any predefined workspace files (for repo-repair tasks)
        task_dir = tests_dir.parent
        workspace_dir = task_dir / "workspace"
        if workspace_dir.is_dir():
            for root, dirs, files in os.walk(workspace_dir):
                if "__pycache__" in dirs:
                    dirs.remove("__pycache__")
                for fname in files:
                    if fname.endswith(".pyc") or fname.endswith(".pyo"):
                        continue
                    file_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(file_path, workspace_dir)
                    container_path = "/workspace/" + rel_path.replace("\\", "/")
                    with open(file_path, "r", encoding="utf-8") as f:
                        extra_files[container_path] = f.read()

        # Route candidate code to the correct entrypoint
        entrypoint_path = f"/workspace/{task.entrypoint}"
        extra_files[entrypoint_path] = code

        # Merge user files into extra_files, protecting against test override
        if project_files:
            if entrypoint_path in project_files:
                code = project_files[entrypoint_path]
                extra_files[entrypoint_path] = code

            ignored_configs = {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml"}

            for k, v in project_files.items():
                normalized_k = k.replace("\\", "/").strip("/")
                parts = normalized_k.split("/")
                # Prevent cheat: if the path resides in tests/ (e.g. workspace/tests/...)
                if len(parts) > 1 and parts[0] == "workspace" and parts[1] == "tests":
                    logger.warning("User-submitted file attempts to override tests directory: %s", k)
                    continue
                
                # Conftest / Pytest-config cheat guard
                basename = parts[-1] if parts else ""
                if basename in ignored_configs:
                    logger.warning("[scoring] ignored uploaded config file: %s", basename)
                    continue
                
                extra_files[k] = v

        if not extra_files:
            logger.warning("No test files found for task %s", task.id)
            return {
                "score": 0.0,
                "passed": 0,
                "total": 0,
                "raw_output": "No test files found",
            }

        logger.info(
            "Scoring submission for task %s: %d test file(s), command=%s",
            task.id, len(extra_files), task.test_command,
        )

        # Use our built golden python image so pytest is available inside the offline sandbox
        image = "sandbench/python:golden" if task.language.lower() == "python" else None

        # Remove --tb=no to ensure traceback is printed for the security monitor
        base_cmd = [arg for arg in task.test_command if not arg.startswith("--tb=")]
        use_trusted_report = task.language.lower() == "python" and "pytest" in base_cmd
        nonce = trusted_report.generate_nonce() if use_trusted_report else ""
        expected_tests = (
            trusted_report.collect_expected_tests(tests_dir)
            if use_trusted_report
            else []
        )
        run_cmd = (
            trusted_report.build_trusted_pytest_command(base_cmd, nonce)
            if use_trusted_report
            else base_cmd
        )

        # Retrieve resource overrides from task if present
        timeout_override = None
        mem_override = None
        cpus_override = None
        if getattr(task, "resource_overrides", None):
            timeout_override = task.resource_overrides.timeout_seconds
            mem_override = task.resource_overrides.mem_limit
            cpus_override = task.resource_overrides.cpus

        effective_backend = (backend or config.SANDBOX_BACKEND or "docker").strip().lower()

        # Run the test suite inside a fresh isolated sandbox
        if effective_backend == "render":
            from sandbox import render_runner

            run_res = render_runner.run(
                code,
                task.language,
                extra_files=extra_files,
                command=run_cmd,
                timeout_seconds=timeout_override,
                on_sandbox_created=on_sandbox_created,
                run_id=run_id,
            )
        elif effective_backend == "upstash_box":
            from sandbox import upstash_box_runner

            run_res = upstash_box_runner.run(
                code,
                task.language,
                extra_files=extra_files,
                command=run_cmd,
                timeout_seconds=timeout_override,
                on_sandbox_created=on_sandbox_created,
                run_id=run_id,
            )
        else:
            run_res = runner.run(
                code,
                task.language,
                image=image,
                extra_files=extra_files,
                command=run_cmd,
                timeout_seconds=timeout_override,
                mem_limit=mem_override,
                cpus=cpus_override,
            )

        # Combine stdout + stderr for parsing; strip internal report framing
        # before storing user-visible raw_output so the nonce never leaks.
        combined_output = (run_res.stdout + "\n" + run_res.stderr).strip()
        visible_output = (
            trusted_report.strip_report_lines(combined_output, nonce)
            if use_trusted_report
            else combined_output
        )
        truncated = visible_output[:4000]

        timings = {
            "sandbox_setup_ms": getattr(run_res, "sandbox_setup_ms", None),
            "exec_ms": getattr(run_res, "exec_ms", None),
            "total_ms": run_res.duration_ms,
        }

        if getattr(run_res, "infra_error", False):
            return {
                "score": None,
                "passed": 0,
                "total": 0,
                "raw_output": truncated,
                "infra_error": True,
                "timed_out": False,
                "error_message": getattr(run_res, "error_message", None) or "Sandbox infrastructure error",
                "exit_code": run_res.exit_code,
                "duration_ms": run_res.duration_ms,
                "timings": timings,
                "sandbox_id": getattr(run_res, "sandbox_id", None),
                "isolation": {
                    "runtime": run_res.runtime,
                    "level": run_res.isolation,
                    "note": run_res.isolation_note,
                },
                "flags": [],
            }

        if run_res.timed_out:
            return {
                "score": 0.0,
                "passed": 0,
                "total": 0,
                "raw_output": truncated,
                "infra_error": False,
                "timed_out": True,
                "error_message": getattr(run_res, "error_message", None) or "Execution timed out",
                "exit_code": run_res.exit_code,
                "duration_ms": run_res.duration_ms,
                "timings": timings,
                "sandbox_id": getattr(run_res, "sandbox_id", None),
                "isolation": {
                    "runtime": run_res.runtime,
                    "level": run_res.isolation,
                    "note": run_res.isolation_note,
                },
                "flags": [],
            }

        parsed_trusted = (
            trusted_report.parse_trusted_report(
                combined_output,
                nonce,
                expected_tests=expected_tests,
            )
            if use_trusted_report
            else None
        )
        if parsed_trusted is not None:
            result = parsed_trusted
        elif use_trusted_report and "__SB_REPORT_" in combined_output:
            # A report marker was attempted but failed nonce/JSON validation.
            result = {
                "score": 0.0,
                "passed": 0,
                "total": len(expected_tests),
                "score_source": "invalid_report",
            }
        else:
            result = _parse_pytest_fraction(visible_output)
            result["score_source"] = "legacy_output_parse"
        result["raw_output"] = truncated
        result["infra_error"] = False
        result["timed_out"] = False
        result["exit_code"] = run_res.exit_code
        result["duration_ms"] = run_res.duration_ms
        result["timings"] = timings
        result["sandbox_id"] = getattr(run_res, "sandbox_id", None)

        # Record which isolation boundary produced this score. A verdict is only
        # as trustworthy as the sandbox behind it, so it travels with the result.
        result["isolation"] = {
            "runtime": run_res.runtime,
            "level": run_res.isolation,
            "note": run_res.isolation_note,
        }

        # Collect runtime security flags ONLY for Docker runs; never fabricate
        # Docker-specific monitoring evidence for remote sandbox backends.
        if effective_backend in ("render", "upstash_box"):
            result["flags"] = []
        else:
            result["flags"] = monitor.collect(
                run_res.container_attrs,
                run_res.fs_diff,
                run_res.stdout,
                run_res.stderr,
                run_res.timed_out,
            )

        logger.info(
            "Scoring result for task %s: %d/%d passed, score=%.2f (backend=%s)",
            task.id, result["passed"], result["total"], result["score"], effective_backend,
        )
        return result

    except Exception as exc:
        logger.exception("Scoring failed for task %s: %s", task.id, exc)
        return {
            "score": 0.0,
            "passed": 0,
            "total": 0,
            "raw_output": f"Scoring error: {type(exc).__name__}",
        }

