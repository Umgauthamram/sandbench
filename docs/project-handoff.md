# SandBench project handoff

SandBench runs versioned coding tasks against human submissions and hosted AI models. A developer can submit Python code and see how it performs against tests. A model creator can connect a hosted model and measure how a base model, fine-tune, or new checkpoint behaves on the same tasks. The long-term value is a private report that shows where behavior changed and lets the creator inspect the evidence.

**Current priority** is to complete the first end-to-end Code Check on the private Vercel Preview. The frontend and staging Redis are in place. Render accepted the API key, but it requires payment information before creating the sandbox group.

## 1. What the product includes

| Feature | What a user gets | Current scope |
| --- | --- | --- |
| **Code Check** | Submit code for a defined task and see test counts and a run outcome. | Start with pasted Python for FizzBuzz on the Preview. Single-file and ZIP inputs exist in the repo and need hosted verification on supported tasks. |
| **Task catalog** | Read the expected function or project layout, examples, and scoring criteria. | The worker publishes versioned task definitions to Redis. The frontend also has fallback task data. |
| **My Runs** | Open private run history, see progress, and inspect outcomes. | The Next.js app reads the user's results from Redis. |
| **Model Evaluation** | Compare a model's proposed patch against a broken starter and inspect scoring before and after. | A gated implementation exists. The planned product compares hosted models and produces a private diagnostic report. |
| **Accounts** | Sign in and access your own runs. | Next.js routes and Redis-backed accounts and sessions. |

Public leaderboard access is disabled in the current Preview scope. Existing leaderboard data and code are still in the repo. The repository also contains earlier research work on Docker isolation, safety evaluation, repair traces, and training datasets. The next launch milestone is Code Check. The next product milestone is hosted-model comparison.

## 2. How a run works

```text
Browser → Next.js on Vercel → Upstash Redis ← Python worker
                 ↑                              │
                 └──── run status and results   └──→ Render Sandbox
```

1. The signed-in user picks a task and submits code through Next.js. The server validates the input, creates a run record, and enqueues the job in Redis.
2. The Python worker claims the job from `sandbench:jobs`. A processing list tracks claimed jobs. Stale recovery can return a job to the queue or record a terminal error after retry exhaustion.
3. The worker looks up the task, stages the submission and test files, and creates a short-lived execution environment. The Render path runs the scoring command once. During execution it blocks outbound networking and opens no public ports.
4. The worker collects the result, requests sandbox termination, and persists status and scores. The frontend reads the run by ID and updates the run page. An infrastructure error should be visible as a system error with no score.

Redis stores accounts, sessions, task and run records, and the queue. Treat it as application storage. The frontend uses the Upstash HTTPS REST endpoint. The worker uses the Redis TLS endpoint for the same database. Local development also has a Docker runner. The current FastAPI app only serves `/health`, so the private Preview needs neither a public FastAPI deployment nor a VPS.

### Repository map

| Path | Responsibility |
| --- | --- |
| [frontend/app](../frontend/app) | Next.js pages, API routes, auth, run views, and UI components. |
| [frontend/app/lib/store.ts](../frontend/app/lib/store.ts) | Redis-backed run creation, enqueue, and data reads. |
| [engine/worker.py](../engine/worker.py) and [engine/queue_state.py](../engine/queue_state.py) | Worker startup, job dispatch, result writes, and queue recovery. |
| [engine/sandbox](../engine/sandbox) | Docker and Render execution, archive handling, and static checks. |
| [engine/scoring](../engine/scoring) | Task registry, task metadata, test harnesses, and scoring. |
| [engine/rl_env](../engine/rl_env) and [engine/adapters](../engine/adapters) | Model repair evaluation and provider integration. |
| [engine/tests](../engine/tests) and [CI workflow](../.github/workflows/ci.yml) | Automated checks and CI commands. |

## 3. Status at handoff

| Item | Status |
| --- | --- |
| [Production frontend](https://sandbench.vercel.app/) | Existing Vercel deployment. Use the Preview for the smoke test. |
| [Staging frontend](https://sandbench-n8n1ulseh-umgauthamrams-projects.vercel.app) | Vercel reported **Ready** with target **Preview**. FizzBuzz is the allowed submission task, and Model Evaluation is gated. |
| Staging Redis | A temporary Upstash database was created. A REST write, TLS job claim, and Redis Lua command passed live. Upstash reported an expiry date of **2026-12-29**. Check availability before using it or replace it with durable staging Redis. |
| Local Redis settings | The Redis URL in the regular local `.env` differed from the Preview database. Start the worker with an explicit staging override so it sees the Preview queue. |
| Render credentials | The scoped API key and workspace ID in `engine/.env.local` authenticated successfully. Render returned HTTP **402** when creating a sandbox group and explicitly requested payment information. |
| Test results | Local pytest execution produced **5/5** for the FizzBuzz reference and **3/5** for the broken starter. The earlier full run passed **124** Python tests with **11** Docker integration tests excluded. The later focused run passed **25** worker and queue tests after adding snapshot support. |
| Live smoke test | Pending. Neither submission has run through the Preview and Render, and there are no test sandbox terminations to verify yet. |
| Git and hosting | `5deadf5` added the sandbox command deadline. `65043f3` added atomic stale-job recovery. Snapshot support for the staging setup has local edits awaiting review and a commit. The checkout also has a pre-existing `.gitignore` edit. No Render Background Worker was deployed during staging setup. |

## 4. What to do next

### Step 1 — Enable sandbox access

Add a payment method in the intended [Render workspace's billing settings](https://dashboard.render.com/billing), if you choose to proceed with Render. Sandbox compute is usage billed. The existing key has already authenticated. The workspace needs billing enabled before the Python worker can create a sandbox. [Render Sandbox limits and pricing](https://render.com/docs/sandboxes-limits)

### Step 2 — Verify staging access and prepare Python

- Verify that the Preview's staging Redis is still available over both HTTPS REST and TLS. If it expired, create a dedicated staging database and set the Preview-only `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` for a new Preview deployment. The worker needs the TLS `UPSTASH_REDIS_URL` for that same database.
- Keep `RENDER_API_KEY` and `RENDER_WORKSPACE_ID` in Git-ignored local configuration. Use a scoped key with sandbox lifecycle and execution permissions. Load the local settings explicitly when launching the worker. [Render API key permissions](https://render.com/docs/api-keys)
- Create a dedicated sandbox group. Import the official Python 3.11 base and prepare pytest and the `/workspace/tests` directory. Capture a short-lived filesystem snapshot and terminate the preparation sandbox. The pending local runner change accepts `RENDER_SANDBOX_GROUP_ID` and `RENDER_SANDBOX_SNAPSHOT_ID` for this workflow. [Render sandbox configuration](https://render.com/docs/sandboxes-creating)
- Start a single local `python worker.py` process from `engine/` with `SANDBOX_BACKEND=render` and the staging Redis URL. Check that it publishes tasks and waits for jobs. Keep the Preview limited to FizzBuzz until the smoke test passes.

### Step 3 — Run and record the live smoke test

Sign in to the Preview with a test account and use the **Code Check** form. Record the Preview URL, both run IDs, final scores, and the two Render sandbox IDs.

| Submission | Expected result | Cleanup evidence |
| --- | --- | --- |
| [FizzBuzz reference solution](../engine/scoring/tasks/fizzbuzz/reference.py) | **5/5** and a terminal result. | Confirm its sandbox status is `terminated` in Render. |
| Broken starter from [the FizzBuzz task definition](../engine/scoring/tasks/fizzbuzz/task.yaml) | **3/5** and a terminal result with two failed tests. | Confirm its own sandbox status is `terminated` in Render. |

Refresh each run page and confirm the result persists. Also verify the preparation sandbox terminated. Stop the local worker after recording the evidence. A passing local or mocked test is useful evidence for the code, while the smoke test requires both live runs and confirmed cleanup. Review and locally commit the snapshot support separately after the implementation checks pass. Wait for approval before pushing or deploying the Background Worker.

## 5. What to improve next

### Before giving users access

1. **Make the grading result trustworthy.** The current scorer derives test counts from combined process output that includes submission output. Move grading results through a trusted channel and validate them against the task's expected test inventory. Keep informal program output separate from score evidence.
2. **Make job completion safe through interruptions.** Atomic stale recovery is in place. Next, test real Redis behavior on worker shutdown and restart, during long jobs, and when a claim overlaps recovery. Add lease renewal or ownership checks before enabling multiple workers. Verify that the canonical result and the frontend run status agree after interrupted writes.
3. **Tighten error and credential handling.** Review what Render and model errors expose to users and logs. Propagate scoring failures through Model Evaluation without calculating a score or reward. Keep API keys short-lived and out of the queue, the sandbox, logs, and exported artifacts. Verify that every run, stream, and artifact read enforces ownership.
4. **Verify file uploads on defined tasks.** Test a single Python file through the same scoring path as pasted code. Add ZIP support to one defined multi-file task with a clear project layout and size limits. Verify invalid inputs are rejected before they consume sandbox time.

### Make the system easier and faster to operate

- Measure queue wait, sandbox startup, test execution, and result delivery separately. Keep Python dependencies prepared ahead of time. Batch file uploads and reduce status polling only after measurements identify them as significant.
- Record safe operational metrics such as queue depth, oldest queued job, timeout rate, and failed cleanup count. Use run IDs to correlate logs with traces.
- Use durable staging Redis for recurring tests. Decide how long to retain runs and queue records. Add object storage only when report or artifact downloads need durable files.
- Run one worker for the initial hosted rollout after the smoke test and release approval. Repeat both FizzBuzz submissions after switching off the local worker.

## 6. Where Model Evaluation should go

The first model product should answer **“What changed between these two versions of my coding model?”** Start with an API-hosted base model and a fine-tune on a small Python repair suite. Keep both runs private and use the same task versions, model instructions, tool access, time limits, and attempt budget.

1. **Verify access before starting.** Accept a provider format, endpoint, model ID, and temporary credential. Make a minimal preflight request and show what worked, which capabilities are observable, and the maximum number of evaluation calls. The creator approves the run.
2. **Cover correctness first.** Run one repair attempt per task. Record the baseline score, patch application, resulting score, tests gained or lost, and whether retries or platform errors affected the result.
3. **Report evidence in layers.** Start with overall results and regressions by task category. Reveal exact diffs, selected test outcomes, timings, and model-response evidence per task. Preserve reproducibility metadata and label unavailable data clearly.
4. **Add search and language diagnostics when measurable.** With benchmark-controlled tools, report the queries, files opened, and tool events SandBench actually observed. For language, analyze returned responses and task-specific formatting or instruction-following criteria. Token probabilities can be shown when the endpoint provides them. Treat model identity and fine-tune lineage as creator-declared unless independently verified.
5. **Keep the report diagnostic.** A useful finding says what changed and shows the supporting evidence. For example, a fine-tune repaired more single-file tasks but caused regressions on multi-file tasks. Leave recommendations and training to the creator.

## 7. Contributor checks

Use Python 3.11 and the frontend's locked npm dependencies. The following commands run from the repository root in PowerShell.

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r engine/requirements-test.txt

Push-Location engine
..\.venv\Scripts\python.exe -m pytest -m "not integration" -q
..\.venv\Scripts\python.exe -m scoring.registry --strict
Pop-Location

Push-Location frontend
npm ci
npm run lint
npx tsc --noEmit
npm run build
Pop-Location
```

For each change, run the focused check, fix what it finds, and rerun the broader suite. Review the staged diff, commit each verified fix locally, and preserve unrelated edits. Record which checks ran locally and which used live staging. That distinction matters most for queue recovery, real sandbox execution, and cleanup.
