import { NextResponse } from "next/server";
import { createRun, listTasks, type SubmitInput } from "../../lib/store";
import type { SubmissionType } from "../../lib/types";
import { getCurrentUser } from "../../lib/auth";
import {
  MAX_ARCHIVE_B64_LENGTH,
  MAX_CODE_PAYLOAD_BYTES,
  checkSubmitRateLimit,
  getAllowedTaskIds,
} from "../../lib/security";

export const dynamic = "force-dynamic";

const VALID_TYPES: SubmissionType[] = ["code", "files" /*, "api", "model"*/];

export async function POST(request: Request) {
  const user = await getCurrentUser();
  if (!user) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  let body: Partial<SubmitInput>;
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON body" }, { status: 400 });
  }

  if (!body.type || !VALID_TYPES.includes(body.type)) {
    return NextResponse.json(
      { error: `type must be one of ${VALID_TYPES.join(", ")}` },
      { status: 400 },
    );
  }
  if (!body.taskId || typeof body.taskId !== "string") {
    return NextResponse.json({ error: "taskId is required" }, { status: 400 });
  }

  // Validate taskId against registry and optional preview allowlist
  const tasks = await listTasks();
  const allowedTasks = getAllowedTaskIds(tasks.map((t) => t.id));
  if (!allowedTasks.has(body.taskId)) {
    return NextResponse.json(
      { error: "Requested task is not available for submission" },
      { status: 400 },
    );
  }

  if (body.type === "files") {
    if (!body.archiveB64 || typeof body.archiveB64 !== "string") {
      return NextResponse.json({ error: "archiveB64 is required for files type" }, { status: 400 });
    }
    if (!body.archiveKind || !["zip", "targz", "rawfile"].includes(body.archiveKind)) {
      return NextResponse.json({ error: "archiveKind must be 'zip', 'targz', or 'rawfile'" }, { status: 400 });
    }
    if (body.archiveB64.length > MAX_ARCHIVE_B64_LENGTH) {
      return NextResponse.json({ error: "Archive payload size exceeds limit" }, { status: 413 });
    }
  } else {
    if (typeof body.payload !== "string" || !body.payload.trim()) {
      return NextResponse.json({ error: "payload is required for code type" }, { status: 400 });
    }
    if (Buffer.byteLength(body.payload, "utf8") > MAX_CODE_PAYLOAD_BYTES) {
      return NextResponse.json(
        { error: `payload exceeds ${MAX_CODE_PAYLOAD_BYTES} byte limit` },
        { status: 413 },
      );
    }
  }

  // Per-user submission rate limit
  const rl = await checkSubmitRateLimit(user.id);
  if (!rl.allowed) {
    return NextResponse.json(
      { error: "Rate limit exceeded. Please wait before submitting again." },
      {
        status: 429,
        headers: { "Retry-After": String(rl.retryAfterSeconds) },
      },
    );
  }

  const run = await createRun({
    type: body.type,
    taskId: body.taskId,
    payload: body.type === "files" ? undefined : body.payload,
    archiveB64: body.type === "files" ? body.archiveB64 : undefined,
    archiveKind: body.type === "files" ? body.archiveKind : undefined,
  });

  return NextResponse.json({ runId: run.id, status: run.status }, { status: 201 });
}
