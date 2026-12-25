// Attempts (one prompt to several agents, then you pick one) and the model and effort a run asks for.
import { EFFORTS, request, type Effort, type Run, type TaskQueue } from "./api";

/** Model aliases the composer offers; "" is the server's configured default. */
export const MODELS: { value: string; label: string }[] = [
  { value: "", label: "Default" },
  { value: "opus", label: "Opus" },
  { value: "sonnet", label: "Sonnet" },
  { value: "haiku", label: "Haiku" },
  { value: "fable", label: "Fable" },
];

export const EFFORT_CHOICES: { value: Effort | ""; label: string }[] = [
  { value: "", label: "Default" },
  ...EFFORTS.map((e) => ({ value: e, label: e === "xhigh" ? "Extra high" : e[0].toUpperCase() + e.slice(1) })),
];

export const ATTEMPT_COUNTS = [1, 2, 3, 4];

/** A group run and its attempts, in order. `limit`: how many attempts its sandbox can run at once. */
export interface AttemptGroup {
  group: Run;
  attempts: Run[];
  limit: number | null;
}

export interface AttemptsLimit {
  limit: number;
  max: number;
  memory_each: number;
}

export type Limits = { timeout_minutes?: number; max_turns?: number };

export const attemptsApi = {
  start: (sandboxId: string, body: Limits & { prompt: string; count: number; models?: (string | null)[];
    model?: string; effort?: Effort; fresh?: boolean; build_on?: string; attachments?: string[];
    playbook_id?: string }) =>
    request<AttemptGroup>("POST", `/sandboxes/${encodeURIComponent(sandboxId)}/attempts`, body),
  get: (runId: string) => request<AttemptGroup>("GET", `/runs/${encodeURIComponent(runId)}/attempts`),
  pick: (groupId: string, attemptId: string) =>
    request<AttemptGroup>("POST", `/runs/${encodeURIComponent(groupId)}/attempts/${encodeURIComponent(attemptId)}/pick`),
  discard: (groupId: string) => request<AttemptGroup>("POST", `/runs/${encodeURIComponent(groupId)}/attempts/discard`),
  limit: (sandboxId: string) => request<AttemptsLimit>("GET", `/sandboxes/${encodeURIComponent(sandboxId)}/attempts/limit`),
  /** Queue a task; with `attempts` > 1 it starts as attempts. */
  enqueue: (sandboxId: string, body: Limits & { prompt: string; continue_previous?: boolean; attachments?: string[];
    model?: string; effort?: Effort; attempts?: number; models?: (string | null)[];
    fresh?: boolean; playbook_id?: string; mode?: "single" | "mission" }) =>
    request<TaskQueue>("POST", `/sandboxes/${encodeURIComponent(sandboxId)}/queue`, body),
};

/** "opus" → "Opus"; a full model id stays as it is, without its "claude-" prefix. */
export function modelLabel(model: string): string {
  const alias = MODELS.find((m) => m.value === model);
  return alias ? alias.label : model.replace(/^claude-/, "");
}

export function effortLabel(effort: string): string {
  return EFFORT_CHOICES.find((e) => e.value === effort)?.label ?? effort;
}

/** The model a run asked for, or else the one it actually used (measured at the gateway). */
export function runModel(run: Run): { label: string; chosen: boolean } | null {
  if (run.model) return { label: modelLabel(run.model), chosen: true };
  if (run.usage?.model) return { label: modelLabel(run.usage.model), chosen: false };
  return null;
}

/** The run's model and effort in a few words, for the run list. */
export function choiceText(run: Run): string {
  const m = runModel(run);
  return [m?.label, run.effort ? effortLabel(run.effort) : null].filter(Boolean).join(" · ");
}

export type Choices = { model: string; effort: Effort | "" };
const KEY = (sandboxId: string) => `kiln.runChoices.${sandboxId}`;

/** The model and effort last used in this sandbox (a convenience: defaults when unavailable). */
export function loadChoices(sandboxId: string): Choices {
  try {
    const c = JSON.parse(localStorage.getItem(KEY(sandboxId)) ?? "{}");
    return {
      model: MODELS.some((m) => m.value === c.model) ? c.model : "",
      effort: EFFORT_CHOICES.some((e) => e.value === c.effort) ? c.effort : "",
    };
  } catch {
    return { model: "", effort: "" };
  }
}

export function saveChoices(sandboxId: string, c: Choices) {
  try {
    if (!c.model && !c.effort) localStorage.removeItem(KEY(sandboxId));
    else localStorage.setItem(KEY(sandboxId), JSON.stringify(c));
  } catch {
    /* private mode: remembered for this page only */
  }
}

/** Seconds a run took, or has taken so far. */
export function seconds(run: Run, now: number): number | null {
  if (!run.started_at) return null;
  return Math.max(0, Math.round((run.finished_at ?? now) - run.started_at));
}

export function clock(s: number): string {
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

export function costOf(run: Run): number | null {
  return run.usage?.cost ?? run.cost_est ?? run.cost_usd ?? null;
}
