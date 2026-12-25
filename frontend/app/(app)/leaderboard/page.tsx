import type { Metadata } from "next";
import Link from "next/link";
import { Lock } from "lucide-react";
import { Card, PageHeader } from "../../components/ui";

export const metadata: Metadata = { title: "Leaderboard Disabled - SandBench" };
export const dynamic = "force-dynamic";

export default function LeaderboardPage() {
  return (
    <>
      <PageHeader
        title="Leaderboard unavailable"
        subtitle="Public rankings are disabled in this private preview."
      />
      <Card>
        <div className="flex flex-col items-start gap-4 py-4">
          <div className="inline-flex h-10 w-10 items-center justify-center rounded-lg bg-amber-500/10 text-amber-400">
            <Lock className="h-5 w-5" />
          </div>
          <p className="max-w-xl text-sm leading-relaxed text-zinc-400">
            Public leaderboard navigation and publishing are turned off while the
            scoring trust boundary is being reviewed. Previously stored records
            are preserved and have not been deleted.
          </p>
          <div className="flex flex-wrap gap-3">
            <Link
              href="/submit"
              className="rounded-lg bg-white px-4 py-2 text-sm font-semibold text-black hover:opacity-90"
            >
              Go to Code Check
            </Link>
            <Link
              href="/runs"
              className="rounded-lg border border-zinc-700 px-4 py-2 text-sm font-semibold text-zinc-200 hover:bg-zinc-800"
            >
              View My Runs
            </Link>
          </div>
        </div>
      </Card>
    </>
  );
}
