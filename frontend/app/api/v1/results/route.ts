import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

// Disabled until verified API token authentication and ownership checks exist.
export async function GET() {
  return NextResponse.json(
    { error: "Public v1 results API is disabled in preview." },
    { status: 403 },
  );
}
