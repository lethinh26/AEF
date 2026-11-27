import { observerMutation } from "@/lib/observer-transport";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function POST(request: Request) {
  return observerMutation(request, "recompute");
}
