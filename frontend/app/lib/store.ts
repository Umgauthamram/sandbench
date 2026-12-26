// Data layer shared by Server Components (read directly) and API route
// handlers (read + write). Backed by Upstash Redis when configured;
// otherwise an in-memory store seeded from mock data so the app runs locally
// with zero setup.
//
// Redis layout:
//   run:{id}            → JSON-encoded Run
//   runs:index          → list of run ids, newest first
//   sandbench:jobs      → job queue; the Python worker BRPOPs {runId}
//   leaderboard         → JSON-encoded LeaderboardEntry[]

import { redis, redisConfigured } from "./redis";
import { LEADERBOARD, RUNS, TASKS } from "./mock";
import { getCurrentUser } from "./auth";
import type {
  BenchmarkTask,
  LeaderboardEntry,
  Language,
  Run,
  SubmissionType,
} from "./types";

const RUN_KEY = (id: string) => `run:${id}`;
const RUNS_INDEX = "runs:index";
const JOB_QUEUE = "sandbench:jobs";

export interface LeaderboardQuery {
  suite?: string;
  version?: string;
}

// ── In-memory fallback (module-scoped; resets on server restart) ──
const mem = {
  runs: new Map<string, Run>(RUNS.map((r) => [r.id, r])),
  order: RUNS.map((r) => r.id),
};

export interface SubmitInput {
  type: SubmissionType;
  taskId: string;
  payload?: string; // code text, endpoint URL, etc.
  archiveB64?: string;
  archiveKind?: string; // "zip" | "targz"
  // Phase 2 (model_eval) only. These flow to the worker via the job queue and
  // are deliberately NOT written to the run record (run:{id}). The api key is
  // single-run: it lives only in the queued job until the worker consumes it,
  // and is never persisted to the run, leaderboard, or any log.
  modelEndpoint?: string;
  modelApiKey?: string;
  provider?: string;
  modelName?: string;
}

function newId(): string {
  return "run_" + crypto.randomUUID().replace(/-/g, "").slice(0, 8);
}

export async function listRuns(userId?: string): Promise<Run[]> {
  if (!redisConfigured) {
    const runs = mem.order.map((id) => mem.runs.get(id)!);
    if (userId) return runs.filter((r) => r.userId === userId);
    return runs;
  }
  const ids = await redis.lrange(RUNS_INDEX, 0, 99);
  if (!ids?.length) return [];
  const runs = await Promise.all(ids.map(getRun));
  const filtered = runs.filter((r): r is Run => r !== null);
  if (userId) {
    return filtered.filter((r) => r.userId === userId);
  }
  return filtered;
}

function transformRunArtifacts(run: Run): Run {
  if (run.artifact) {
    if (run.artifact.manifestUrl?.startsWith("local-artifact://")) {
      run.artifact.manifestUrl = `/api/runs/${run.id}/artifacts?path=manifest.json`;
    }
    if (run.artifact.bundleUrl?.startsWith("local-artifact://")) {
      run.artifact.bundleUrl = `/api/runs/${run.id}/artifacts?path=bundle.json`;
    }
  }
  return run;
}

export async function getRun(id: string): Promise<Run | null> {
  if (!redisConfigured) {
    const run = mem.runs.get(id) ?? null;
    return run ? transformRunArtifacts(run) : null;
  }
  const raw = await redis.get(RUN_KEY(id));
  if (!raw) return null;
  const run = JSON.parse(raw) as Run;
  return transformRunArtifacts(run);
}

export async function createRun(input: SubmitInput): Promise<Run> {
  const tasks = await listTasks();
  const task = tasks.find((t) => t.id === input.taskId);
  const language: Language = task?.language ?? "python";
  const id = newId();

  const user = await getCurrentUser();
  const userId = user?.id;
  const userName = user?.name;

  const run: Run = {
    id,
    submissionId: "sub_" + id.slice(4),
    type: input.type,
    language,
    taskId: input.taskId,
    taskTitle: task?.title ?? input.taskId,
    taskVersion: task?.version ?? "0.1.0",
    modelName: input.type === "model_eval" ? input.modelName : undefined,
    status: "queued",
    flags: [],
    suggestions: [],
    logs: ["[gateway] submission accepted, job enqueued"],
    startedAt: new Date().toISOString(),
    userId,
    userName,
  };

  if (!redisConfigured) {
    mem.runs.set(id, run);
    mem.order.unshift(id);
    return run;
  }

  // Never put raw user API keys on the job queue. Store them in a short-lived
  // Redis key (5 min TTL) and enqueue only the reference token.
  const commands: (string | number)[][] = [];
  const { modelApiKey, ...safeInput } = input;
  const jobRecord: Record<string, unknown> = {
    runId: id,
    language,
    userId,
    userName,
    taskVersion: task?.version ?? "0.1.0",
    ...safeInput,
  };
  if (input.type === "model_eval" && modelApiKey) {
    const secretRef = `sec_${crypto.randomUUID().replace(/-/g, "")}`;
    commands.push(["SET", `sandbench:secret:${secretRef}`, modelApiKey, "EX", 300]);
    jobRecord.modelApiKeyRef = secretRef;
  }

  commands.push(["SET", RUN_KEY(id), JSON.stringify(run)]);
  commands.push(["LPUSH", RUNS_INDEX, id]);
  commands.push(["LPUSH", JOB_QUEUE, JSON.stringify(jobRecord)]);

  // Atomically store any short-lived secret ref, create the run, index it, and enqueue.
  await redis.multiExec(commands);
  return run;
}

export async function listLeaderboard(query: LeaderboardQuery = {}): Promise<LeaderboardEntry[]> {
  if (!redisConfigured) return LEADERBOARD;
  if (query.suite && query.version) {
    const scoreKey = `sandbench:lb:${query.suite}:${query.version}:scores`;
    const members = await redis.zrevrange(scoreKey, 0, 99);
    if (members?.length) {
      const entries = await Promise.all(
        members.map(async (member, index): Promise<LeaderboardEntry | null> => {
          const raw = await redis.hget(`${scoreKey}:entries`, member);
          if (!raw) return null;
          const record = JSON.parse(raw) as {
            user?: string;
            user_id?: string;
            submission_id?: string;
            hash?: string;
            run_id?: string;
            suite?: string;
            task_id?: string;
            task_title?: string;
            task_version?: string;
            score?: number;
            verdict?: LeaderboardEntry["verdict"];
            created_at?: string;
            artifact_bundle_hash?: string;
          };
          const entry: LeaderboardEntry = {
            rank: index + 1,
            user: record.user ?? "anon",
            userId: record.user_id ?? "",
            submissionId: record.submission_id ?? "",
            submissionHash: record.hash ?? "",
            runId: record.run_id ?? "",
            taskId: record.task_id ?? "",
            taskTitle: record.task_title ?? record.task_id ?? "",
            score: record.score ?? 0,
            verdict: record.verdict ?? "clean",
            createdAt: record.created_at ?? "",
            artifactBundleHash: record.artifact_bundle_hash ?? "",
          };
          const suite = record.suite ?? query.suite;
          const taskVersion = record.task_version ?? query.version;
          if (suite) entry.suite = suite;
          if (taskVersion) entry.taskVersion = taskVersion;
          return entry;
        }),
      );
      return entries.filter((entry): entry is LeaderboardEntry => entry !== null);
    }
  }
  const raw = await redis.get("leaderboard");
  if (!raw) return [];
  const entries = JSON.parse(raw) as LeaderboardEntry[];
  // Ensure sorted by score descending with ranks assigned
  entries.sort((a, b) => (b.score ?? 0) - (a.score ?? 0));
  entries.forEach((e, i) => { e.rank = i + 1; });
  return entries;
}

export async function listTasks(): Promise<BenchmarkTask[]> {
  if (redisConfigured) {
    try {
      const raw = await redis.get("tasks");
      if (raw) {
        return JSON.parse(raw) as BenchmarkTask[];
      }
    } catch (err) {
      console.error("Failed to read tasks from Redis:", err);
    }
  }
  return TASKS;
}

export async function listRepairRuns(userId?: string): Promise<Run[]> {
  const runs = await listRuns(userId);
  return runs
    .filter((r) => r.repair?.attempted === true)
    .slice(0, 20);
}
