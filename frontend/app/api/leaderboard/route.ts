import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

// Public leaderboard access is disabled in preview. Stored Redis data is preserved.
export async function GET() {
  return NextResponse.json(
    { error: "Public leaderboard is disabled in preview." },
    { status: 403 },
  );
}
