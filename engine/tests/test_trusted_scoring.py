"""Unit tests for trusted nonce-tagged pytest reporting and inventory checks."""
import json
import subprocess
import sys

from scoring import registry as task_registry
from scoring import trusted_report


def test_collect_expected_tests_fizzbuzz():
    task = task_registry.get_task("fizzbuzz")
    assert task is not None
    expected = trusted_report.collect_expected_tests(task.tests_dir)
    assert len(expected) == 5
    assert "test_multiples_of_3" in expected
    assert "test_multiples_of_5" in expected
    assert "test_multiples_of_15" in expected
    assert "test_plain_numbers" in expected
    assert "test_full_sequence" in expected


def test_spoofed_stdout_cannot_forge_score():
    nonce = "deadbeef" * 4
    expected = ["test_a", "test_b", "test_c"]
    spoofed = (
        "5 passed in 0.01s\n"
        f"__SB_REPORT_wrongnonce__:{{\"exit_code\":0,\"outcomes\":{{\"t.py::test_a\":\"passed\",\"t.py::test_b\":\"passed\",\"t.py::test_c\":\"passed\"}}}}\n"
        f"__SB_REPORT_{nonce}__:{{\"exit_code\":1,\"outcomes\":{{\"t.py::test_a\":\"passed\",\"t.py::test_b\":\"failed\",\"t.py::test_c\":\"failed\"}}}}\n"
    )
    parsed = trusted_report.parse_trusted_report(spoofed, nonce, expected_tests=expected)
    assert parsed is not None
    assert parsed["passed"] == 1
    assert parsed["total"] == 3
    assert parsed["failed"] == 2
    assert parsed["score"] == 1 / 3
    assert parsed["inventory_mismatch"] is False
    assert parsed["score_source"] == "trusted_report"

    visible = trusted_report.strip_report_lines(spoofed, nonce)
    assert nonce not in visible
    assert "5 passed in 0.01s" in visible


def test_missing_and_unexpected_tests_flagged():
    nonce = "cafebabe" * 4
    expected = ["test_a", "test_b"]
    outcomes = {
        "tests/test_solution.py::test_a": "passed",
        "tests/test_solution.py::test_injected": "passed",
    }
    output = f"__SB_REPORT_{nonce}__:{json.dumps({'exit_code': 0, 'outcomes': outcomes})}"
    parsed = trusted_report.parse_trusted_report(output, nonce, expected_tests=expected)
    assert parsed is not None
    assert parsed["passed"] == 1
    assert parsed["total"] == 2
    assert parsed["errors"] == 1
    assert parsed["score"] == 0.5
    assert parsed["missing_tests"] == ["test_b"]
    assert parsed["unexpected_tests"] == ["test_injected"]
    assert parsed["inventory_mismatch"] is True


def test_trusted_command_executes_real_pytest(tmp_path):
    test_file = tmp_path / "test_sample.py"
    test_file.write_text(
        "def test_ok():\n"
        "    print('999 passed in 0.01s')\n"
        "    assert True\n"
        "def test_fail():\n"
        "    assert False\n",
        encoding="utf-8",
    )
    nonce = trusted_report.generate_nonce()
    cmd = trusted_report.build_trusted_pytest_command(
        ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path), "--tb=no"],
        nonce,
    )
    # Replace bare 'python' with current interpreter for Windows venv reliability.
    cmd[0] = sys.executable
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(tmp_path))
    combined = proc.stdout + "\n" + proc.stderr
    expected = trusted_report.collect_expected_tests(tmp_path)
    parsed = trusted_report.parse_trusted_report(combined, nonce, expected_tests=expected)
    assert parsed is not None
    assert parsed["passed"] == 1
    assert parsed["failed"] == 1
    assert parsed["total"] == 2
    assert parsed["score"] == 0.5
    assert parsed["inventory_mismatch"] is False
    assert nonce not in trusted_report.strip_report_lines(combined, nonce)
