import { createRouter, createWebHistory, type RouteRecordRaw } from "vue-router";

import { lastSid } from "@/stores/ui";

// history mode with base '/m/' — matches vite.config.ts base + backend
// mobile_spa_fallback in mobile/backend_patch/mount.py.
//
// SCOPE (2026-08-19 chat-first redesign): the phone is a session companion. The
// home IS the immersive chat of the active session; the session list is a
// left drawer (not a route). Deep links land on /s/:sid. Everything else
// (missions/workflows/token analytics/…) lives on the desktop web UI.
//
// AMENDED 2026-08-30: plan quota is the one exception. "Can I keep going?" is a
// question you ask away from the desk, and it is READ-ONLY and tiny — two
// percentages the backend already caches. The rest of the token surface
// (filters, trends, CSV export, alert-rule authoring) stays on desktop.
//
// AMENDED 2026-08-31: quota is no longer a route either. `/usage` existed to
// hold an agent switcher and a re-probe button — not enough to earn a screen
// you must navigate to and back from one-handed. Both now live on the drawer's
// UsageCard: tap the card to switch agent, tap ↻ to probe. The path redirects
// so old bookmarks and the PWA shortcut don't dead-end.
const routes: RouteRecordRaw[] = [
  {
    path: "/",
    name: "home",
    component: () => import("@/views/ChatView.vue"),
    meta: { title: "Session" },
  },
  {
    path: "/s/:sid",
    name: "chat",
    component: () => import("@/views/ChatView.vue"),
    meta: { title: "Session" },
    // AMENDED 2026-09-08: a subagent gets a route, not a panel folded into the
    // tool card — the phone would then need nested scrolling, and "what is
    // open" would have a second source outside the route again.
    //
    // A CHILD route, so ChatView stays mounted underneath. The chat's scroll
    // position lives in the component; a sibling route would unmount it and
    // return the user to the bottom of a session they were reading in the
    // middle of.
    children: [
      {
        path: "a/:agentId",
        name: "subagent",
        component: () => import("@/views/SubagentView.vue"),
        meta: { title: "Subagent" },
      },
    ],
  },
  {
    path: "/notifications",
    name: "notifications",
    component: () => import("@/views/Notifications.vue"),
    meta: { title: "Notifications" },
  },
  // Retired: quota lives on the drawer's UsageCard now. Kept as an explicit
  // redirect rather than left to the catch-all so the intent is readable.
  { path: "/usage", redirect: "/" },
  // Retired deep links (old /sessions, /missions bookmarks) → chat home.
  { path: "/:pathMatch(.*)*", redirect: "/" },
];

const router = createRouter({
  history: createWebHistory("/m/"),
  routes,
});

// The route IS "which session is open". `/` carries no sid, so the remembered
// one is resolved HERE, once, on the way in — rather than letting the view
// keep a second, reactive source of truth and fall back to it.
//
// That fallback is what made one tap run boot() three times: the drawer wrote
// the store, the router wrote the route, and the view wrote the route back
// into the store, so the two took two extra rounds to agree. Each round cost a
// meta GET, a socket teardown and a fresh 400-event history frame over the
// tunnel — and the first round ran against the session being left, whose late
// response then put the old title back in the header.
router.beforeEach((to) => {
  if (to.name !== "home") return true;
  const last = lastSid();
  return last ? { name: "chat", params: { sid: last }, replace: true } : true;
});

export default router;
