<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref, computed } from "vue";
import ChatShell from "@/layouts/ChatShell.vue";
import { useNotificationsStore } from "@/stores/notifications";
import { useSessionsStore } from "@/stores/sessions";
import { asSessionRowFrame } from "@/api/sessions";
import { useSessionEventsSocket, type ChatWebSocket } from "@/api/ws";
import { lightVars, darkVars } from "@/styles/theme";

// Initialize notifications app-wide so the header badge is live everywhere and
// realtime pushes arrive regardless of which tab is open (WS + poll fallback).
const notifications = useNotificationsStore();
const sessions = useSessionsStore();

// Session-row changes (status, current_tool, unread, title, …). Owned HERE,
// for the app's whole lifetime, for the same reason the notification stream is:
// the drawer lives inside a `van-popup` that mounts once and never unmounts,
// so hanging this off the drawer would tie "is my status live" to whether the
// user has ever pulled the drawer open. Both the drawer list and the chat
// header read the store this feeds, so one socket keeps them in agreement.
let sessionSocket: ChatWebSocket | null = null;

// Follow the system colour scheme for ALL Vant components (plain CSS media
// queries don't flip Vant's component tokens — ConfigProvider does).
const theme = ref<"light" | "dark">("light");
const themeVars = computed(() =>
  theme.value === "dark" ? darkVars : lightVars
);
let mql: MediaQueryList | null = null;
function syncTheme() {
  theme.value = mql?.matches ? "dark" : "light";
}

onMounted(() => {
  mql = window.matchMedia("(prefers-color-scheme: dark)");
  syncTheme();
  mql.addEventListener?.("change", syncTheme);

  // App-level ownership: near-realtime WS, reconnect catch-up, foreground
  // catch-up and a 15s polling safety net live for the whole app lifetime.
  notifications.startRealtime();

  // The socket replays a snapshot of the live rows on every (re)connect, so a
  // link that was down for a while doesn't leave stale statuses on screen —
  // there is no client-side catch-up bookkeeping to get wrong.
  sessionSocket = useSessionEventsSocket({
    onRaw: (data) => {
      const frame = asSessionRowFrame(data);
      if (frame) sessions.upsertMany(frame.sessions);
    },
  });
});

onBeforeUnmount(() => {
  mql?.removeEventListener?.("change", syncTheme);
  notifications.stopRealtime();
  sessionSocket?.close();
  sessionSocket = null;
});
</script>

<template>
  <van-config-provider
    :theme="theme"
    :theme-vars="themeVars"
    theme-vars-scope="global"
  >
    <ChatShell />
  </van-config-provider>
</template>
