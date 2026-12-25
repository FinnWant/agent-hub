// Thin client for the Kiln API. Same origin only; the session is an HttpOnly cookie.
// Mutating requests carry the CSRF header the backend requires.

export type SandboxState = "creating" | "running" | "stopped" | "error" | "destroyed";

export interface Sandbox {
  id: string;
  name: string;
  template: string;
  state: SandboxState;
  memory: number;
  memory_human: string;
  cpus: number;
  repo_url: string | null;
  base_branch: string | null;
  error: string | null;
  created_at: number;
  updated_at: number;
  allow_push: boolean;
  /** kiln.toml from the base branch, as the server read it (null: none). */
  repo_config?: string | null;
  /** Follow its runs' pull requests (CI and review comments go back to an agent). */
  follow_prs?: boolean;
  /** Take GitHub issues labelled for Kiln as queued tasks. */
  take_issues?: boolean;
  preview_port: number | null;
  preview_url: string | null;
  workspace_bytes: number | null;
  /** The project's checks, run by Kiln when the agent wants to stop and after each run. */
  verify_cmd: string | null;
  /** Per run, estimated at API list prices; the agent is held when it's reached. */
  budget_usd: number | null;
  /** Tool calls that need the owner's OK, one rule per line. */
  approval_rules: string | null;
  /** Queued tasks wait while this is on; the queue turns it on itself when a run goes wrong. */
  queue_paused: boolean;
  queue_note: string | null;
  /** The Claude account ("1" or "2") its runs use; null means account 1. */
  account: string | null;
  /** Quality gates beyond the checks. */
  quality: Quality;
  /** Runs are a lead with helpers: scouts and a reviewer. */
  team: boolean;
  memory_usage: number | null;
  last_run?: { id: string; state: RunState; created_at: number; finished_at: number | null } | null;
  /** Runs hidden from the list (housekeeping). */
  archived_runs?: number;
}

export interface Quality {
  /** Run after each file edit; {file} is the edited path. "" when off. */
  fast_cmd: string;
  /** Path patterns the agent may not change (relative to /workspace). */
  protected: string[];
  /** Writes a Cobertura report; coverage of the run's changed lines must reach the floor. */
  coverage_cmd: string;
  coverage_file: string;
  coverage_floor: number;
}

export interface QualityUpdate {
  fast_cmd?: string;
  /** One pattern per line. */
  protected?: string;
  coverage_cmd?: string;
  coverage_file?: string;
  coverage_floor?: number;
}

export interface Finding {
  id: number;
  run_id: string;
  kind: string;
  key: string;
  detail: string;
  created_at: number;
}

export interface Findings {
  by_kind: Record<string, number>;
  kinds: Record<string, string>;
  recurring: { kind: string; key: string; runs: number; times: number; last: number; detail: string }[];
  recent: Finding[];
  threshold: number;
}

export type RunState = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "timed_out";

/** A checked file sent with a prompt (images are rebuilt on the server). */
export interface Attachment {
  id: string;
  name: string;
  kind: "image" | "text";
  size: number;
  sha256: string;
  created_at: number;
}

export interface SearchResult {
  id: string;
  sandbox_id: string;
  sandbox_name: string | null;
  title: string;
  state: RunState;
  role: string | null;
  lead_run_id: string | null;
  created_at: number;
  finished_at: number | null;
  pinned: boolean;
  archived: boolean;
  pr_url: string | null;
  /** Where the words matched, a piece of that text, and the matched ranges in it. */
  match: { field: string; text: string; marks: [number, number][] } | null;
}

export type TidyGroup = "merged" | "archived" | "leftovers" | "old";
export interface TidyItem { run: string; what: string; title?: string; branch?: string; kind?: string }
export interface TidyPlan { sandbox_id: string; note: string | null; count: number; groups: Record<TidyGroup, TidyItem[]> }

/** ready: waiting for the owner; changes: sent back with comments; pick: attempts to choose from. */
export type ReviewState = "ready" | "changes" | "merged" | "discarded" | "pick";
export type Effort = "low" | "medium" | "high" | "xhigh" | "max";
export const EFFORTS: Effort[] = ["low", "medium", "high", "xhigh", "max"];

export const attachmentUrl = (id: string) => `/api/uploads/${encodeURIComponent(id)}`;

export interface Run {
  id: string;
  attachments?: Attachment[];
  /** Housekeeping: the owner's name for it (null: the prompt's first line), pinned, archived, and
   *  when Tidy up removed its branch. */
  title?: string | null;
  pinned?: boolean;
  archived?: boolean;
  tidied_at?: number | null;
  /** The owner's verdict on the run's work; see ReviewState. */
  review?: ReviewState | null;
  reviewed_at?: number | null;
  /** Chosen for this run (null: the configured default). */
  model?: string | null;
  effort?: Effort | null;
  /** Who started it: null (the owner), "queue", "schedule:<id>", "issue:<owner>/<repo>#<n>",
   *  "pr:<run id>" (fixing that run's pull request), "attempts". */
  source?: string | null;
  /** Attempts of one prompt: the group's run id, and which attempt this is. */
  group_id?: string | null;
  attempt?: number | null;
  /** Pushed to this branch (the pull request it fixes) instead of its own. */
  push_to?: string | null;
  pr_state?: "open" | "merged" | "closed" | null;
  pr_fixes?: number;
  /** The playbook its prompt came from. */
  playbook_id?: string | null;
  sandbox_id: string;
  /** The Claude account the run used, its mission, and its agent in that mission. */
  account: string | null;
  /** A lead with helpers, and the version of Kiln's role cards and skills it had. */
  team: boolean;
  roles_version: string | null;
  mission_id: string | null;
  agent_id: string | null;
  /** In a mission (a lead with builders): its role, and a builder's lead, task and worktree.
   *  Attempts: "attempts" is the group's run, "attempt" one of its agents (lead_run_id: the group). */
  role: "lead" | "builder" | "attempts" | "attempt" | null;
  lead_run_id: string | null;
  task_id: string | null;
  workdir: string | null;
  runner: string;
  prompt: string;
  state: RunState;
  branch: string | null;
  base_branch: string | null;
  commit_sha: string | null;
  pushed: boolean;
  exit_code: number | null;
  error: string | null;
  timeout: number;
  max_turns: number;
  cost_usd: number | null;
  num_turns: number | null;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  session_id: string | null;
  verify_cmd: string | null;
  verify: "passed" | "failed" | null;
  /** Times failing checks sent the agent back to work. */
  verify_attempts: number;
  /** The run this one continues (its branch and agent session). */
  parent_run_id: string | null;
  budget_usd: number | null;
  approval_rules: string | null;
  /** Measured at the Claude gateway; cost is an estimate at API list prices. */
  usage: RunUsage | null;
  cost_est: number | null;
  /** Seconds spent waiting on the owner (not counted against the time limit). */
  paused_seconds: number;
  /** The handoff report, once the run has ended. */
  report: RunReport | null;
  /** The checkpoint the branch was put back to, if it was. */
  rewound_to: number | null;
  /** The agent is running and reads messages (see `api.sendRunMessage`). */
  can_message: boolean;
  pr_url: string | null;
  /** The earlier run whose work this run's branch started from. */
  built_on: string | null;
  /** base | continue | on | merged (built_on's work was already in the base) | gone */
  start_mode: string | null;
}

export interface QueuedTask {
  id: string;
  sandbox_id: string;
  prompt: string;
  runner: string;
  timeout: number | null;
  max_turns: number | null;
  /** Continue the run before it instead of starting fresh from the base branch. */
  continue_previous: boolean;
  attachments?: Attachment[];
  model?: string | null;
  effort?: Effort | null;
  /** More than 1: starts as that many attempts. */
  attempts?: number | null;
  position: number;
  created_at: number;
}

export interface TaskQueue {
  paused: boolean;
  note: string | null;
  items: QueuedTask[];
  /** The run a queue change started right away, if any. */
  started?: Run | null;
}

/** Something a run needs the owner to decide (approval, question, budget). */
export interface OwnerRequest {
  id: string;
  run_id: string;
  sandbox_id: string;
  sandbox_name: string | null;
  kind: "approval" | "question" | "budget" | "stuck" | "plan";
  state: "pending" | "answered" | "expired" | "closed";
  title: string;
  body: string;
  options: string[];
  answer: { choice: string | null; text: string | null; amount: number | null } | null;
  created_at: number;
  answered_at: number | null;
  deadline: number | null;
  data: { spent?: number; budget?: number; tool?: string; rule?: string };
}

export type TaskState = "proposed" | "planned" | "running" | "done" | "failed" | "conflict" | "gate_failed"
  | "merged" | "cancelled";

export interface MissionTask {
  key: string;
  title: string;
  state: TaskState;
  spec: { objective: string; owns: string[]; contracts: string[]; acceptance_tests: string[]; done_when: string[];
    out_of_scope: string[] };
  depends_on: string[];
  runs: string[];
  report: { summary: string; files_changed: string[]; tests: string; assumptions: string[];
    open_questions: string[]; risks: string[] } | null;
  builder: { id: string; state: RunState; verify: string | null; branch: string | null; cost_est: number | null } | null;
  updated_at: number;
}

export interface MissionLogEntry {
  id: number;
  kind: "question" | "answer" | "decision" | "note" | "message" | "event";
  n: number | null;
  task: string | null;
  author: string;
  text: string;
  ref: number | null;
  created_at: number;
}

/** A mission lead's tasks, builders and log. */
export interface Mission {
  lead: string;
  tasks: MissionTask[];
  log: MissionLogEntry[];
  plan_request: string | null;
  limits: { builders: number; tasks: number; plan_gate: number };
}

export interface RunReport {
  summary: string;
  sections: Partial<Record<"Done" | "Not done" | "Assumptions" | "How to verify" | "Risks", string>>;
  facts: {
    state: RunState; error: string | null; minutes: number; waited_minutes: number;
    checks: "passed" | "failed" | null; check_rounds: number;
    files: number | null; insertions: number | null; deletions: number | null; file_names: string[];
    commit: string | null; pushed: boolean; cost_est: number | null; api_calls: number | null;
    checkpoints: number; questions: number; approvals: number; compactions: number; loops: number;
  };
}

export interface Checkpoint {
  run_id: string;
  n: number;
  sha: string;
  ts: number;
  seq: number;
  files: string[];
}

export interface RunUsage {
  requests: number;
  input: number;
  cache_read: number;
  cache_write: number;
  output: number;
  cost: number;
  unpriced: number;
  context: number;
  model: string;
}

export type RunEvent = { seq: number; ts: number; /** Set on a helper's events: the tool call that started it. */ parent?: string } & (
  | { type: "log"; kind: "text" | "tool" | "tool_result" | "system" | "stderr" | "stdout" | "result" | "error" | "user";
      text: string; name?: string; is_error?: boolean }
  | { type: "log"; kind: "check"; text: string; phase: "stop" | "final" | "edit" | "merge" | "setup"; passed: boolean;
      step?: "checks" | "protected" | "coverage" | "fast" | "review" | "merge" | "setup"; task?: string;
      exit_code?: number | null; timed_out?: boolean; seconds: number; attempt?: number; file?: string;
      percent?: number | null }
  /** A helper (subagent) the lead started, and its return. */
  | { type: "log"; kind: "agent"; id: string; role: string; text: string }
  | { type: "log"; kind: "agent_done"; id: string; is_error: boolean; text: string }
  /** The reviewer's verdict (gate 2), as Kiln read it. */
  | { type: "log"; kind: "review"; verdict: "approve" | "changes" | null; fingerprint: string | null; text: string }
  | { type: "log"; kind: "request"; request: string; request_kind: OwnerRequest["kind"]; title: string;
      text: string; options: string[] }
  | { type: "log"; kind: "answer"; request: string; state: "answered" | "expired"; text: string }
  | { type: "log"; kind: "checkpoint"; n: number; sha: string; files: string[]; text: string }
  | { type: "log"; kind: "loop"; text: string }
  /** Something in a mission: a plan, a builder starting or ending, a question, a merge. */
  | { type: "log"; kind: "mission"; text: string; task?: string; run?: string; plan?: boolean }
  | { type: "status"; state: RunState }
  | { type: "cost"; cost_usd: number | null; turns: number | null; duration_ms: number | null }
  | { type: "done"; state: RunState; error: string | null; commit: string | null; branch: string; pushed: boolean }
);

export interface FileEntry {
  name: string;
  type: "dir" | "file" | "link" | "other";
  size: number;
  target?: string;
}

export interface Browse {
  path: string;
  kind: "dir" | "file" | "link" | "other";
  size: number;
  entries?: FileEntry[];
  truncated?: boolean;
  content?: string;
  binary?: boolean;
  too_large?: boolean;
  limit?: number;
  target?: string;
}

export interface RunDiff {
  run: string;
  base: string;
  branch: string;
  files: { path: string; added: number | null; removed: number | null }[];
  size: number;
  patch?: string;
  too_large?: boolean;
}

export interface PreviewStatus {
  url: string | null;
  port: number;
  host_port: number | null;
  enabled: boolean;
  listening: "any" | "loopback" | "none" | "stopped";
  static_server?: boolean;
  has_index?: boolean;
  lists_directories?: boolean;
  /** The branch /workspace has checked out: what the preview serves. */
  branch?: string | null;
}

export interface PruneResult {
  containers: string[];
  volumes: string[];
  images: string[];
  bytes: number;
}

export interface PushInfo {
  available: boolean;
  public_key: string | null;
  devices: { label: string | null; endpoint_host: string; created_at: number; last_ok_at: number | null; endpoint: string }[];
}

export interface HubEvent {
  kind: "run.finished" | "run.failed" | "run.needs_you" | "run.budget" | "sandbox.problem" | "test";
  title: string;
  body: string;
  url?: string;
  sandbox?: string;
  run?: string;
  ts: number;
}

export interface Template {
  name: string;
  description: string;
  image: string;
  preview_port: number;
  built: boolean;
  check_hint: string;
  quality_hints: Partial<Record<"profile" | "fast_cmd" | "coverage_cmd" | "coverage_file" | "protected", string>>;
}

export interface SystemInfo {
  host: {
    cpus: number;
    load: [number, number, number];
    mem_total: number;
    mem_available: number;
    disk_total: number;
    disk_free: number;
  };
  caps: {
    max_concurrent_sandboxes: number;
    default_sandbox_memory: number;
    max_sandbox_memory: number;
    total_sandbox_memory: number;
    memory_reserve: number;
    default_sandbox_cpus: number;
    max_sandbox_cpus: number;
    min_free_disk: number;
  };
  sandboxes: { running: number; memory_used: number };
  can_start_default: boolean;
  blockers: string[];
  preview: { enabled: boolean; host: string | null; ports: string };
  agent: {
    claude_token: boolean;
    /** Claude accounts with a token on the server, e.g. ["1", "2"]. */
    claude_accounts: string[];
    /** Team runs: the models of the lead and its helpers. */
    team: { lead: string | null; scout: string; reviewer: string; roles_version: string; builder: string;
      max_builders: number };
    /** Whether any GitHub access (an app or a token) is set up. */
    github_token: boolean;
    /** How Kiln reaches GitHub: an app (a token per repository and step) or one fine-grained token. */
    github?: { mode: "app" | "token" | null; app_id: string | null };
    model: string | null;
    run_timeout_default: number;
    mission_timeout_default?: number;
    run_timeout_max: number;
    run_max_turns_default: number;
  };
  /** Attachment limits: bytes per image (before it's rebuilt) and per text file, files per request. */
  uploads?: { max_image: number; max_text: number; max_files: number };
}

export interface AccountUsage {
  runs: number;
  requests: number;
  input: number;
  output: number;
  cache_read: number;
  /** Estimated at API list prices; a subscription isn't billed per token. */
  cost_est: number;
}

export interface Account {
  id: string;
  label: string;
  configured: boolean;
  /** At its usage limit until then (Unix seconds); null when it isn't. */
  limited_until: number | null;
  utilization: Record<string, number>;
  checked_at: number | null;
  usage: { "5h": AccountUsage; "7d": AccountUsage };
  running: number;
  sandboxes: { id: string; name: string }[];
}

export interface AuditEntry {
  id: number;
  ts: number;
  ip: string;
  action: string;
  target: string | null;
  ok: boolean;
  detail: Record<string, unknown> | null;
}

export interface Health {
  status: string;
  version: string;
  docker: boolean;
  demo: boolean;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public reasons: string[] = [],
  ) {
    super(message);
  }
}

let onUnauthorized: () => void = () => {};
export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn;
}

function messageFrom(body: unknown, status: number): string {
  if (body && typeof body === "object" && "detail" in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === "string") return d;
    // FastAPI validation errors: [{loc, msg}]
    if (Array.isArray(d) && d.length) {
      return d
        .map((e: { loc?: unknown[]; msg?: string }) => {
          const field = e.loc?.filter((p) => p !== "body").join(".");
          return field ? `${field}: ${e.msg}` : e.msg;
        })
        .join("; ");
    }
  }
  return `Request failed (${status})`;
}

/** For the feature modules in lib/ that add their own calls. */
export async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (method !== "GET") headers["X-Requested-With"] = "agent-hub";
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(`/api${path}`, {
    method,
    headers,
    credentials: "same-origin",
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 204) return undefined as T;
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 401 && path !== "/auth/login") onUnauthorized();
    throw new ApiError(res.status, messageFrom(data, res.status), (data && data.reasons) || []);
  }
  return data as T;
}

/** Send a file's bytes as the request body (no multipart); the server checks and stores it. */
async function uploadFile(file: Blob, name: string): Promise<Attachment> {
  const res = await fetch(`/api/uploads?name=${encodeURIComponent(name.slice(0, 200))}`, {
    method: "POST",
    headers: { "X-Requested-With": "agent-hub", "Content-Type": "application/octet-stream" },
    credentials: "same-origin",
    body: file,
  });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 401) onUnauthorized();
    throw new ApiError(res.status, res.status === 413 && !data ? "That file is too large" : messageFrom(data, res.status), []);
  }
  return data as Attachment;
}

export const api = {
  upload: uploadFile,
  deleteUpload: (id: string) => request<void>("DELETE", `/uploads/${encodeURIComponent(id)}`),
  health: () => request<Health>("GET", "/health"),
  me: () => request<{ authenticated: boolean }>("GET", "/auth/me"),
  login: (password: string) => request<{ ok: boolean }>("POST", "/auth/login", { password }),
  logout: () => request<{ ok: boolean }>("POST", "/auth/logout"),
  system: () => request<SystemInfo>("GET", "/system"),
  templates: () => request<Template[]>("GET", "/templates"),
  sandboxes: () => request<Sandbox[]>("GET", "/sandboxes"),
  liveRuns: () => request<(Run & { sandbox_name: string | null })[]>("GET", "/runs"),
  sandbox: (id: string) => request<Sandbox>("GET", `/sandboxes/${encodeURIComponent(id)}`),
  createSandbox: (body: {
    name: string;
    template: string;
    memory: string;
    cpus: number;
    repo_url?: string;
    base_branch?: string;
  }) => request<Sandbox>("POST", "/sandboxes", body),
  start: (id: string) => request<Sandbox>("POST", `/sandboxes/${encodeURIComponent(id)}/start`),
  stop: (id: string) => request<Sandbox>("POST", `/sandboxes/${encodeURIComponent(id)}/stop`),
  destroy: (id: string) => request<void>("DELETE", `/sandboxes/${encodeURIComponent(id)}`),
  accounts: () => request<Account[]>("GET", "/accounts"),
  updateSandbox: (id: string, body: { allow_push?: boolean; verify_cmd?: string; budget_usd?: number; base_branch?: string;
    approval_rules?: string; account?: string; quality?: QualityUpdate; team?: boolean }) =>
    request<Sandbox>("PATCH", `/sandboxes/${encodeURIComponent(id)}`, body),
  findings: (id: string) => request<Findings>("GET", `/sandboxes/${encodeURIComponent(id)}/findings`),
  runs: (sandboxId: string, archived = false) =>
    request<Run[]>("GET", `/sandboxes/${encodeURIComponent(sandboxId)}/runs${archived ? "?archived=true" : ""}`),
  updateRun: (id: string, body: { title?: string; pinned?: boolean; archived?: boolean }) =>
    request<Run>("PATCH", `/runs/${encodeURIComponent(id)}`, body),
  search: (q: string) => request<{ q: string; results: SearchResult[] }>("GET", `/search?q=${encodeURIComponent(q)}`),
  tidyPlan: (sandboxId: string) => request<TidyPlan>("GET", `/sandboxes/${encodeURIComponent(sandboxId)}/tidy`),
  tidy: (sandboxId: string, groups: TidyGroup[]) =>
    request<{ done: Partial<Record<TidyGroup, number>>; plan: TidyPlan }>(
      "POST", `/sandboxes/${encodeURIComponent(sandboxId)}/tidy`, { groups }),
  startRun: (sandboxId: string, body: { prompt: string; runner?: string; timeout_minutes?: number;
    max_turns?: number; continue_from?: string; fresh?: boolean; build_on?: string; mode?: "single" | "mission";
    attachments?: string[]; model?: string; effort?: Effort; playbook_id?: string }) =>
    request<Run>("POST", `/sandboxes/${encodeURIComponent(sandboxId)}/runs`, body),
  run: (id: string) => request<Run>("GET", `/runs/${encodeURIComponent(id)}`),
  mission: (runId: string) => request<Mission>("GET", `/runs/${encodeURIComponent(runId)}/mission`),
  openPr: (id: string, draft = false) => request<Run>("POST", `/runs/${encodeURIComponent(id)}/pr`, { draft }),
  checkout: (id: string, branch: string) =>
    request<{ branch: string }>("POST", `/sandboxes/${encodeURIComponent(id)}/checkout`, { branch }),
  syncSandbox: (id: string) => request<{ message: string }>("POST", `/sandboxes/${encodeURIComponent(id)}/sync`),
  queue: (sandboxId: string) => request<TaskQueue>("GET", `/sandboxes/${encodeURIComponent(sandboxId)}/queue`),
  enqueue: (sandboxId: string, body: { prompt: string; runner?: string; timeout_minutes?: number; max_turns?: number;
    continue_previous?: boolean; attachments?: string[]; model?: string; effort?: Effort; mode?: "single" | "mission";
    fresh?: boolean; playbook_id?: string }) =>
    request<TaskQueue>("POST", `/sandboxes/${encodeURIComponent(sandboxId)}/queue`, body),
  setQueuePaused: (sandboxId: string, paused: boolean) =>
    request<TaskQueue>("PATCH", `/sandboxes/${encodeURIComponent(sandboxId)}/queue`, { paused }),
  dequeue: (sandboxId: string, taskId: string) =>
    request<TaskQueue>("DELETE", `/sandboxes/${encodeURIComponent(sandboxId)}/queue/${encodeURIComponent(taskId)}`),
  moveQueued: (sandboxId: string, taskId: string, offset: number) =>
    request<TaskQueue>("POST", `/sandboxes/${encodeURIComponent(sandboxId)}/queue/${encodeURIComponent(taskId)}/move`, { offset }),
  cancelRun: (id: string) => request<Run>("POST", `/runs/${encodeURIComponent(id)}/cancel`),
  requests: (params: { state?: OwnerRequest["state"]; run?: string; limit?: number } = {}) =>
    request<OwnerRequest[]>("GET", `/requests?${new URLSearchParams(
      Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]))}`),
  answerRequest: (id: string, body: { choice?: string; text?: string; amount?: number }) =>
    request<OwnerRequest>("POST", `/requests/${encodeURIComponent(id)}/answer`, body),
  ledger: (sandboxId: string) => request<{ exists: boolean; text: string }>("GET", `/sandboxes/${encodeURIComponent(sandboxId)}/ledger`),
  saveLedger: (sandboxId: string, text: string) =>
    request<{ exists: boolean; text: string }>("PUT", `/sandboxes/${encodeURIComponent(sandboxId)}/ledger`, { text }),
  checkpoints: (runId: string) => request<Checkpoint[]>("GET", `/runs/${encodeURIComponent(runId)}/checkpoints`),
  rewind: (runId: string, n: number) => request<Run>("POST", `/runs/${encodeURIComponent(runId)}/rewind`, { n }),
  sendRunMessage: (id: string, text: string) =>
    request<{ ok: boolean }>("POST", `/runs/${encodeURIComponent(id)}/messages`, { text }),
  files: (id: string, path: string) =>
    request<Browse>("GET", `/sandboxes/${encodeURIComponent(id)}/files?path=${encodeURIComponent(path)}`),
  runDiff: (runId: string) => request<RunDiff>("GET", `/runs/${encodeURIComponent(runId)}/diff`),
  preview: (id: string) => request<PreviewStatus>("GET", `/sandboxes/${encodeURIComponent(id)}/preview`),
  startStatic: (id: string) => request<PreviewStatus>("POST", `/sandboxes/${encodeURIComponent(id)}/preview/static`),
  stopStatic: (id: string) => request<PreviewStatus>("DELETE", `/sandboxes/${encodeURIComponent(id)}/preview/static`),
  measure: (id: string) => request<{ workspace_bytes: number | null }>("POST", `/sandboxes/${encodeURIComponent(id)}/measure`),
  prune: () => request<PruneResult>("POST", "/system/prune"),
  push: () => request<PushInfo>("GET", "/push"),
  pushSubscribe: (body: { endpoint: string; keys: Record<string, string>; label: string }) =>
    request<{ ok: boolean }>("POST", "/push/subscribe", body),
  pushUnsubscribe: (endpoint: string) => request<{ removed: boolean }>("POST", "/push/unsubscribe", { endpoint }),
  pushTest: () => request<{ sent: number; removed: number; failed: number }>("POST", "/push/test"),
  audit: (beforeId?: number, limit = 100) =>
    request<AuditEntry[]>("GET", `/audit?limit=${limit}${beforeId ? `&before_id=${beforeId}` : ""}`),
};

function wsBase(): string {
  return `${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/api`;
}

export function hubEventsUrl(): string {
  return `${wsBase()}/events`;
}

export function runEventsUrl(id: string): string {
  return `${wsBase()}/runs/${encodeURIComponent(id)}/events`;
}

export function terminalUrl(id: string, cols: number, rows: number): string {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}/api/sandboxes/${encodeURIComponent(id)}/terminal?cols=${cols}&rows=${rows}`;
}
