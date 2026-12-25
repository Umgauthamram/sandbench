import Link from "next/link";
import { redirect } from "next/navigation";
import { FlaskConical, Lock } from "lucide-react";
import { getCurrentUser } from "../../lib/auth";
import { isModelEvalEnabled } from "../../lib/security";
import { Card, PageHeader } from "../../components/ui";
import { RlEvalForm } from "./rl-eval-form";

export const dynamic = "force-dynamic";

export default async function RlEvalPage() {
  const user = await getCurrentUser();
  if (!user) {
    redirect("/login");
  }

  if (!isModelEvalEnabled()) {
    return (
      <>
        <PageHeader
          title="Model Evaluation"
          subtitle="Evaluate a model's ability to repair failing code inside the sandbox."
        />
        <Card>
          <div className="flex flex-col items-start gap-4 py-4">
            <div className="inline-flex h-10 w-10 items-center justify-center rounded-lg bg-blue-500/10 text-blue-400">
              <Lock className="h-5 w-5" />
            </div>
            <div>
              <h2 className="text-base font-semibold text-zinc-100">
                Gated in preview
              </h2>
              <p className="mt-1 max-w-xl text-sm leading-relaxed text-zinc-400">
                Model Evaluation is currently disabled until worker-managed
                secret references and single-task verification are enabled. Set{" "}
                <code className="text-zinc-200">MODEL_EVAL_ENABLED=true</code>{" "}
                to turn it on in a controlled environment.
              </p>
            </div>
            <Link
              href="/submit"
              className="inline-flex items-center gap-2 rounded-lg bg-white px-4 py-2 text-sm font-semibold text-black hover:opacity-90"
            >
              <FlaskConical className="h-4 w-4" />
              Go to Code Check
            </Link>
          </div>
        </Card>
      </>
    );
  }

  return (
    <>
      <RlEvalForm />
    </>
  );
}
