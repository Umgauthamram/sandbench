import { redis, redisConfigured } from "./redis";
import type { Run } from "./types";

// Default caps aligned with engine/config.py (MAX_PAYLOAD_BYTES = 262144).
export const MAX_CODE_PAYLOAD_BYTES = Number(
  process.env.MAX_CODE_PAYLOAD_BYTES ?? 262144,
);
export const MAX_ARCHIVE_B64_LENGTH = Number(
  process.env.MAX_ARCHIVE_B64_LENGTH ?? 7 * 1024 * 1024,
);
export const SUBMIT_RATE_LIMIT_PER_MIN = Number(
  process.env.SUBMIT_RATE_LIMIT_PER_MIN ?? 10,
);

const memRateBuckets = new Map<string, { count: number; resetAt: number }>();

/**
 * Ownership check for run records.
 *
 * Legacy or mock records that have no `userId` are denied for regular users
 * (safe closed-by-default handling).
 */
export function isRunOwner(run: Pick<Run, "userId"> | null | undefined, userId: string): boolean {
  if (!run || !userId) return false;
  return typeof run.userId === "string" && run.userId.length > 0 && run.userId === userId;
}

/**
 * Whether Model Evaluation UI / API should accept live requests.
 * Defaults to false (gated) in preview unless explicitly enabled.
 */
export function isModelEvalEnabled(): boolean {
  const raw = (process.env.MODEL_EVAL_ENABLED ?? "").trim().toLowerCase();
  return raw === "1" || raw === "true" || raw === "yes" || raw === "on";
}

/**
 * Optional allowlist of task IDs permitted for preview submissions.
 * When unset/empty, any task present in the task registry is allowed.
 */
export function getAllowedTaskIds(registryTaskIds: string[]): Set<string> {
  const raw = (process.env.PREVIEW_ALLOWED_TASKS ?? "").trim();
  if (!raw) {
    return new Set(registryTaskIds);
  }
  const requested = raw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const registrySet = new Set(registryTaskIds);
  return new Set(requested.filter((id) => registrySet.has(id)));
}

/**
 * Per-user fixed-window submission rate limit (per 60 seconds).
 * Uses Upstash Redis when configured; falls back to an in-memory map locally.
 */
export async function checkSubmitRateLimit(
  userId: string,
): Promise<{ allowed: boolean; remaining: number; limit: number; retryAfterSeconds: number }> {
  const limit = Number.isFinite(SUBMIT_RATE_LIMIT_PER_MIN) && SUBMIT_RATE_LIMIT_PER_MIN > 0
    ? Math.floor(SUBMIT_RATE_LIMIT_PER_MIN)
    : 10;
  const nowSec = Math.floor(Date.now() / 1000);
  const windowId = Math.floor(nowSec / 60);
  const retryAfterSeconds = 60 - (nowSec % 60);

  if (!redisConfigured) {
    const key = `${userId}:${windowId}`;
    const existing = memRateBuckets.get(key);
    if (!existing || existing.resetAt <= nowSec) {
      memRateBuckets.set(key, { count: 1, resetAt: nowSec + retryAfterSeconds });
      // Prune expired entries opportunistically
      for (const [k, v] of memRateBuckets.entries()) {
        if (v.resetAt <= nowSec) memRateBuckets.delete(k);
      }
      return { allowed: true, remaining: Math.max(0, limit - 1), limit, retryAfterSeconds };
    }
    existing.count += 1;
    const allowed = existing.count <= limit;
    return {
      allowed,
      remaining: Math.max(0, limit - existing.count),
      limit,
      retryAfterSeconds,
    };
  }

  const key = `ratelimit:submit:${userId}:${windowId}`;
  const count = await redis.incr(key);
  if (count === 1) {
    await redis.expire(key, 65);
  }
  return {
    allowed: count <= limit,
    remaining: Math.max(0, limit - count),
    limit,
    retryAfterSeconds,
  };
}

/**
 * Reset in-memory rate limit buckets (intended for unit tests).
 */
export function _resetRateLimitForTests(): void {
  memRateBuckets.clear();
}
