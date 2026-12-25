// Scheduled tasks, suggested tasks and playbooks: types and API calls.
import { request, type Effort } from "./api";

export type Mode = "single" | "mission";
export type Start = "latest" | "fresh" | "continue";

export interface Playbook {
  id: string;
  name: string;
  description: string;
  template: string;
  /** What {input} asks for (null: no input, or no label). */
  input_label: string | null;
  sections: string[];
  mode: Mode;
  model: string | null;
  effort: Effort | null;
  timeout_minutes: number | null;
  max_turns: number | null;
  /** Start from the base branch instead of building on the latest work. */
  fresh: boolean;
  builtin: string | null;
  needs_input: boolean;
  /** The report-sections instruction the server appends; "" when there are none. */
  suffix: string;
  created_at: number;
  updated_at: number;
}

export type PlaybookFields = Pick<Playbook, "name" | "description" | "template" | "input_label" | "sections" | "mode"
  | "model" | "effort" | "timeout_minutes" | "max_turns" | "fresh">;

export interface PlaybookList { items: Playbook[]; missing_builtins: string[] }

/** The prompt a playbook gives: the same as the server's playbooks.render. */
export function renderPlaybook(pb: Playbook, input: string): string {
  const text = pb.needs_input ? pb.template.split("{input}").join(input.trim()) : pb.template;
  return pb.suffix ? `${text.trimEnd()}\n\n${pb.suffix}` : text;
}

export interface ScheduleRun { id: string; state: string; created_at: number; finished_at: number | null; verify: string | null }

export interface Schedule {
  id: string;
  sandbox_id: string;
  sandbox_name: string | null;
  name: string | null;
  label: string;
  prompt: string | null;
  playbook_id: string | null;
  playbook_name: string | null;
  playbook_input: string | null;
  cron: string;
  tz: string;
  description: string | null;
  mode: Mode;
  model: string | null;
  effort: Effort | null;
  start: Start;
  enabled: boolean;
  next_at: number | null;
  next_label: string | null;
  last_fired_at: number | null;
  last_run: ScheduleRun | null;
  /** Its task is waiting in the sandbox's queue. */
  waiting: boolean;
  note: string | null;
  note_at: number | null;
  problem: string | null;
}

export interface ScheduleFields {
  sandbox_id: string;
  name: string | null;
  prompt: string | null;
  playbook_id: string | null;
  playbook_input: string | null;
  cron: string;
  tz: string;
  mode: Mode;
  model: string | null;
  effort: Effort | null;
  start: Start;
  enabled: boolean;
}

export type CronPreview =
  | { ok: true; expr: string; description: string; next: { at: number; label: string }[] }
  | { ok: false; error: string };

export type SuggestionKind = "markers" | "checks" | "failed" | "agent";

export interface Suggestion {
  id: string;
  sandbox_id: string;
  kind: SuggestionKind;
  fingerprint: string;
  title: string;
  detail: string;
  prompt: string;
  run_id: string | null;
  continue_from: string | null;
  data: { path: string; lines: [number, string][]; more: number } | null;
  created_at: number;
}

export interface Suggestions {
  sandbox_id: string;
  items: Suggestion[];
  weekly: boolean;
  scanned_at: number | null;
  note: string | null;
  dismissed: number;
  ideas_playbook: string | null;
  /** The ideas run going now, if any; ideas_waiting: one is queued. */
  ideas_run: { id: string; state: string } | null;
  ideas_waiting: boolean;
  started?: string | null;
}

const enc = encodeURIComponent;

export const automations = {
  playbooks: () => request<PlaybookList>("GET", "/playbooks"),
  createPlaybook: (body: PlaybookFields) => request<Playbook>("POST", "/playbooks", body),
  updatePlaybook: (id: string, body: PlaybookFields) => request<Playbook>("PUT", `/playbooks/${enc(id)}`, body),
  deletePlaybook: (id: string) => request<void>("DELETE", `/playbooks/${enc(id)}`),
  restorePlaybooks: () => request<PlaybookList & { added: string[] }>("POST", "/playbooks/restore"),

  schedules: () => request<{ items: Schedule[]; default_tz: string }>("GET", "/schedules"),
  createSchedule: (body: ScheduleFields) => request<Schedule>("POST", "/schedules", body),
  updateSchedule: (id: string, body: ScheduleFields) => request<Schedule>("PUT", `/schedules/${enc(id)}`, body),
  setScheduleEnabled: (id: string, enabled: boolean) => request<Schedule>("PATCH", `/schedules/${enc(id)}`, { enabled }),
  deleteSchedule: (id: string) => request<void>("DELETE", `/schedules/${enc(id)}`),
  runSchedule: (id: string) => request<Schedule>("POST", `/schedules/${enc(id)}/run`),
  preview: (cron: string, tz: string) =>
    request<CronPreview>("GET", `/schedules/preview?${new URLSearchParams({ cron, tz })}`),
  timezones: () => request<{ default: string; zones: string[] }>("GET", "/timezones"),

  suggestions: (sandboxId: string) => request<Suggestions>("GET", `/sandboxes/${enc(sandboxId)}/suggestions`),
  findTasks: (sandboxId: string) => request<Suggestions>("POST", `/sandboxes/${enc(sandboxId)}/suggestions/scan`),
  askForIdeas: (sandboxId: string) => request<Suggestions>("POST", `/sandboxes/${enc(sandboxId)}/suggestions/ask`),
  setWeekly: (sandboxId: string, weekly: boolean) =>
    request<Suggestions>("PATCH", `/sandboxes/${enc(sandboxId)}/suggestions`, { weekly }),
  restoreDismissed: (sandboxId: string) =>
    request<Suggestions>("POST", `/sandboxes/${enc(sandboxId)}/suggestions/restore`),
  queueSuggestion: (id: string) => request<Suggestions>("POST", `/suggestions/${enc(id)}/queue`),
  dismissSuggestion: (id: string) => request<Suggestions>("POST", `/suggestions/${enc(id)}/dismiss`),
};

/** Model aliases offered in the editors; a full model id can be typed too. */
export const MODEL_CHOICES = ["opus", "sonnet", "haiku", "fable"];

// Playbook and schedule names for run pages, fetched once a minute at most and shared.
let names: { at: number; data: Promise<{ playbooks: Map<string, string>; schedules: Map<string, string> }> } | null = null;

export function automationNames(): Promise<{ playbooks: Map<string, string>; schedules: Map<string, string> }> {
  if (!names || Date.now() - names.at > 60_000) {
    const data = Promise.all([automations.playbooks(), automations.schedules()]).then(([p, s]) => ({
      playbooks: new Map(p.items.map((x) => [x.id, x.name])),
      schedules: new Map(s.items.map((x) => [x.id, x.label])),
    }));
    names = { at: Date.now(), data };
    data.catch(() => { names = null; });
  }
  return names.data;
}

export function forgetAutomationNames() {
  names = null;
}
