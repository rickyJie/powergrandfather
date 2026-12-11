// Appended to every HTML served through /api/files/inline as a NAVIGATION.
//
// The frame that HTML lands in is `sandbox="allow-scripts"`, with neither
// `allow-popups` nor `allow-top-navigation`. A link carrying `target="_blank"`
// therefore does NOTHING AT ALL: Chromium refuses to create the browsing
// context, silently, with no request made and nothing in any log. A generated
// paper page is full of such links —
//
//     <a href="../pdfs/2110.07058.pdf" target="_blank">打开本地 PDF</a>
//     <a href="https://arxiv.org/abs/2110.07058" target="_blank">arXiv 原文</a>
//
// — and neither did anything. Granting `allow-popups` would not fix it on the
// device that matters: Android WebView needs `setSupportMultipleWindows` plus
// an `onCreateWindow` handler to open a second window at all, and the app has
// neither, so a popup would be dropped one layer further down.
//
// A sandboxed frame CAN navigate itself. So "open in a new tab" is honoured as
// "open here", which is also the better answer on a phone: the reader stays
// inside the preview instead of being thrown into a browser. For a PDF that
// navigation is answered by the /inline bridge, which hands it to the shell's
// pdf.js viewer; for an external URL the frame simply goes there.
//
// Appended AFTER the document rather than prepended, deliberately: a <script>
// ahead of `<!doctype html>` would push the page into quirks mode and silently
// wreck its layout.
(function () {
  function reportLocation() {
    // Lets the shell's Back button return to the page you were actually on.
    // Without it Back restores the URL the frame was created with, so a reader
    // three pages deep is thrown back to the library index.
    try {
      window.parent.postMessage(
        { csm: "frame-location", url: String(window.location.href) },
        "*",
      );
    } catch (e) {
      /* no parent, or it went away */
    }
  }
  if (window.parent !== window) reportLocation();

  document.addEventListener(
    "click",
    function (e) {
      // The page's own handler wins. If it called preventDefault it has its
      // own plan for this click and we are not part of it.
      if (e.defaultPrevented || e.button !== 0) return;
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      var t = e.target;
      if (!t || typeof t.closest !== "function") return;
      var a = t.closest("a[target]");
      if (!a) return;
      var target = (a.getAttribute("target") || "").toLowerCase();
      // `_self` is already what we are about to do; anything else asks for a
      // context this frame is not allowed to create.
      if (target === "" || target === "_self") return;
      var href = a.href;
      if (!href || href.indexOf("javascript:") === 0) return;
      e.preventDefault();
      // Leaving our own mount means the shim will not run on the page we land
      // on, so this is the last chance to tell the shell — otherwise a reader
      // who opens arXiv ends up on a foreign page inside the preview with no
      // way back to the document they were reading.
      try {
        var to = new URL(href, window.location.href);
        var internal =
          to.origin === window.location.origin &&
          to.pathname.indexOf("/api/files/inline/") === 0;
        if (!internal && window.parent !== window) {
          window.parent.postMessage({ csm: "frame-external", url: to.href }, "*");
        }
      } catch (err) {
        /* unparseable href — just navigate */
      }
      window.location.href = href;
    },
    false,
  );
})();
