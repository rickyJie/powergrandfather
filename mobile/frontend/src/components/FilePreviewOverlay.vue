<script setup lang="ts">
import { computed, ref, watch } from "vue";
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
  const base = filesApi.previewUrl(props.path, props.sid);
  return `${base}&preview_revision=${revision.value}`;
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
}

function onError() {
  loading.value = false;
  failed.value = true;
}

function openSeparately() {
  if (!previewUrl.value) return;
  window.open(previewUrl.value, "_blank", "noopener,noreferrer");
}

watch(
  () => [props.show, props.path] as const,
  ([show, path], previous) => {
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
      <header class="preview-head">
        <button type="button" class="icon-button" aria-label="Back to chat" @click="close">
          <van-icon name="arrow-left" size="21" />
        </button>
        <div class="preview-title">
          <strong>{{ displayName }}</strong>
          <span v-if="parentPath(path)" class="mono">{{ parentPath(path) }}</span>
        </div>
        <div class="preview-actions">
          <button
            type="button"
            class="icon-button"
            aria-label="Refresh preview"
            :disabled="loading"
            @click="refresh"
          >
            <van-icon name="replay" size="19" />
          </button>
          <button
            type="button"
            class="icon-button"
            aria-label="Open preview separately"
            @click="openSeparately"
          >
            <van-icon name="expand-o" size="20" />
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
          :key="previewUrl"
          class="preview-frame"
          :src="previewUrl"
          :title="`Preview of ${displayName}`"
          @load="onLoad"
          @error="onError"
        />
      </div>
    </section>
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

.preview-frame {
  display: block;
  width: 100%;
  height: 100%;
  border: 0;
  background: #fff;
}

.mono {
  font-family: var(--font-mono);
}
</style>
