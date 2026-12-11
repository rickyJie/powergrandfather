/* Enable OSS links in both current and legacy versions of the PGF mobile UI. */
(() => {
  if (window.csmOssLinks) return;

  const messageSelector = ".md-body, .user-text";
  const s3Pattern = /^s3:\/\/[A-Za-z0-9._-]+(?:\/[A-Za-z0-9._-]+)*\/?$/;
  const linkPattern = /s3:\/\/[A-Za-z0-9._\/-]+|https?:\/\/[^\s<>"'`，。；！？、［］（）]+/g;
  const pending = new Set();
  let base;
  let scheduled = false;

  function isOss(address) {
    if (s3Pattern.test(address)) {
      return !address.slice(5).split("/").some((part) => part === "." || part === "..");
    }
    if (!base || !/^https?:\/\//.test(address)) return false;
    try {
      const url = new URL(address);
      return !url.username && !url.password && url.origin === base.origin &&
        url.pathname.startsWith(base.pathname.replace(/\/+$/, "") + "/");
    } catch {
      return false;
    }
  }

  function annotate(message) {
    const walker = document.createTreeWalker(message, NodeFilter.SHOW_TEXT);
    const candidates = [];
    while (walker.nextNode()) {
      const node = walker.currentNode;
      const parent = node.parentElement;
      if (!parent || parent.closest("a, button, textarea") || parent.closest(".md-body pre")) continue;
      if (node.data.includes("s3://") || (base && node.data.includes("http"))) candidates.push(node);
    }
    for (const node of candidates) {
      const text = node.data;
      const fragment = document.createDocumentFragment();
      let end = 0;
      linkPattern.lastIndex = 0;
      for (const match of text.matchAll(linkPattern)) {
        const address = match[0].replace(/[.,;!?)\]}]+$/, "");
        if (!isOss(address) || /[A-Za-z0-9_]/.test(text[match.index - 1] || "")) continue;
        fragment.append(text.slice(end, match.index));
        const link = document.createElement("a");
        link.href = address;
        link.textContent = address;
        fragment.append(link);
        end = match.index + address.length;
      }
      if (end) {
        fragment.append(text.slice(end));
        node.replaceWith(fragment);
      }
    }
  }

  function queue(node) {
    const element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    if (!element) return;
    const message = element.closest(messageSelector);
    if (message) pending.add(message);
    else element.querySelectorAll(messageSelector).forEach((item) => pending.add(item));
    if (!scheduled && pending.size) {
      scheduled = true;
      requestAnimationFrame(() => {
        scheduled = false;
        const messages = [...pending];
        pending.clear();
        messages.filter((item) => item.isConnected).forEach(annotate);
      });
    }
  }

  document.addEventListener("click", (event) => {
    const link = event.target instanceof Element ? event.target.closest("a") : null;
    if (!link?.closest(messageSelector)) return;
    const address = link.dataset.filePath || link.getAttribute("href") || "";
    if (!isOss(address)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    // The APK consumes this local navigation before it reaches the PGF server.
    window.location.assign("/m/_connector/oss?uri=" + encodeURIComponent(address));
  }, true);

  new MutationObserver((changes) => {
    for (const change of changes) {
      if (change.type === "characterData") queue(change.target);
      else change.addedNodes.forEach(queue);
    }
  }).observe(document.body, { childList: true, subtree: true, characterData: true });

  window.csmOssLinks = (baseUrl) => {
    base = baseUrl ? new URL(baseUrl) : null;
    queue(document.body);
  };
})();
