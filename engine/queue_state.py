"""Recoverable Redis job queue helpers for SandBench.

Uses standard Redis commands compatible with Upstash Redis:
  - BRPOPLPUSH  to atomically claim a job into `sandbench:jobs:processing`
  - LREM        to acknowledge only after a terminal result is persisted
  - HSET/HINCRBY/HDEL for per-run lease timestamps and bounded retry attempts
  - SADD/SISMEMBER on `sandbench:jobs:completed` to prevent duplicate execution
  - `sandbench:jobs:dlq` for jobs that exhaust retry attempts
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


def _extract_run_id(raw_job: str) -> Optional[str]:
    try:
        data = json.loads(raw_job)
        if isinstance(data, dict):
            return data.get("runId") or data.get("id")
    except Exception:
        return None
    return None


def is_completed(r: Any, run_id: str) -> bool:
    """Return True if run_id already has a persisted terminal result."""
    if not run_id:
        return False
    if r.sismember(COMPLETED_KEY, run_id):
        return True
    existing_raw = r.get(f"sandbench:run:{run_id}")
    if existing_raw:
        try:
            existing = json.loads(existing_raw)
            if isinstance(existing, dict) and existing.get("status") in TERMINAL_STATUSES:
                return True
        except Exception:
            pass
    return False


def claim_job(r: Any, timeout: int = 5, now: Optional[float] = None) -> Optional[Tuple[str, dict]]:
    """Atomically claim one job into PROCESSING_KEY and record its lease.

    Returns (raw_job, parsed_job) or None if the wait timed out.
    """
    raw = r.brpoplpush(JOBS_KEY, PROCESSING_KEY, timeout=timeout)
    if not raw:
        return None
    try:
        job = json.loads(raw)
    except Exception:
        # Malformed job payload cannot be retried meaningfully; move to DLQ.
        r.lrem(PROCESSING_KEY, 0, raw)
        r.lpush(DLQ_KEY, raw)
        logger.error("Moved malformed job payload to DLQ")
        return None

    run_id = job.get("runId") or job.get("id")
    if run_id:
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


def _mark_dlq_error(r: Any, run_id: str, attempts: int) -> None:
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
    r.set(f"sandbench:run:{run_id}", json.dumps(error_result))
    run_raw = r.get(f"run:{run_id}")
    if run_raw:
        try:
            run_data = json.loads(run_raw)
            run_data["status"] = "error"
            run_data["verdict"] = None
            run_data["score"] = None
            run_data["outcome"] = "system_error"
            run_data["finishedAt"] = finished_at
            run_data.setdefault("logs", []).append(f"[queue] {reason}")
            r.set(f"run:{run_id}", json.dumps(run_data))
        except Exception:
            pass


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
        run_id = _extract_run_id(raw)
        if not run_id:
            r.lrem(PROCESSING_KEY, 0, raw)
            r.lpush(DLQ_KEY, raw)
            stats["dlq"] += 1
            continue

        if is_completed(r, run_id):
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

        if attempts >= max_attempts:
            r.lrem(PROCESSING_KEY, 0, raw)
            r.hdel(LEASES_KEY, run_id)
            r.lpush(DLQ_KEY, raw)
            r.sadd(COMPLETED_KEY, run_id)
            _mark_dlq_error(r, run_id, attempts)
            logger.warning("Job %s moved to DLQ after %d attempts", run_id, attempts)
            stats["dlq"] += 1
        else:
            r.lrem(PROCESSING_KEY, 0, raw)
            r.hdel(LEASES_KEY, run_id)
            r.lpush(JOBS_KEY, raw)
            logger.info("Requeued stale job %s (attempt %d/%d)", run_id, attempts, max_attempts)
            stats["requeued"] += 1

    return stats
