/** Mobile link previews reuse the backend's existing, guarded preview shell.
 *
 * Passing the session id is important for relative paths: the backend resolves
 * them against that session's cwd and applies the configured root allowlist.
 */
export const filesApi = {
  previewUrl: (path: string, sid?: string | null): string => {
    const base = `/api/files/preview?path=${encodeURIComponent(path)}`;
    return sid ? `${base}&session_id=${encodeURIComponent(sid)}` : base;
  },
};
