export class ControlError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

export async function controlRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch("/api/control/" + path, { ...init, credentials: "same-origin", cache: "no-store" });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new ControlError(0, "Connection lost; the request outcome may be unknown.");
  }
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === "string" ? detail
      : detail?.message ?? detail?.code ?? data?.message ?? "Control API rejected the request.";
    throw new ControlError(response.status, `${response.status}: ${message}`);
  }
  if (!data || typeof data !== "object") throw new ControlError(502, "Invalid control API response.");
  return data as T;
}
