(function() {
  // A finger has no hover state. Anything revealed by `mouseenter` is, on a
  // phone, revealed never — which is how the in-Markdown copy button spent
  // its whole life at `opacity: 0` there.
  var canHover = !window.matchMedia || window.matchMedia('(hover: hover)').matches;
  var toast = document.getElementById('toast');
  var toastMsg = toast.querySelector('span');
  var toastTimer = null;
  function showToast(msg) {
    toastMsg.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="check"><polyline points="20 6 9 17 4 12"/></svg> ' + msg;
    toast.classList.add('visible');
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function() { toast.classList.remove('visible'); }, 1600);
  }
  function copy(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text);
    }
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed'; ta.style.top = '-1000px';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch (e) {}
    document.body.removeChild(ta);
    return Promise.resolve();
  }
  // Copy-path button
  document.querySelectorAll('[data-copy-path]').forEach(function(btn) {
    btn.addEventListener('click', function() {
      copy(btn.getAttribute('data-copy-path')).then(function() { showToast('Path copied'); });
    });
  });
  // Code-toolbar copy — target the <pre> inside the same .code-container
  document.querySelectorAll('.code-container').forEach(function(container) {
    var btn = container.querySelector('[data-copy-code]');
    var pre = container.querySelector('pre');
    if (!btn || !pre) return;
    btn.addEventListener('click', function() {
      copy(pre.innerText).then(function() {
        btn.classList.add('copied');
        var orig = btn.innerHTML;
        btn.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg> Copied';
        setTimeout(function() {
          btn.classList.remove('copied');
          btn.innerHTML = orig;
        }, 1400);
      });
    });
    // Wrap toggle, remembered across files. Someone who wants wrapping wants
    // it for every file they open; re-tapping it each time is the kind of
    // small tax that makes a viewer feel unfinished. It is NOT the default
    // on a phone: wrapping puts the continuation of a long line at column 0,
    // which destroys exactly the indentation that makes the code readable —
    // narrow screens get a smaller font and a narrower gutter instead (see
    // preview.css). localStorage can throw in a locked-down frame; the
    // toggle still works there, it just forgets.
    var wrapBtn = container.querySelector('[data-toggle-wrap]');
    var scroll = container.querySelector('.code-scroll');
    if (wrapBtn && scroll) {
      var WRAP_KEY = 'csm.preview.wrap';
      var stored = null;
      try { stored = localStorage.getItem(WRAP_KEY); } catch (e) {}
      if (stored === '1') {
        scroll.classList.add('wrap');
        wrapBtn.classList.add('copied');
      }
      wrapBtn.addEventListener('click', function() {
        var wrapped = scroll.classList.toggle('wrap');
        wrapBtn.classList.toggle('copied', wrapped);
        try { localStorage.setItem(WRAP_KEY, wrapped ? '1' : '0'); } catch (e) {}
      });
    }
  });
  // Copy in-markdown <pre> blocks (no toolbar, hover-only copy button)
  document.querySelectorAll('.md-body pre').forEach(function(pre) {
    if (pre.dataset.hasCopy) return;
    pre.dataset.hasCopy = '1';
    pre.style.position = 'relative';
    var btn = document.createElement('button');
    btn.className = 'icon-btn';
    btn.type = 'button';
    btn.textContent = 'Copy';
    btn.style.cssText =
      'position:absolute;top:6px;right:6px;transition:opacity 120ms;opacity:' +
      (canHover ? '0' : '1') + ';';
    pre.appendChild(btn);
    if (canHover) {
      pre.addEventListener('mouseenter', function() { btn.style.opacity = '1'; });
      pre.addEventListener('mouseleave', function() { btn.style.opacity = '0'; });
    }
    btn.addEventListener('click', function(e) {
      e.stopPropagation();
      var code = pre.querySelector('code') || pre;
      copy(code.innerText).then(function() {
        btn.textContent = 'Copied';
        setTimeout(function() { btn.textContent = 'Copy'; }, 1400);
      });
    });
  });
  // Line-number click → copy #Lxx anchor to clipboard
  document.querySelectorAll('.pyghi .lineno').forEach(function(el, i) {
    el.addEventListener('click', function() {
      var line = (el.textContent || '').trim().replace(/[^0-9]/g, '');
      if (!line) return;
      var url = window.location.origin + window.location.pathname + window.location.search + '#L' + line;
      copy(url).then(function() { showToast('Line link copied (#L' + line + ')'); });
    });
  });
  // Below 900px the TOC sidebar is display:none — 260px of it does not fit.
  // Hiding it and stopping there left long Markdown with no navigation at
  // all, which on a phone is most of what Markdown IS. So move the very same
  // list into a bottom sheet behind a floating button. Moving rather than
  // cloning matters: the scroll-spy observer holds references to these exact
  // <a> nodes, so highlighting keeps working with no second code path. The
  // media-query listener moves it back if the viewport ever grows past the
  // breakpoint (tablet rotation), instead of leaving an empty sidebar.
  function mountTocSheet(tocEl) {
    var mq = window.matchMedia && window.matchMedia('(max-width: 900px)');
    if (!mq) return;
    var fab = document.createElement('button');
    fab.type = 'button';
    fab.className = 'toc-fab';
    fab.setAttribute('aria-label', 'Table of contents');
    fab.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" ' +
      'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
      '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/>' +
      '<line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/>' +
      '<line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>';
    var backdrop = document.createElement('div');
    backdrop.className = 'toc-backdrop';
    var sheet = document.createElement('div');
    sheet.className = 'toc-sheet';
    var head = document.createElement('div');
    head.className = 'toc-sheet-head';
    head.innerHTML = '<strong>Contents</strong>';
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'toc-sheet-close';
    closeBtn.textContent = 'Close';
    head.appendChild(closeBtn);
    var list = document.createElement('div');
    list.className = 'toc-sheet-list';
    sheet.appendChild(head);
    sheet.appendChild(list);
    document.body.appendChild(fab);
    document.body.appendChild(backdrop);
    document.body.appendChild(sheet);

    function close() {
      backdrop.classList.remove('open');
      sheet.classList.remove('open');
    }
    function open() {
      backdrop.classList.add('open');
      sheet.classList.add('open');
      // Open on where you are, not on the top of a 60-entry list.
      var active = list.querySelector('a.active');
      if (active && active.scrollIntoView) active.scrollIntoView({ block: 'center' });
    }
    function move(from, to) {
      while (from.firstChild) to.appendChild(from.firstChild);
    }
    function place(isNarrow) {
      if (isNarrow) {
        move(tocEl, list);
        fab.classList.add('visible');
      } else {
        close();
        move(list, tocEl);
        fab.classList.remove('visible');
      }
    }
    fab.addEventListener('click', open);
    closeBtn.addEventListener('click', close);
    backdrop.addEventListener('click', close);
    list.addEventListener('click', function(e) {
      var a = e.target && e.target.closest ? e.target.closest('a') : null;
      if (a) close();
    });
    place(mq.matches);
    var onChange = function(e) { place(e.matches); };
    if (mq.addEventListener) mq.addEventListener('change', onChange);
    else if (mq.addListener) mq.addListener(onChange);
  }

  // Build TOC from md-body headings + scroll spy
  var mdBody = document.querySelector('.md-body');
  var mdLayout = document.querySelector('.md-layout');
  var tocEl = document.getElementById('md-toc');
  if (mdBody && tocEl) {
    var heads = mdBody.querySelectorAll('h1, h2, h3, h4');
    if (heads.length >= 2) {
      var ul = document.createElement('ul');
      var links = [];
      heads.forEach(function(h, i) {
        if (!h.id) h.id = 'toc-h-' + i;
        var li = document.createElement('li');
        li.className = h.tagName.toLowerCase();
        var a = document.createElement('a');
        a.href = '#' + h.id;
        a.textContent = h.textContent;
        li.appendChild(a);
        ul.appendChild(li);
        links.push({ a: a, h: h });
      });
      tocEl.appendChild(ul);
      // Back-to-top
      var backTop = document.createElement('div');
      backTop.className = 'back-top';
      backTop.innerHTML = '<a href="#top" title="Back to top">↑ Back to top</a>';
      tocEl.appendChild(backTop);
      backTop.querySelector('a').addEventListener('click', function(e) {
        e.preventDefault();
        window.scrollTo({ top: 0, behavior: 'smooth' });
      });
      // Scroll spy via IntersectionObserver
      if ('IntersectionObserver' in window) {
        // The top inset is the sticky header's height — embedded there is no
        // header, and spying 80px down from a viewport that starts at 0
        // marks the NEXT section active while you are still reading this one.
        var hdr = document.querySelector('.header');
        var topInset = hdr && getComputedStyle(hdr).display !== 'none' ? 80 : 12;
        var observer = new IntersectionObserver(function(entries) {
          entries.forEach(function(entry) {
            if (entry.isIntersecting) {
              var id = entry.target.id;
              links.forEach(function(pair) {
                pair.a.classList.toggle('active', pair.h.id === id);
              });
            }
          });
        }, { rootMargin: '-' + topInset + 'px 0px -60% 0px' });
        heads.forEach(function(h) { observer.observe(h); });
      }
      mountTocSheet(tocEl);
    } else {
      if (mdLayout) mdLayout.classList.add('md-no-toc');
    }
  }
  // Keyboard shortcuts
  document.addEventListener('keydown', function(e) {
    // Ignore when typing in an input / contenteditable
    var tag = (e.target && e.target.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || e.target.isContentEditable) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === 'c') {
      var btn = document.querySelector('[data-copy-path]');
      if (btn) { btn.click(); e.preventDefault(); }
    } else if (e.key === 'd') {
      var dl = document.querySelector('.btn-primary[download]');
      if (dl) { dl.click(); e.preventDefault(); }
    } else if (e.key === 'w') {
      var wrapBtn = document.querySelector('[data-toggle-wrap]');
      if (wrapBtn) { wrapBtn.click(); e.preventDefault(); }
    } else if (e.key === 's') {
      var srcTab = document.querySelector('.tab-btn[data-view="source"]');
      var renderedTab = document.querySelector('.tab-btn[data-view="rendered"]');
      if (srcTab && renderedTab) {
        (srcTab.classList.contains('active') ? renderedTab : srcTab).click();
        e.preventDefault();
      }
    }
  });
})();

// ---------------------------------------------------------------------------
// Immersive mode, driven by the host that frames this page.
//
// On a phone the two bars above a document — the host's header and whatever
// toolbar this branch draws — are about 10% of the screen and say nothing
// while you are reading. The host hides its own; this hides ours.
//
// A message rather than a query parameter, because a parameter changes the
// URL and reloads the frame: for a PDF that discards every page already
// fetched over the tunnel and the place you had scrolled to.
//
// Same-origin check on the sender, not on `e.source`: the host IS our parent,
// but a page may also be framed by the desktop shell (the HTML branch frames
// its own render), so identifying by origin is both sufficient and the only
// thing that holds in either arrangement.
(function () {
  window.addEventListener('message', function (e) {
    if (e.origin !== window.location.origin) return;
    var data = e.data;
    if (!data || data.csm !== 'set-chrome') return;
    document.documentElement.classList.toggle('no-chrome', data.visible === false);
  });
})();
