// N28 — the short "Ref" code shown with a server or proxy failure, so a user
// can quote it and support can find the same request in the proxy and backend
// logs (both log the full ID; the first 8 characters are enough to search).
//
// The message is built in the api client, which has no translator, so the
// Ref is appended in a fixed form and the Snackbar splits it off again to
// translate the message and the word "Ref" separately.

const REF_SEPARATOR = " · Ref ";
const REF_LENGTH = 8;
const REF_SUFFIX = /^([\s\S]*) · Ref ([A-Za-z0-9._-]{1,8})$/;

/** `message · Ref abcd1234` — the first 8 characters of the request ID. */
export function withRef(message: string, requestId: string): string {
  return `${message}${REF_SEPARATOR}${requestId.slice(0, REF_LENGTH)}`;
}

/** Splits a message built by withRef back into its text and its Ref code. */
export function splitRef(message: string): { text: string; ref: string | null } {
  const m = REF_SUFFIX.exec(message);
  return m ? { text: m[1] ?? message, ref: m[2] ?? null } : { text: message, ref: null };
}
