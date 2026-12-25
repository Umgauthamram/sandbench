import { NextResponse } from "next/server";
import { createRun, listTasks } from "../../lib/store";
import { getCurrentUser } from "../../lib/auth";
import {
  MAX_CODE_PAYLOAD_BYTES,
  checkSubmitRateLimit,
  getAllowedTaskIds,
  isModelEvalEnabled,
} from "../../lib/security";

export const dynamic = "force-dynamic";

// POST /api/rl-eval → enqueue a model-evaluation job.
// Gated behind MODEL_EVAL_ENABLED in preview.
export async function POST(request: Request) {
  const user = await getCurrentUser();
  if (!user) {
    return NextResponse.json({ error: "Unauthorized" }, { status: 401 });
  }

  if (!isModelEvalEnabled()) {
    return NextResponse.json(
      { error: "Model Evaluation is disabled in this preview." },
      { status: 403 },
    );
  }

  let body: {
    taskId?: unknown;
    provider?: unknown;
    modelName?: unknown;
    modelEndpoint?: unknown;
    modelApiKey?: unknown;
    payload?: unknown;
  };
  try {
    body = await request.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON body" }, { status: 400 });
  }

  const { taskId, provider, modelName, modelEndpoint, modelApiKey, payload } = body;
  const validProviders = ["openai", "gemini", "groq", "huggingface", "custom"];

  if (!taskId || typeof taskId !== "string") {
    return NextResponse.json({ error: "taskId is required" }, { status: 400 });
  }
  const tasks = await listTasks();
  const allowedTasks = getAllowedTaskIds(tasks.map((t) => t.id));
  if (!allowedTasks.has(taskId)) {
    return NextResponse.json(
      { error: "Requested task is not available for evaluation" },
      { status: 400 },
    );
  }
  if (!provider || typeof provider !== "string" || !validProviders.includes(provider)) {
    return NextResponse.json({ error: "Invalid provider" }, { status: 400 });
  }
  if (!modelName || typeof modelName !== "string" || !modelName.trim()) {
    return NextResponse.json({ error: "modelName is required" }, { status: 400 });
  }

  const hasEndpoint = typeof modelEndpoint === "string" && modelEndpoint.trim() !== "";
  if (provider === "custom" && !hasEndpoint) {
    return NextResponse.json(
      { error: "Endpoint URL is required for custom provider" },
      { status: 400 },
    );
  }
  if (hasEndpoint && !/^https?:\/\//i.test(modelEndpoint as string)) {
    return NextResponse.json(
      { error: "modelEndpoint must be an http(s) URL" },
      { status: 400 },
    );
  }
  if (!modelApiKey || typeof modelApiKey !== "string") {
    return NextResponse.json(
      { error: "modelApiKey is required" },
      { status: 400 },
    );
  }
  if (typeof payload === "string" && Buffer.byteLength(payload, "utf8") > MAX_CODE_PAYLOAD_BYTES) {
    return NextResponse.json(
      { error: `payload exceeds ${MAX_CODE_PAYLOAD_BYTES} byte limit` },
      { status: 413 },
    );
  }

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
    type: "model_eval",
    taskId,
    provider,
    modelName,
    modelEndpoint: hasEndpoint ? (modelEndpoint as string).trim() : undefined,
    modelApiKey,
    payload: typeof payload === "string" ? payload : undefined,
  });

  return NextResponse.json({ runId: run.id, status: run.status }, { status: 201 });
}