import type { SessionRow } from "@/api/sessions";

export const AUTO_SESSION_TITLE_CHARS = 8;

/** Keep generated titles compact on a phone while preserving names the user
 * explicitly chose. `title_manual` is optional for compatibility with an old
 * backend process; an unknown provenance is treated like an automatic title. */
export function displaySessionTitle(
  session: Pick<SessionRow, "title" | "title_manual"> | null | undefined,
  fallback: string,
): string {
  const title = session?.title?.trim();
  if (!title) return fallback;
  if (session?.title_manual === true) return title;
  return Array.from(title).slice(0, AUTO_SESSION_TITLE_CHARS).join("");
}
