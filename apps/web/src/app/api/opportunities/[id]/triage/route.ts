import { observerMutation } from "@/lib/observer-transport";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function POST(request: Request, context: { params: Promise<{ id: string }> }) {
  return observerMutation(request, "triage", (await context.params).id);
}
