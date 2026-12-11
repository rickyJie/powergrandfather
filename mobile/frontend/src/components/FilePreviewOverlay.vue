<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { showImagePreview, showToast } from "vant";
import { filesApi } from "@/api/files";

const props = defineProps<{
  sid: string;
  path: string;
  line?: number | null;
  show: boolean;
}>();

const emit = defineEmits<{ (e: "update:show", value: boolean): void }>();

const loading = ref(false);
const failed = ref(false);
const revision = ref(0);

// Kept in step with the backend's `_IMAGE_EXTS`. An image goes to the native
// viewer rather than the HTML shell, because pinch-zoom is a property of the
// TOP-level page: pinching inside the iframe scales the whole app around it,
// never the picture. That is why screenshots have been unmagnifiable, and no
// amount of CSS in the shell would have fixed it.
const IMAGE_EXTS = [
  ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico",
];

function isImage(path: string): boolean {
  const lower = path.toLowerCase();
  return IMAGE_EXTS.some((ext) => lower.endsWith(ext));
}

function filename(path: string): string {
  const parts = path.replace(/\\/g, "/").split("/");
  return parts.pop() || path;
}

function parentPath(path: string): string {
  const normalized = path.replace(/\\/g, "/");
  const idx = normalized.lastIndexOf("/");
  return idx > 0 ? normalized.slice(0, idx) : "";
}

const previewUrl = computed(() => {
  if (!props.path) return "";
  const base = filesApi.previewUrl(props.path, props.sid, { embed: true });
  return `${base}${base.includes("?") ? "&" : "?"}preview_revision=${revision.value}`;
});

const displayName = computed(() => {
  const name = filename(props.path);
  return props.line ? `${name}:${props.line}` : name;
});

function close() {
  emit("update:show", false);
}

function refresh() {
  failed.value = false;
  loading.value = true;
  revision.value += 1;
}

function onLoad() {
  loading.value = false;
  failed.value = false;
  // The shell starts with its chrome shown; a freshly loaded frame has to be
  // told again, or immersive mode silently lapses on every navigation.
  syncFrameChrome();
}

function onError() {
  loading.value = false;
  failed.value = true;
}

// ---- fullscreen ----------------------------------------------------------
// On a 915px phone the two bars above a document — this header and the
// preview's own toolbar — are ~10% of the screen and neither says anything
// while you are reading. Immersive mode drops both.
//
// Remembered rather than per-open: someone who wants the document to fill the
// screen wants that for the next file too, and re-toggling on every open is
// the kind of friction that makes a mode unused.
const IMMERSIVE_KEY = "csm.preview.immersive";
const frameEl = ref<HTMLIFrameElement | null>(null);
const immersive = ref(localStorage.getItem(IMMERSIVE_KEY) === "1");

/** Tell the framed shell to hide its own toolbar too.
 *
 * By message, not by a query param: a param changes the URL, which reloads
 * the iframe — and reloading a PDF throws away the pages already fetched and
 * the place you had scrolled to. The shell and this app are same-origin, so
 * the message is addressed to our own origin rather than "*". */
function syncFrameChrome() {
  if (props.path.startsWith("s3://")) return;
  const win = frameEl.value?.contentWindow;
  if (!win) return;
  try {
    win.postMessage(
      { csm: "set-chrome", visible: !immersive.value },
      window.location.origin,
    );
  } catch {
    // Frame torn down mid-toggle — the next load reads the flag itself.
  }
}

function setImmersive(value: boolean) {
  immersive.value = value;
  localStorage.setItem(IMMERSIVE_KEY, value ? "1" : "0");
  syncFrameChrome();
}

const menuOpen = ref(false);
// "Open in browser" was in here and is now a toolbar button: on a phone it is
// the way to read a paper properly (the browser's own PDF viewer, pinch-zoom,
// share, save), and it was two taps behind an ellipsis. Refresh took its
// place in the menu — re-reading a file you are looking at is the rarer want.
const menuActions = [
  { name: "Copy path" },
  { name: "Download" },
  { name: "Refresh" },
];

async function copyPath() {
  try {
    await navigator.clipboard.writeText(props.path);
    showToast({ message: "Path copied", type: "success", duration: 1200 });
  } catch {
    // Clipboard needs a secure context; over a plain-HTTP tunnel it is
    // simply absent. Say so instead of failing silently.
    showToast({ message: "Clipboard unavailable", type: "fail" });
  }
}

function download() {
  // `/api/files/raw` serves `Content-Disposition: inline` on purpose — the
  // HTML preview's iframe has to RENDER what it fetches. The HTML5 `download`
  // attribute is what overrides that, and only an anchor carries it, so
  // `window.open` here would just display the file again.
  const a = document.createElement("a");
  a.href = filesApi.rawUrl(props.path);
  a.download = filename(props.path);
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function onMenuSelect(action: { name: string }) {
  if (action.name === "Copy path") copyPath();
  else if (action.name === "Download") download();
  else refresh();
}

/**
 * Hand this file to the phone's own browser.
 *
 * `window.open` is all this needs in a real browser tab. Inside the Android
 * shell it needs help on the far side: a WebView with no `WebChromeClient`
 * refuses to create a second browsing context and does it SILENTLY — no
 * error, no request — which is why this action appeared to do nothing on the
 * phone. `WebViewActivity` now answers `onCreateWindow` by firing an
 * ACTION_VIEW intent, so the same one line reaches Chrome.
 *
 * Deliberately NOT the embedded URL: in a browser tab the shell's own header
 * is the only chrome there is — filename, copy path, download.
 */
function openSeparately() {
  if (!props.path) return;
  // No `noopener`: that feature makes `window.open` return null BY SPEC, and
  // null is the only way to detect that nothing opened — which is the failure
  // this whole action exists to stop being silent about. The target is our own
  // backend origin, so there is no opener to withhold anything from.
  const opened = window.open(filesApi.externalUrl(props.path, props.sid), "_blank");
  if (!opened) {
    showToast({ message: "浏览器没有接受这个链接", type: "fail" });
  }
}

watch(
  () => [props.show, props.path] as const,
  ([show, path], previous) => {
    if (show && path && !path.startsWith("s3://") && isImage(path)) {
      // Step aside for the native viewer rather than framing the picture in
      // an iframe that cannot be zoomed. Closing first keeps this popup from
      // sitting behind it holding a stale iframe.
      emit("update:show", false);
      showImagePreview({ images: [filesApi.rawUrl(path)], closeable: true });
      return;
    }
    if (show && path && (!previous?.[0] || path !== previous[1])) refresh();
    if (!show) loading.value = false;
  },
  { immediate: true },
);
</script>

<template>
  <van-popup
    :show="show"
    position="right"
    :style="{ width: '100%', height: '100%' }"
    @update:show="(value: boolean) => emit('update:show', value)"
    @closed="loading = false"
  >
    <section class="preview-shell" aria-label="File preview">
      <header v-if="!immersive" class="preview-head">
        <button type="button" class="icon-button" aria-label="Back to chat" @click="close">
          <van-icon name="arrow-left" size="21" />
        </button>
        <div class="preview-title">
          <strong>{{ displayName }}</strong>
          <span v-if="parentPath(path)" class="mono">{{ parentPath(path) }}</span>
        </div>
        <div class="preview-actions">
          <button
            v-if="!path.startsWith('s3://')"
            type="button"
            class="icon-button"
            aria-label="Open in browser"
            @click="openSeparately"
          >
            <van-icon name="share-o" size="19" />
          </button>
          <button
            type="button"
            class="icon-button"
            aria-label="Fullscreen"
            @click="setImmersive(true)"
          >
            <van-icon name="expand-o" size="19" />
          </button>
          <button
            type="button"
            class="icon-button"
            aria-label="More actions"
            @click="menuOpen = true"
          >
            <van-icon name="ellipsis" size="20" />
          </button>
        </div>
      </header>
      <div class="preview-body">
        <div v-if="loading" class="preview-loading">
          <van-loading size="22" />
          <span>Loading latest file…</span>
        </div>
        <div v-else-if="failed" class="preview-error">
          <van-icon name="warning-o" size="24" />
          <span>Could not load this file</span>
          <button type="button" class="retry-button" @click="refresh">Try again</button>
        </div>
        <iframe
          v-if="previewUrl"
          ref="frameEl"
          :key="previewUrl"
          class="preview-frame"
          :src="previewUrl"
          :sandbox="path.startsWith('s3://') ? 'allow-scripts' : undefined"
          :title="`Preview of ${displayName}`"
          @load="onLoad"
          @error="onError"
        />
        <!-- The only way out of immersive mode. Deliberately a real control
             rather than tap-to-reveal: a tap inside the frame is not
             observable from here, and the document under it has its own taps
             (links, the PDF zoom buttons) that must keep working. -->
        <button
          v-if="immersive"
          type="button"
          class="immersive-exit"
          aria-label="Exit fullscreen"
          @click="setImmersive(false)"
        >
          <van-icon name="shrink" size="18" />
        </button>
      </div>
    </section>
    <!-- The framed shell drops its own header (see `embed`), and these two
         went with it. They were never the duplicated part — the filename and
         the back button were — so they move here rather than disappear. -->
    <van-action-sheet
      v-model:show="menuOpen"
      :actions="menuActions"
      cancel-text="Cancel"
      close-on-click-action
      @select="onMenuSelect"
    />
  </van-popup>
</template>

<style scoped>
.preview-shell {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  color: var(--text);
}

.preview-head {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: calc(env(safe-area-inset-top, 0px) + 6px) 8px 8px;
  border-bottom: 1px solid var(--outline-soft);
  background: var(--surface);
}

.icon-button {
  flex: none;
  width: 40px;
  height: 40px;
  display: grid;
  place-items: center;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: var(--text);
}

.icon-button:active {
  background: var(--surface-2);
}

.icon-button:disabled {
  opacity: 0.45;
}

.preview-title {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  text-align: left;
}

.preview-title strong,
.preview-title span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.preview-title strong {
  font-size: 15px;
}

.preview-title span {
  margin-top: 2px;
  color: var(--text-soft);
  font-size: 10px;
}

.preview-actions {
  display: flex;
  flex: none;
}

.preview-body {
  position: relative;
  flex: 1;
  min-height: 0;
  background: var(--bg);
}

.preview-loading {
  position: absolute;
  inset: 0;
  z-index: 1;
  display: grid;
  place-content: center;
  justify-items: center;
  gap: 10px;
  color: var(--text-soft);
  font-size: 13px;
  background: color-mix(in srgb, var(--bg) 92%, transparent);
}

.preview-error {
  position: absolute;
  inset: 0;
  z-index: 1;
  display: grid;
  place-content: center;
  justify-items: center;
  gap: 10px;
  color: var(--text-soft);
  font-size: 13px;
  background: var(--bg);
}

.retry-button {
  border: 1px solid var(--outline);
  border-radius: var(--radius-pill);
  padding: 7px 14px;
  background: var(--surface-1);
  color: var(--primary);
  font-weight: 600;
}

/* Sits over the frame's top-right corner. Small and translucent because it
   is permanently on screen in this mode — the alternative, tap-to-reveal,
   cannot work: a tap inside the frame is not observable from out here. */
.immersive-exit {
  position: absolute;
  top: calc(env(safe-area-inset-top, 0px) + 8px);
  right: 10px;
  width: 34px;
  height: 34px;
  display: grid;
  place-items: center;
  border: 0;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.42);
  color: #fff;
  backdrop-filter: blur(3px);
  z-index: 3;
}

.preview-frame {
  display: block;
  width: 100%;
  height: 100%;
  border: 0;
  /* Not #fff: the framed page follows the system theme, so a hard white here
     flashed on every open in dark mode before its stylesheet applied. */
  background: var(--bg);
}

.mono {
  font-family: var(--font-mono);
}
</style>
