import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

// Disabled until verified API token authentication and ownership checks exist.
export async function POST() {
  return NextResponse.json(
    { error: "Public v1 evaluate API is disabled in preview." },
    { status: 403 },
  );
}
