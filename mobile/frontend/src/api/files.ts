/** Mobile link previews reuse the backend's existing, guarded preview shell.
 *
 * Passing the session id is important for relative paths: the backend resolves
 * them against that session's cwd and applies the configured root allowlist.
 */
function ossUrl(path: string, download = false): string {
  const key = path.slice("s3://".length).split("/").map(encodeURIComponent).join("/");
  return `/api/files/oss/view/${key}${download ? "?download=true" : ""}`;
}

export const filesApi = {
  /** `embed` tells the shell it is being framed by a host that already draws a
   *  header, so it drops its own (and the session context bar). Only true for
   *  the in-app overlay — "open separately" hands the URL to a browser tab,
   *  where that header is the only chrome there is. */
  previewUrl: (
    path: string,
    sid?: string | null,
    opts?: { embed?: boolean }
  ): string => {
    if (path.startsWith("s3://")) return ossUrl(path);
    let url = `/api/files/preview?path=${encodeURIComponent(path)}`;
    if (sid) url += `&session_id=${encodeURIComponent(sid)}`;
    if (opts?.embed) url += "&embed=1";
    return url;
  },

  /** The bytes themselves. Used for images, which are handed to the native
   *  viewer instead of the HTML shell — pinch-zoom inside an iframe zooms the
   *  page that CONTAINS the iframe, so a framed image can't be magnified. */
  rawUrl: (path: string): string =>
    path.startsWith("s3://") ? ossUrl(path, true) : `/api/files/raw?path=${encodeURIComponent(path)}`,

  /**
   * An ABSOLUTE url for handing this file to a browser that is not this app.
   *
   * Two things a same-app link doesn't need. It must be absolute, because the
   * receiver has no base to resolve against — the Android shell passes it to
   * an Intent. And it carries the access token explicitly: the token normally
   * lives in an httpOnly cookie, and a separate browser has a separate cookie
   * jar, so without it every one of these lands on a 401. The backend accepts
   * `?token=` and sets its own cookie from there (see the C5 middleware), so
   * one URL bootstraps the whole session.
   *
   * A PDF goes to the RAW bytes rather than our preview shell: the point of
   * leaving the app is the browser's own viewer — real pinch-zoom, share,
   * save — and routing it back into our vendored pdf.js would hand back
   * exactly what the user was trying to get away from. Everything else keeps
   * the shell, which is what makes an HTML page's relative links resolve.
   */
  externalUrl: (path: string, sid?: string | null): string => {
    const raw = /\.pdf$/i.test(path);
    const base = raw
      ? filesApi.rawUrl(path)
      : filesApi.previewUrl(path, sid);
    let token: string | null = null;
    try {
      token = localStorage.getItem("csm_access_token");
    } catch {
      // Private-mode storage. No token simply means the backend has none set.
    }
    const withToken = token
      ? `${base}${base.includes("?") ? "&" : "?"}token=${encodeURIComponent(token)}`
      : base;
    return new URL(withToken, window.location.origin).toString();
  },
};
