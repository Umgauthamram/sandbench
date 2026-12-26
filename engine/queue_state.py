"""Recoverable Redis job queue helpers for SandBench.

Uses standard Redis commands compatible with Upstash Redis:
  - BRPOPLPUSH  to atomically claim a job into `sandbench:jobs:processing`
  - LREM        to acknowledge only after a terminal result is persisted
  - HSET/HINCRBY/HDEL for per-run lease timestamps and bounded retry attempts
  - SADD/SISMEMBER on `sandbench:jobs:completed` to prevent duplicate execution
  - `sandbench:jobs:dlq` for jobs that exhaust retry attempts
  - EVAL to move a stranded job and publish any terminal error atomically
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

JOBS_KEY = "sandbench:jobs"
PROCESSING_KEY = "sandbench:jobs:processing"
LEASES_KEY = "sandbench:jobs:leases"
ATTEMPTS_KEY = "sandbench:jobs:attempts"
COMPLETED_KEY = "sandbench:jobs:completed"
DLQ_KEY = "sandbench:jobs:dlq"

TERMINAL_STATUSES = {"done", "quarantined", "error"}

_MOVE_PROCESSING_JOB = """
local processing, destination, leases, attempts, completed, result, view = unpack(KEYS)
local raw, run_id, lease, attempt, old_result, old_view, new_result, new_view = unpack(ARGV)

if not redis.call('LPOS', processing, raw) then
    return 0
end
if run_id ~= '' then
    if (redis.call('HGET', leases, run_id) or '') ~= lease
        or (redis.call('HGET', attempts, run_id) or '') ~= attempt
        or redis.call('SISMEMBER', completed, run_id) == 1
        or (redis.call('GET', result) or '') ~= old_result then
        return 0
    end
    if new_result ~= '' and (redis.call('GET', view) or '') ~= old_view then
        return 0
    end
end

-- Redis scripts don't roll back errors. Write the destination before removing
-- the source so a failed destination write leaves the original recoverable.
redis.call('LPUSH', destination, raw)
if new_result ~= '' then
    redis.call('SET', result, new_result)
    if new_view ~= '' then
        redis.call('SET', view, new_view)
    end
    redis.call('SADD', completed, run_id)
end
redis.call('LREM', processing, 0, raw)
if run_id ~= '' then
    redis.call('HDEL', leases, run_id)
end
return 1
"""


def _parse_job(raw_job: str) -> tuple[Optional[str], Optional[dict]]:
    try:
        data = json.loads(raw_job)
    except ValueError:
        return None, None
    if isinstance(data, dict):
        run_id = data.get("runId") or data.get("id")
        if isinstance(run_id, str) and run_id:
            return run_id, data
    return None, None


def _is_terminal_result(raw: Optional[str]) -> bool:
    if not raw:
        return False
    try:
        result = json.loads(raw)
    except ValueError:
        return False
    status = result.get("status") if isinstance(result, dict) else None
    return isinstance(status, str) and status in TERMINAL_STATUSES


def _move_processing_job(
    r: Any,
    raw: str,
    destination: str,
    *,
    run_id: str = "",
    lease: str = "",
    attempts: str = "",
    old_result: str = "",
    old_view: str = "",
    new_result: str = "",
    new_view: str = "",
) -> bool:
    return bool(r.eval(
        _MOVE_PROCESSING_JOB, 7,
        PROCESSING_KEY, destination, LEASES_KEY, ATTEMPTS_KEY, COMPLETED_KEY,
        f"sandbench:run:{run_id}", f"run:{run_id}",
        raw, run_id, lease, attempts, old_result, old_view, new_result, new_view,
    ))


def is_completed(r: Any, run_id: str) -> bool:
    """Return True if run_id already has a persisted terminal result."""
    if not run_id:
        return False
    if r.sismember(COMPLETED_KEY, run_id):
        return True
    return _is_terminal_result(r.get(f"sandbench:run:{run_id}"))


def claim_job(r: Any, timeout: int = 5, now: Optional[float] = None) -> Optional[Tuple[str, dict]]:
    """Atomically move a job into PROCESSING_KEY, then record its lease.

    Returns (raw_job, parsed_job) or None if the wait timed out.
    """
    raw = r.brpoplpush(JOBS_KEY, PROCESSING_KEY, timeout=timeout)
    if raw is None:
        return None
    run_id, job = _parse_job(raw)
    if run_id is None or job is None:
        if _move_processing_job(r, raw, DLQ_KEY):
            logger.error("Moved malformed job payload to DLQ")
        return None

    ts = float(now if now is not None else time.time())
    r.hset(LEASES_KEY, run_id, str(ts))
    r.hincrby(ATTEMPTS_KEY, run_id, 1)
    return raw, job


def ack_job(r: Any, raw_job: str, run_id: Optional[str], mark_completed: bool = True) -> None:
    """Acknowledge a job after its terminal result has been persisted."""
    r.lrem(PROCESSING_KEY, 0, raw_job)
    if run_id:
        r.hdel(LEASES_KEY, run_id)
        if mark_completed:
            r.sadd(COMPLETED_KEY, run_id)


def _dlq_error_records(run_id: str, attempts: int, run_raw: str) -> tuple[str, str]:
    finished_at = datetime.now(timezone.utc).isoformat() + "Z"
    reason = f"Job exceeded maximum retry attempts ({attempts}) and was moved to DLQ"
    error_result = {
        "run_id": run_id,
        "status": "error",
        "verdict": None,
        "score": None,
        "outcome": "system_error",
        "flags": [],
        "stdout": "",
        "stderr": reason,
        "duration_ms": 0,
        "exit_code": -1,
        "finished_at": finished_at,
    }
    view = ""
    if run_raw:
        try:
            run_data = json.loads(run_raw)
        except ValueError:
            run_data = None
        if isinstance(run_data, dict):
            run_data["status"] = "error"
            run_data["verdict"] = None
            run_data["score"] = None
            run_data["outcome"] = "system_error"
            run_data["finishedAt"] = finished_at
            logs = run_data.get("logs")
            run_data["logs"] = (logs if isinstance(logs, list) else []) + [f"[queue] {reason}"]
            view = json.dumps(run_data)
    return json.dumps(error_result), view


def requeue_stale_jobs(
    r: Any,
    lease_seconds: int = 180,
    max_attempts: int = 2,
    now: Optional[float] = None,
) -> dict:
    """Recover jobs stuck in PROCESSING_KEY past their lease deadline.

    - Already-completed jobs are acknowledged and dropped.
    - Jobs exceeding max_attempts are moved to DLQ and marked error (no score).
    - Otherwise, the job is moved back to JOBS_KEY for retry.
    """
    stats = {"requeued": 0, "acked_completed": 0, "dlq": 0}
    current_ts = float(now if now is not None else time.time())
    in_flight = r.lrange(PROCESSING_KEY, 0, -1) or []

    for raw in in_flight:
        run_id, _ = _parse_job(raw)
        if not run_id:
            if _move_processing_job(r, raw, DLQ_KEY):
                stats["dlq"] += 1
            continue

        existing_result = r.get(f"sandbench:run:{run_id}") or ""
        if r.sismember(COMPLETED_KEY, run_id) or _is_terminal_result(existing_result):
            ack_job(r, raw, run_id, mark_completed=True)
            stats["acked_completed"] += 1
            continue

        lease_raw = r.hget(LEASES_KEY, run_id)
        try:
            lease_ts = float(lease_raw) if lease_raw is not None else 0.0
        except ValueError:
            lease_ts = 0.0

        if current_ts - lease_ts < lease_seconds:
            continue

        attempts_raw = r.hget(ATTEMPTS_KEY, run_id)
        try:
            attempts = int(attempts_raw) if attempts_raw is not None else 1
        except ValueError:
            attempts = 1

        exhausted = attempts >= max_attempts
        old_view = (r.get(f"run:{run_id}") or "") if exhausted else ""
        new_result, new_view = _dlq_error_records(run_id, attempts, old_view) if exhausted else ("", "")
        moved = _move_processing_job(
            r, raw, DLQ_KEY if exhausted else JOBS_KEY,
            run_id=run_id, lease=lease_raw or "", attempts=attempts_raw or "",
            old_result=existing_result, old_view=old_view,
            new_result=new_result, new_view=new_view,
        )
        if not moved:
            continue
        if exhausted:
            logger.warning("Job %s moved to DLQ after %d attempts", run_id, attempts)
            stats["dlq"] += 1
        else:
            logger.info("Requeued stale job %s (attempt %d/%d)", run_id, attempts, max_attempts)
            stats["requeued"] += 1

    return stats
