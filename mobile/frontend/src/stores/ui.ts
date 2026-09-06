import { defineStore } from "pinia";
import { ref } from "vue";

// UI shell state for the chat-first model: whether the session drawer is open,
// plus the "which session was I in" memory used to restore continuity on a
// cold start.
//
// WHICH SESSION IS OPEN IS THE ROUTE, and only the route. This store used to
// hold an `activeSid` ref that ChatView treated as a second source
// (`route.params.sid || ui.activeSid`) — while ChatView also wrote the route's
// value BACK into it. Tapping a drawer row set the store, the router then set
// the route, and boot() copied the route into the store: the two chased each
// other for two extra rounds, so one tap ran boot() three times, and the first
// of those ran against the session the user had just left. Three meta GETs,
// three socket teardowns, two redundant 400-event history frames per switch —
// and a header that showed the wrong session until the last GET landed.

const LAST_SID_KEY = "csm_last_sid";

/**
 * The session to reopen on a cold start.
 *
 * A memory, not state. The router guard is the only thing that turns it into
 * navigation, exactly once, at `/`. Deliberately a plain function over
 * localStorage rather than a reactive ref: nothing should be able to re-derive
 * "the open session" from it.
 */
export function lastSid(): string | null {
  try {
    return localStorage.getItem(LAST_SID_KEY);
  } catch {
    return null;
  }
}

export const useUiStore = defineStore("ui", () => {
  const drawerOpen = ref(false);

  /** Record the session we are in, for the next cold start. */
  function remember(sid: string) {
    if (!sid) return;
    try {
      localStorage.setItem(LAST_SID_KEY, sid);
    } catch {
      /* private mode — non-fatal, just lose continuity */
    }
  }

  /** Forget it — the session was stopped, so don't reopen it next launch. */
  function forget() {
    try {
      localStorage.removeItem(LAST_SID_KEY);
    } catch {
      /* private mode */
    }
  }

  function openDrawer() {
    drawerOpen.value = true;
  }
  function closeDrawer() {
    drawerOpen.value = false;
  }
  function toggleDrawer() {
    drawerOpen.value = !drawerOpen.value;
  }

  return {
    drawerOpen,
    remember,
    forget,
    openDrawer,
    closeDrawer,
    toggleDrawer,
  };
});

/** Best-effort haptic tick for key actions (send / interrupt / swipe-commit).
 *  navigator.vibrate is a no-op on iOS Safari / unsupported WebViews. */
export function haptic(ms = 12) {
  try {
    navigator.vibrate?.(ms);
  } catch {
    /* unsupported */
  }
}
