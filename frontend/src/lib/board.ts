import { request, type Effort, type OwnerRequest, type ReviewState, type RunState } from "./api";

export type ColumnId = "running" | "needs_you" | "ready" | "failed" | "done";
export const COLUMN_IDS: ColumnId[] = ["running", "needs_you", "ready", "failed", "done"];

export type SourceKind = "queue" | "schedule" | "issue" | "pr" | "review" | "attempts" | "other";

interface CardBase {
  id: string;
  sandbox_id: string;
  sandbox_name: string;
  title: string;
  /** The time the card is about: started, finished, reviewed, queued or asked. */
  at: number;
  href: string;
}

export interface RunCard extends CardBase {
  kind: "run";
  run_id: string;
  state: RunState;
  review: ReviewState | null;
  verify: "passed" | "failed" | null;
  cost: number | null;
  /** Measured at the gateway at API list prices, rather than reported by the agent. */
  cost_estimated: boolean;
  started_at: number | null;
  finished_at: number | null;
  paused_seconds: number;
  account: string | null;
  model: string | null;
  effort: Effort | null;
  role: string | null;
  pr_url: string | null;
  pr_state: "open" | "merged" | "closed" | null;
  pr_fixes: number;
  source: string | null;
  source_kind: SourceKind | null;
  source_ref: string | null;
  /** First line of the error, for runs that failed. */
  error: string | null;
  /** It left commits. */
  changed: boolean;
  /** An open request waits on it (or on one of its builders). */
  needs_you: boolean;
  mission: { done: number; total: number } | null;
  /** How many runs its attempt group has. */
  attempts: number | null;
}

export interface QueuedCard extends CardBase {
  kind: "queued";
  position: number;
  paused: boolean;
  note: string | null;
  source: string | null;
  source_kind: SourceKind | null;
  source_ref: string | null;
  model: string | null;
  mode: string | null;
  continues: string | null;
}

export interface RequestCard extends CardBase {
  kind: "request";
  request_kind: OwnerRequest["kind"];
  body: string;
  run_id: string;
  run_title: string | null;
  deadline: number | null;
}

export type Card = RunCard | QueuedCard | RequestCard;

export interface BoardColumn {
  /** Cards shown; in Running, its runs (the queued tasks are counted in `queued`). */
  count: number;
  /** Cut at the server's limit: there are older ones. */
  more: boolean;
  queued?: number;
  items: Card[];
}

export interface Board {
  now: number;
  window_days: number;
  sandboxes: { id: string; name: string }[];
  columns: Record<ColumnId, BoardColumn>;
}

export interface BoardCounts {
  ready: number;
  needs_you: number;
}

export const boardApi = {
  board: (opts: { sandbox?: string | null; mine?: boolean }) => {
    const q = new URLSearchParams();
    if (opts.sandbox) q.set("sandbox_id", opts.sandbox);
    if (opts.mine) q.set("mine", "true");
    const s = q.toString();
    return request<Board>("GET", `/board${s ? `?${s}` : ""}`);
  },
  counts: () => request<BoardCounts>("GET", "/board/counts"),
};

export const COLUMN_LABEL: Record<ColumnId, string> = {
  running: "Running",
  needs_you: "Needs you",
  ready: "Ready for review",
  failed: "Failed",
  done: "Done",
};

export function columnEmptyText(id: ColumnId, days: number, filtered: boolean): string {
  const scope = filtered ? " here" : "";
  switch (id) {
    case "running":
      return `No agents running${scope}.`;
    case "needs_you":
      return "Nothing waiting on you.";
    case "ready":
      return `Nothing to review${scope}.`;
    case "failed":
      return `No failures in the last ${days} days.`;
    case "done":
      return `Nothing finished in the last ${days} days.`;
  }
}

/** On a phone, the tab to open with: what needs you first, then what's ready, then what's running. */
export function defaultColumn(board: Board): ColumnId {
  for (const id of ["needs_you", "ready", "running"] as ColumnId[]) {
    if (board.columns[id].items.length > 0) return id;
  }
  return "running";
}

export type Tone = "info" | "warning" | "success" | "danger" | "idle" | "review";

export const COLUMN_TONE: Record<ColumnId, Tone> = {
  running: "info",
  needs_you: "warning",
  ready: "review",
  failed: "danger",
  done: "idle",
};

/** The word (and colour) for where a card stands; the colour never carries it alone. */
export function cardStatus(card: Card): { label: string; tone: Tone } {
  if (card.kind === "queued") return { label: "Up next", tone: "idle" };
  if (card.kind === "request") return { label: REQUEST_LABEL[card.request_kind] ?? "Request", tone: "warning" };
  if (card.state === "queued") return { label: "Starting", tone: "info" };
  if (card.state === "running") return card.needs_you ? { label: "Waiting on you", tone: "warning" } : { label: "Running", tone: "info" };
  if (card.review === "pick") return { label: "Pick one", tone: "review" };
  if (card.review === "ready") return { label: "Ready for review", tone: "review" };
  if (card.review === "merged") return { label: "Merged", tone: "idle" };
  if (card.review === "discarded") return { label: "Discarded", tone: "idle" };
  if (card.review === "changes") return { label: "Changes asked", tone: "idle" };
  if (card.state === "failed") return { label: "Failed", tone: "danger" };
  if (card.state === "timed_out") return { label: "Timed out", tone: "danger" };
  if (card.state === "cancelled") return { label: "Cancelled", tone: "danger" };
  return { label: card.changed ? "Finished" : "No changes", tone: "idle" };
}

export const REQUEST_LABEL: Record<OwnerRequest["kind"], string> = {
  approval: "Approval",
  question: "Question",
  budget: "Budget",
  stuck: "Stuck",
  plan: "Plan",
};

/** A badge for work the owner didn't start by hand; null for the owner's own. */
export function sourceBadge(card: RunCard | QueuedCard): { label: string; title: string } | null {
  switch (card.source_kind) {
    case "queue":
      return { label: "Queue", title: "Started from the queue" };
    case "schedule":
      return { label: "Schedule", title: "Started by a schedule" };
    case "issue": {
      const n = card.source_ref?.split("#")[1];
      return { label: n ? `Issue #${n}` : "Issue", title: `Started from the issue ${card.source_ref ?? ""}`.trim() };
    }
    case "pr":
      return { label: "PR fix", title: "Fixing a pull request's review comments or checks" };
    case "review":
      return { label: "Your changes", title: "Making the changes you asked for in review" };
    case "attempts":
      return { label: "Attempts", title: "One of several attempts at the same prompt" };
    case "other":
      return { label: "Automation", title: card.source ?? "Started automatically" };
    default:
      return null;
  }
}

export function prLabel(card: RunCard): string | null {
  if (!card.pr_url && !card.pr_state) return null;
  const state = card.pr_state === "merged" ? "PR merged" : card.pr_state === "closed" ? "PR closed" : card.pr_state === "open" ? "PR open" : "PR";
  return card.pr_fixes > 0 ? `${state} · ${card.pr_fixes} fix${card.pr_fixes === 1 ? "" : "es"}` : state;
}

export function money(cost: number | null, estimated: boolean): string | null {
  if (cost == null) return null;
  return `${estimated ? "≈" : ""}$${cost < 10 ? cost.toFixed(2) : cost.toFixed(0)}`;
}

/** Working time so far, without the time spent waiting on the owner. */
export function elapsed(card: RunCard, now: number): string {
  if (!card.started_at) return "starting";
  const s = Math.max(0, Math.round(now - card.started_at - (card.paused_seconds ?? 0)));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function minutesLeft(deadline: number | null, now: number): string | null {
  if (!deadline) return null;
  const m = Math.max(0, Math.round((deadline - now) / 60));
  return m < 1 ? "under a minute left" : `${m} min left`;
}
