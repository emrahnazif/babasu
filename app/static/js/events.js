// Live UI sync: reports the active page to /api/view and listens to /api/events (SSE) so
// changes made by an external agent (CLI or MCP) refresh affected pages, then show a toast
// with Undo for that change. Never auto-reloads active editors (image or workflow canvas).
import { toast } from "./toast.js";
import { step } from "./undo.js";

const KEY = "changed"; // the toast to show after a reload

const params = new URLSearchParams(location.search);
fetch("/api/view", {
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify({
    path: location.pathname + location.search,
    title: document.title,
    where: params.get("where") || "",
  }),
}).catch(() => {});

function show({ label, changed, action_id }) {
  toast(label, changed, undefined, { label: "Undo", run: () => step(false, action_id) });
}

function shouldReload(event) {
  const path = location.pathname;
  // Never clobber an open annotation editor or workflow canvas with an automatic reload.
  if (path.startsWith("/images/") || path.startsWith("/studio/workflows/")) return false;
  const dsMatch = path.match(/^\/datasets\/(\d+)\b/);
  if (dsMatch && Array.isArray(event.dataset_ids) && event.dataset_ids.length > 0) {
    return event.dataset_ids.includes(Number(dsMatch[1]));
  }
  return true;
}

try {
  const kept = sessionStorage.getItem(KEY);
  sessionStorage.removeItem(KEY);
  if (kept) show(JSON.parse(kept));
} catch {} // no storage: nothing was kept

const pill = document.querySelector("[data-agent-pill]");

function updateAgentPill(agent) {
  if (!pill) return;
  pill.toggleAttribute("data-connected", Boolean(agent.client || agent.tool));
  pill.querySelector("[data-agent-label]").textContent =
    agent.tool ? `${agent.client || "Agent"} · ${agent.tool}` : (agent.client || "Connect Agent");
}

const source = new EventSource("/api/events");
source.onmessage = (msg) => {
  const event = JSON.parse(msg.data);
  if (event.type === "agent") {
    updateAgentPill(event);
  } else if (event.type === "changed") {
    if (!shouldReload(event)) return show(event);
    try {
      sessionStorage.setItem(KEY, JSON.stringify(event));
    } catch {
      return show(event);
    }
    location.reload();
  }
};
