// Request IDs and failure logging for the backend proxy (N28). Kept out of
// the route file because a Next.js route module may only export handlers.

// N28 — one ID per request. A browser-supplied ID is kept only when it is
// short and plain (the same rule the backend applies); anything else gets a
// fresh UUID, so a caller can't inject log noise through the header.
const SAFE_REQUEST_ID = /^[A-Za-z0-9._-]{1,64}$/;
export function pickRequestId(incoming: string | null): string {
  const id = incoming?.trim();
  return id && SAFE_REQUEST_ID.test(id) ? id : crypto.randomUUID();
}

// Path as it goes in a log line: never the query string (reset / verify
// tokens live there) and never an email — an email segment (old clients still
// call /v1/auth/user/<email>) is replaced by a route-like placeholder.
export function loggablePath(segments: string[]): string {
  return "/" + segments.map((s) => (s.includes("@") || /%40/i.test(s) ? "{email}" : s)).join("/");
}

interface ProxyLogFields {
  requestId: string;
  method?: string;
  path?: string;
  status?: number;
  ms?: number;
}

/**
 * One JSON line per proxy failure (N28), on stderr (the platform log). The
 * backend also writes one JSON object per line, so support can search both by
 * request_id.
 */
export function logProxy(msg: string, f: ProxyLogFields) {
  console.error(
    JSON.stringify({
      level: "error",
      msg,
      request_id: f.requestId,
      ...(f.method ? { method: f.method } : {}),
      ...(f.path ? { path: f.path } : {}),
      ...(f.status !== undefined ? { status: f.status } : {}),
      ...(f.ms !== undefined ? { duration_ms: f.ms } : {}),
    })
  );
}
