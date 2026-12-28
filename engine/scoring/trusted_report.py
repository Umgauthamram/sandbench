"""Trusted pytest result channel and test-inventory validation.

Prevents untrusted submissions from forging scores by printing fake pytest
summary lines like ``5 passed in 0.01s`` to stdout/stderr.
"""
from __future__ import annotations

import ast
import json
import os
import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


REPORT_PREFIX_TEMPLATE = "__SB_REPORT_{nonce}__:"


def generate_nonce() -> str:
    """Return a fresh unguessable per-run nonce for report framing."""
    return secrets.token_hex(16)


def collect_expected_tests(tests_dir: Path) -> List[str]:
    """Statically collect expected pytest test names from ``tests_dir``.

    Returns normalized names such as ``test_multiples_of_3`` or
    ``TestSuite::test_case``. Parametrized variants (``test_foo[bar]``) are
    matched back to their base name during validation.
    """
    names: List[str] = []
    if not tests_dir.is_dir():
        return names

    for root, dirs, files in os.walk(tests_dir):
        if "__pycache__" in dirs:
            dirs.remove("__pycache__")
        dirs.sort()
        for fname in sorted(files):
            if not (fname.startswith("test_") and fname.endswith(".py")):
                continue
            fpath = Path(root) / fname
            try:
                tree = ast.parse(fpath.read_text(encoding="utf-8"), filename=str(fpath))
            except Exception:
                continue

            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                    names.append(node.name)
                elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                    for child in node.body:
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test_"):
                            names.append(f"{node.name}::{child.name}")
    return names


def _normalize_nodeid(nodeid: str) -> str:
    """Extract ``test_name`` or ``TestClass::test_name`` from a pytest nodeid."""
    parts = nodeid.split("::")
    if len(parts) >= 3:
        name = f"{parts[-2]}::{parts[-1]}"
    elif len(parts) == 2:
        name = parts[-1]
    else:
        name = nodeid
    # Strip pytest parametrization suffix e.g. test_case[arg1-arg2]
    bracket = name.find("[")
    if bracket != -1:
        name = name[:bracket]
    return name


_RUNNER_SCRIPT = r"""
import json, sys
import pytest

nonce = sys.argv[1]
pytest_args = sys.argv[2:]

class _TrustedCollector:
    def __init__(self):
        self.outcomes = {}

    def pytest_runtest_logreport(self, report):
        nid = report.nodeid
        if report.when == "setup" and report.failed:
            self.outcomes[nid] = "error"
        elif report.when == "call":
            if report.passed:
                self.outcomes[nid] = "passed"
            elif report.failed:
                self.outcomes[nid] = "failed"
            else:
                self.outcomes[nid] = "skipped"
        elif report.when == "teardown" and report.failed and self.outcomes.get(nid) == "passed":
            self.outcomes[nid] = "error"

collector = _TrustedCollector()
exit_code = pytest.main(pytest_args, plugins=[collector])
payload = json.dumps({"exit_code": int(exit_code), "outcomes": collector.outcomes}, separators=(",", ":"))
stream = getattr(sys, "__stdout__", sys.stdout)
stream.write(f"\n__SB_REPORT_{nonce}__:{payload}\n")
stream.flush()
sys.exit(int(exit_code))
"""


def build_trusted_pytest_command(test_command: List[str], nonce: str) -> List[str]:
    """Wrap a trusted pytest command list with the in-process JSON collector."""
    # Extract args after "-m pytest" if present; otherwise pass through args after executable.
    args: List[str]
    if "-m" in test_command:
        idx = test_command.index("-m")
        if idx + 1 < len(test_command) and test_command[idx + 1] == "pytest":
            args = list(test_command[idx + 2:])
        else:
            args = list(test_command[1:])
    else:
        args = list(test_command[1:])

    # Keep no:cacheprovider and strip --tb=no so diagnostics remain available.
    filtered = [a for a in args if not a.startswith("--tb=")]
    return ["python", "-I", "-c", _RUNNER_SCRIPT, nonce, *filtered]


def strip_report_lines(output: str, nonce: str) -> str:
    """Remove the internal nonce-tagged report line from user-visible output."""
    prefix = REPORT_PREFIX_TEMPLATE.format(nonce=nonce)
    kept = [line for line in output.splitlines() if not line.startswith(prefix)]
    return "\n".join(kept).strip()


def parse_trusted_report(
    output: str,
    nonce: str,
    expected_tests: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Parse and validate a nonce-tagged JSON report against expected tests.

    Returns None if no valid matching report is present.
    """
    if not nonce or not output:
        return None

    prefix = REPORT_PREFIX_TEMPLATE.format(nonce=nonce)
    raw_json: Optional[str] = None
    for line in reversed(output.splitlines()):
        if line.startswith(prefix):
            raw_json = line[len(prefix):].strip()
            break

    if not raw_json:
        return None

    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError):
        return None

    if not isinstance(data, dict):
        return None
    outcomes = data.get("outcomes")
    if not isinstance(outcomes, dict):
        return None

    # Validate against expected test inventory when available.
    if expected_tests:
        expected_set = set(expected_tests)
        by_base: Dict[str, List[str]] = {name: [] for name in expected_tests}
        unexpected: List[str] = []

        for nodeid, status in outcomes.items():
            if not isinstance(nodeid, str) or not isinstance(status, str):
                continue
            base = _normalize_nodeid(nodeid)
            if base in expected_set:
                by_base[base].append(status)
            else:
                unexpected.append(base)

        passed = 0
        failed = 0
        errors = 0
        missing: List[str] = []

        for name in expected_tests:
            statuses = by_base[name]
            if not statuses:
                missing.append(name)
                errors += 1
            elif all(s == "passed" for s in statuses):
                passed += 1
            elif any(s == "error" for s in statuses):
                errors += 1
            else:
                failed += 1

        total = len(expected_tests)
        score = max(0.0, min(1.0, passed / total)) if total > 0 else 0.0
        return {
            "score": score,
            "passed": passed,
            "total": total,
            "failed": failed,
            "errors": errors,
            "missing_tests": missing,
            "unexpected_tests": sorted(set(unexpected)),
            "inventory_mismatch": bool(missing or unexpected),
            "score_source": "trusted_report",
        }

    # No static inventory available; still trust only the nonce-framed JSON.
    passed = sum(1 for v in outcomes.values() if v == "passed")
    failed = sum(1 for v in outcomes.values() if v == "failed")
    errors = sum(1 for v in outcomes.values() if v == "error")
    total = passed + failed + errors
    score = max(0.0, min(1.0, passed / total)) if total > 0 else 0.0
    return {
        "score": score,
        "passed": passed,
        "total": total,
        "failed": failed,
        "errors": errors,
        "missing_tests": [],
        "unexpected_tests": [],
        "inventory_mismatch": False,
        "score_source": "trusted_report",
    }
