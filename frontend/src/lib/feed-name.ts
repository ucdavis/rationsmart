/**
 * The prefix a user's new custom feeds are saved under: their first name and
 * a dash ("Demo Farmer" → "Demo-"), Android PrefsManager.getUserNamePrefix().
 * The Custom Feed sheet shows it and both create paths send it (N22), so what
 * the user sees is what gets saved. An existing feed's name is never re-prefixed.
 */
export function userFeedNamePrefix(name: string | null | undefined): string {
  const first = name?.trim().split(/\s+/)[0] ?? "";
  return first ? `${first}-` : "";
}
