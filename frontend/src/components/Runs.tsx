import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent } from "react";
import { api, ApiError, type Mission, type MissionTask, type TaskQueue, type Run, type RunEvent, type RunState,
  type Sandbox, type SystemInfo } from "../lib/api";
import { ago } from "../lib/format";
import { navigate, useQuery, withQuery } from "../lib/router";
import { Icon, Kbd, useToast } from "./ui";
import { RequestCard, usePendingRequests } from "./Requests";
import { LedgerButton, ReportCard, Timeline } from "./RunExtras";
import { Prose } from "./Prose";
import { LogBar, useLogPrefs } from "./LogLayout";
import { useRunEvents } from "../lib/useRunEvents";
import { AgentMap } from "./AgentMap";
import { AttachButton, AttachmentList, PendingAttachments, useAttachments } from "./Attachments";
import { RunTitle, TidyDialog, runTitle } from "./Housekeeping";
import { RUNS_CHANGED_EVENT } from "./SidebarActivity";
import { ReviewBar, ReviewTag } from "./ReviewBar";
import { RunChips, RunOptionsButton, RunOptionsPanel, optionsBody, useRunOptions } from "./AttemptsOptions";
import { AttemptOf, AttemptsPanel } from "./AttemptsPanel";
import { attemptsApi } from "../lib/attempts";
import { PlaybookPicker, RunOrigin } from "./PlaybookPicker";
import { IssueRef, PullRequestStatus } from "./PullRequestStatus";
import { EvidenceStrip } from "./EvidenceStrip";

const ACTIVE: RunState[] = ["queued", "running"];
const SUBMIT_KEY = /Mac|iPhone|iPad/.test(navigator.userAgent) ? "⌘↵" : "Ctrl ↵";

const STATE_LABEL: Record<RunState, string> = {
  queued: "Queued",
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  cancelled: "Cancelled",
  timed_out: "Timed out",
};

export function RunBadge({ state }: { state: RunState }) {
  return (
    <span className={`badge run-${state}`}>
      <span className={`dot run-dot-${state}`} aria-hidden />
      {STATE_LABEL[state]}
    </span>
  );
}

function duration(run: Run, now: number): string {
  if (!run.started_at) return "";
  const s = Math.max(0, Math.round((run.finished_at ?? now) - run.started_at));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, "0")}s`;
}

export default function Runs({ sb, system }: { sb: Sandbox; system: SystemInfo | null }) {
  const [runs, setRuns] = useState<Run[] | null>(null);
  // The open run is in the URL (?run=), so Back returns to the run you were reading before.
  const picked = useQuery().get("run");
  const setSelected = (rid: string) => rid !== picked && navigate(withQuery({ run: rid }));
  const [continuing, setContinuing] = useState<Run | null>(null);
  const [queue, setQueue] = useState<TaskQueue | null>(null);
  const [showArchived, setShowArchived] = useState(false);
  const [tidying, setTidying] = useState(false);
  const toast = useToast();

  const reload = useCallback(async () => {
    try {
      const [list, q] = await Promise.all([api.runs(sb.id, showArchived), api.queue(sb.id)]);
      // Pinned runs first; otherwise newest first, as the server sends them.
      setRuns([...list.filter((r) => r.pinned), ...list.filter((r) => !r.pinned)]);
      setQueue(q);
    } catch (e) {
      toast("error", (e as Error).message);
    }
  }, [sb.id, toast, showArchived]);
  const onQueue = (q: TaskQueue) => {
    setQueue(q);
    if (q.started) started(q.started);
  };

  useEffect(() => {
    reload();
    const t = setInterval(() => document.visibilityState === "visible" && reload(), 5000);
    return () => clearInterval(t);
  }, [reload]);

  const active = runs?.find((r) => ACTIVE.includes(r.state));
  const started = (run: Run) => {
    setRuns((rs) => [run, ...(rs ?? [])]);
    setSelected(run.id);
    setContinuing(null);
  };
  // A fresh run of the same task: same prompt, agent and limits, new branch from the base.
  const rerun = async (run: Run) => {
    try {
      const same = {
        prompt: run.prompt,
        ...(run.built_on ? { build_on: run.built_on } : { fresh: true }),
        timeout_minutes: Math.max(1, Math.round(run.timeout / 60)),
        max_turns: run.max_turns,
        ...(run.model ? { model: run.model } : {}),
        ...(run.effort ? { effort: run.effort } : {}),
      };
      if (run.role === "attempts") {
        const { attempts } = await attemptsApi.get(run.id);
        const models = attempts.map((a) => a.model ?? null);
        started((await attemptsApi.start(sb.id, { ...same, count: attempts.length,
          ...(models.some(Boolean) ? { models } : {}) })).group);
        return;
      }
      started(await api.startRun(sb.id, {
        ...same,
        runner: run.runner,
        ...(run.role === "lead" ? { mode: "mission" as const } : {}),
      }));
    } catch (e) {
      const err = e as ApiError;
      toast("error", err.reasons?.length ? err.reasons.join(" ") : err.message);
    }
  };
  const selected = picked ?? runs?.[0]?.id ?? null;
  // On a phone the run list and composer come before the run, so a run opened from a link
  // (Home, the board, a notification) is brought into view instead of being a long scroll away.
  const mainRef = useRef<HTMLElement>(null);
  const shownRun = !!picked && !!runs;
  useEffect(() => {
    if (shownRun && window.matchMedia("(max-width: 900px)").matches) mainRef.current?.scrollIntoView({ block: "start" });
  }, [picked, shownRun]);
  const latestWork = runs?.find((r) => r.state === "succeeded" && r.commit_sha && r.branch && !r.tidied_at
    && r.review !== "merged" && r.review !== "discarded") ?? null;
  const pushable = !!sb.repo_url && /^https:\/\/github\.com\//.test(sb.repo_url) && !!system?.agent.github_token;
  // A mission's builders aren't in the list (they belong to their lead's run): fetch one when opened.
  const [linked, setLinked] = useState<Run | null>(null);
  useEffect(() => {
    if (!selected || !runs || runs.some((r) => r.id === selected) || linked?.id === selected) return;
    api.run(selected).then((r) => r.sandbox_id === sb.id && setLinked(r)).catch(() => {});
  }, [selected, runs, linked, sb.id]);
  const current = runs?.find((r) => r.id === selected) ?? (linked?.id === selected ? linked : null);

  return (
    <div className={`runs${picked ? " has-picked" : ""}`}>
      <aside className="runs-side">
        <Composer sb={sb} system={system} busyRun={active ?? null} continuing={continuing} latestWork={latestWork}
          onClearContinue={() => setContinuing(null)}
          onStarted={started} onQueued={onQueue} />
        {queue && (queue.items.length > 0 || queue.paused) && (
          <QueueList sb={sb} queue={queue} onChange={onQueue} />
        )}
        <div className="runs-side-tools">
          <LedgerButton sandboxId={sb.id} disabled={sb.state !== "running"} />
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setTidying(true)}
            title="Remove merged branches and leftovers of finished runs, and archive old runs">
            <Icon name="broom" size={14} /> Tidy up
          </button>
          {(showArchived || (sb.archived_runs ?? 0) > 0) && (
            <button type="button" className="btn btn-ghost btn-sm" aria-pressed={showArchived}
              onClick={() => { setShowArchived((v) => !v); setRuns(null); }}>
              <Icon name="archive" size={14} /> {showArchived ? "Back to runs" : `Archived (${sb.archived_runs})`}
            </button>
          )}
        </div>
        {tidying && <TidyDialog sandboxId={sb.id} onClose={() => setTidying(false)} onDone={reload} />}
        <div className="runs-history" role="listbox" aria-label="Runs">
          {runs?.length === 0 && (
            <p className="muted" style={{ padding: "8px 4px", margin: 0 }}>{showArchived ? "No archived runs." : "No runs yet."}</p>
          )}
          {runs?.map((r) => (
            <button key={r.id} role="option" aria-selected={r.id === selected} className="run-item"
              onClick={() => setSelected(r.id)}>
              <span className="run-item-top">
                <span className={`dot run-dot-${r.state}`} aria-hidden />
                <span className="run-item-prompt">{runTitle(r)}</span>
                {r.pinned && <span className="run-item-pin" title="Pinned"><Icon name="pin" size={12} /></span>}
              </span>
              <span className="run-item-meta">
                <ReviewTag review={r.review} />
                {r.role === "lead" && "Mission · "}{STATE_LABEL[r.state]} · {ago(r.created_at)}
                {r.parent_run_id && ` · continues ${r.parent_run_id.slice(0, 6)}`}
                {r.built_on && ` · builds on ${r.built_on.slice(0, 6)}`}
                <IssueRef item={r} />
                {r.verify && ` · checks ${r.verify === "passed" ? "pass" : "fail"}`}
                {r.cost_usd != null && ` · $${r.cost_usd.toFixed(2)}`}
                {r.review === "pick" && <span className="run-item-pick"> · pick one</span>}
              </span>
              <span className="run-item-chips"><RunChips run={r} /></span>
            </button>
          ))}
        </div>
      </aside>
      <section className="runs-main" ref={mainRef}>
        {current ? (
          <RunView key={current.id} initial={current} system={system}
            onChange={(run) => setRuns((rs) => rs?.map((r) => (r.id === run.id ? run : r)) ?? rs)}
            onContinue={active || current.role === "builder" || current.role === "attempt"
              || (current.role === "attempts" && !current.commit_sha) ? undefined : setContinuing}
            onRerun={active || sb.state !== "running" || current.role === "builder" || current.role === "attempt"
              ? undefined : rerun}
            onOpen={setSelected}
            canPr={pushable && current.role !== "builder" && current.role !== "attempt"} />
        ) : (
          <div className="card empty" style={{ height: "100%", justifyContent: "center" }}>
            <h2>Give the agent a task</h2>
            <p>
              It works on a fresh <span className="mono">agent/&lt;run-id&gt;</span> branch in this sandbox. You
              watch it live, and its changes are committed for you to review.
            </p>
          </div>
        )}
      </section>
    </div>
  );
}

function Composer({ sb, system, busyRun, continuing, latestWork, onClearContinue, onStarted, onQueued }: {
  sb: Sandbox;
  system: SystemInfo | null;
  busyRun: Run | null;
  continuing: Run | null;
  latestWork: Run | null;
  onClearContinue: () => void;
  onStarted: (run: Run) => void;
  onQueued: (q: TaskQueue) => void;
}) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (continuing) inputRef.current?.focus();
  }, [continuing]);
  const [prompt, setPrompt] = useState("");
  const [minutes, setMinutes] = useState<number | "">("");
  const [turns, setTurns] = useState<number | "">("");
  const [advanced, setAdvanced] = useState(false);
  const [carryOn, setCarryOn] = useState(false);
  const [fresh, setFresh] = useState(false);
  const [mode, setMode] = useState<"single" | "mission">("single");
  const [playbookId, setPlaybookId] = useState<string | null>(null);
  const base = sb.base_branch ?? "the base branch";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const agent = system?.agent;
  const files = useAttachments(system);
  const [dragging, setDragging] = useState(false);
  const opts = useRunOptions(sb.id, sb.memory);

  const blocked = sb.state !== "running" ? "Start the sandbox to run the agent."
    : agent && !agent.claude_token ? "No Claude token is set on the server (python -m app.set_secret claude)."
    : null;
  // While a run is going, new tasks join the queue and start when it ends.
  const queueing = !!busyRun;
  const attemptsBlocked = continuing || (queueing && carryOn)
    ? "Attempts each start from the latest work or the base branch, so they can't continue a run."
    : mode === "mission" && (!queueing || playbookId) ? "Missions and attempts don't combine: a mission already splits the work across builders."
    : null;
  const choice = optionsBody(opts, !attemptsBlocked);

  const submit = async () => {
    if (!prompt.trim() || blocked || busy) return;
    if (files.uploading) {
      setError("Wait for the attached files to finish checking.");
      return;
    }
    if (files.failed) {
      setError("Remove the files that couldn't be attached first.");
      return;
    }
    setBusy(true);
    setError(null);
    const limits = {
      ...(minutes ? { timeout_minutes: Number(minutes) } : {}),
      ...(turns ? { max_turns: Number(turns) } : {}),
    };
    try {
      const several = choice.count > 1 ? { count: choice.count, ...(choice.models ? { models: choice.models } : {}) } : null;
      if (queueing) {
        onQueued(await attemptsApi.enqueue(sb.id, { prompt: prompt.trim(), ...limits, continue_previous: carryOn,
          ...(files.ids.length ? { attachments: files.ids } : {}), ...choice.choice,
          ...(several ? { attempts: several.count, models: several.models } : {}),
          ...(playbookId ? { playbook_id: playbookId, ...(fresh ? { fresh: true } : {}),
            ...(mode === "mission" && !carryOn ? { mode } : {}) } : {}) }));
        files.clear();
        setPrompt("");
        setPlaybookId(null);
        setFresh(false);
        setCarryOn(false);
        opts.done();
        return;
      }
      const common = {
        prompt: prompt.trim(),
        ...limits,
        ...choice.choice,
        ...(files.ids.length ? { attachments: files.ids } : {}),
        ...(playbookId ? { playbook_id: playbookId } : {}),
      };
      const run = several
        ? (await attemptsApi.start(sb.id, { ...common, ...several, ...(fresh ? { fresh: true } : {}) })).group
        : await api.startRun(sb.id, {
          ...common,
          ...(continuing ? { continue_from: continuing.id } : fresh ? { fresh: true } : {}),
          ...(mode === "mission" && !continuing ? { mode } : {}),
        });
      files.clear();
      setPrompt("");
      setPlaybookId(null);
      setFresh(false);
      opts.done();
      onStarted(run);
    } catch (e) {
      const err = e as ApiError;
      setError(err.reasons?.length ? err.reasons.join(" ") : err.message);
    } finally {
      setBusy(false);
    }
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      submit();
    }
  };

  // A mission's lead waits for its builders and merges them, all on one clock: a longer default.
  const defMin = mode === "mission" && !continuing
    ? Math.round((agent?.mission_timeout_default ?? 7200) / 60)
    : agent ? Math.round(agent.run_timeout_default / 60) : 30;
  const defTurns = agent?.run_max_turns_default ?? 50;

  return (
    <div className={`card composer ${dragging ? "is-dropping" : ""}`}
      onDragOver={(e) => {
        if (blocked || !Array.from(e.dataTransfer.types).includes("Files")) return;
        e.preventDefault();
        setDragging(true);
      }}
      onDragLeave={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
      }}
      onDrop={(e) => {
        if (blocked || !e.dataTransfer.files.length) return;
        e.preventDefault();
        setDragging(false);
        files.add(Array.from(e.dataTransfer.files));
      }}>
      {continuing && (
        <div className="composer-continue">
          <span>
            Continuing <span className="mono">{continuing.id.slice(0, 6)}</span>: {continuing.prompt.split("\n")[0]}
          </span>
          <button type="button" className="btn btn-ghost btn-sm btn-icon" onClick={onClearContinue}
            aria-label="Start a fresh run instead" title="Start a fresh run instead">
            <Icon name="clear" size={14} />
          </button>
        </div>
      )}
      {!continuing && (
        <PlaybookPicker value={playbookId} prompt={prompt} disabled={!!blocked} onPrompt={setPrompt}
          onClear={() => setPlaybookId(null)}
          onPick={(c) => {
            setPlaybookId(c.playbook.id);
            setPrompt(c.prompt);
            setMode(c.mode);
            setMinutes(c.timeout_minutes ?? "");
            setTurns(c.max_turns ?? "");
            setFresh(c.fresh);
            if (c.model) opts.setModel(c.model);
            if (c.effort) opts.setEffort(c.effort);
          }} />
      )}
      <label htmlFor="prompt" className="visually-hidden">Task for the agent</label>
      <textarea id="prompt" ref={inputRef} className="input composer-input" rows={4} maxLength={20000}
        placeholder={queueing ? "Queue a task; it starts when the current run ends"
          : continuing ? "What should the agent do next?"
          : sb.repo_url ? "e.g. Add a README section describing this project" : "Describe what the agent should build or change"}
        value={prompt} onChange={(e) => setPrompt(e.target.value)} onKeyDown={onKey} disabled={!!blocked}
        onPaste={(e) => {
          // A pasted screenshot becomes an attachment; pasted text stays text.
          const pasted = Array.from(e.clipboardData.files);
          if (pasted.length && !e.clipboardData.types.includes("text/plain")) {
            e.preventDefault();
            files.add(pasted);
          }
        }} />
      <PendingAttachments items={files.items} onRemove={files.remove} />
      {!queueing && !continuing && (
        <div className="segmented compact composer-mode" role="radiogroup" aria-label="Who works on it">
          <button type="button" role="radio" aria-checked={mode === "single"} onClick={() => setMode("single")}
            title="One agent (with its helpers, if the sandbox's team setting is on)">
            Single agent
          </button>
          <button type="button" role="radio" aria-checked={mode === "mission"} onClick={() => setMode("mission")}
            title={`A lead plans the work and hands parts to up to ${agent?.team?.max_builders ?? 3} builders, each in its own worktree; Kiln merges their work once the checks pass`}>
            Mission
          </button>
        </div>
      )}
      {!queueing && !continuing && mode === "mission" && (
        <p className="composer-note">
          A lead splits the work into tasks for up to {agent?.team?.max_builders ?? 3} builders working at once. Plans of
          more than 3 tasks wait for your approval. Costs more than a single agent; use it for work with
          independent parts.
        </p>
      )}
      {!queueing && !continuing && latestWork && (
        <div className="composer-builds">
          <span title={latestWork.prompt}>
            {fresh ? <>Starts fresh from <span className="mono">{base}</span></>
              : <>Builds on <span className="mono">{latestWork.id.slice(0, 6)}</span>: {latestWork.prompt.split("\n")[0]}</>}
          </span>
          <label className="composer-check">
            <input type="checkbox" checked={fresh} onChange={(e) => setFresh(e.target.checked)} />
            Start fresh from {base}
          </label>
        </div>
      )}
      {queueing && (
        <label className="composer-check">
          <input type="checkbox" checked={carryOn} onChange={(e) => setCarryOn(e.target.checked)} />
          Continue the run before it (same agent session) instead of a new session on its work
        </label>
      )}
      {advanced && (
        <div className="composer-advanced">
          <label>
            Time limit
            <input className="input num" type="number" min={1} max={agent ? agent.run_timeout_max / 60 : 240}
              placeholder={`${defMin}`} value={minutes} onChange={(e) => setMinutes(e.target.value ? Number(e.target.value) : "")} />
            <span>min</span>
          </label>
          <label>
            Turns
            <input className="input num" type="number" min={1} max={500} placeholder={`${defTurns}`} value={turns}
              onChange={(e) => setTurns(e.target.value ? Number(e.target.value) : "")} />
          </label>
        </div>
      )}
      <RunOptionsPanel opts={opts} blocked={attemptsBlocked} />
      {(error || blocked) && <p className={error ? "composer-error" : "composer-note"}>{error ?? blocked}</p>}
      <div className="composer-foot">
        <div className="composer-tools">
          <AttachButton onFiles={files.add} disabled={!!blocked} />
          <RunOptionsButton opts={opts} attemptsOk={!attemptsBlocked} />
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setAdvanced((a) => !a)}
            aria-expanded={advanced}>
            {minutes || defMin} min · {turns || defTurns} turns
          </button>
        </div>
        <button className="btn btn-primary" onClick={submit}
          disabled={!prompt.trim() || !!blocked || busy || files.uploading}>
          {busy ? (queueing ? "Adding…" : "Starting…") : queueing ? "Add to queue"
            : choice.count > 1 ? `Run ${choice.count} attempts` : "Run agent"} <Kbd>{SUBMIT_KEY}</Kbd>
        </button>
      </div>
    </div>
  );
}

function QueueList({ sb, queue, onChange }: { sb: Sandbox; queue: TaskQueue; onChange: (q: TaskQueue) => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const act = async (fn: () => Promise<TaskQueue>) => {
    setBusy(true);
    try {
      onChange(await fn());
    } catch (e) {
      const err = e as ApiError;
      toast("error", err.reasons?.length ? err.reasons.join(" ") : err.message);
    } finally {
      setBusy(false);
    }
  };
  const n = queue.items.length;
  return (
    <div className="card run-queue">
      <div className="run-queue-head">
        <strong>Queue</strong>
        <span className="muted">{n} task{n === 1 ? "" : "s"}{queue.paused ? " · paused" : ""}</span>
        <span className="spacer" />
        <button type="button" className="btn btn-ghost btn-sm" disabled={busy}
          onClick={() => act(() => api.setQueuePaused(sb.id, !queue.paused))}>
          {queue.paused ? <><Icon name="play" size={14} /> Resume</> : "Pause"}
        </button>
      </div>
      {queue.paused && queue.note && <p className="run-queue-note">{queue.note}</p>}
      <ol className="run-queue-items">
        {queue.items.map((t, i) => (
          <li key={t.id}>
            <span className="run-queue-prompt" title={t.prompt}>
              {t.prompt.split("\n")[0]}
              {t.continue_previous && <span className="muted"> · continues the run before</span>}
              {(t.attempts ?? 1) > 1 && <span className="muted"> · {t.attempts} attempts</span>}
              {!!t.attachments?.length && (
                <span className="muted"> · {t.attachments.length} file{t.attachments.length === 1 ? "" : "s"}</span>
              )}
            </span>
            <IssueRef item={t} link />
            <button type="button" className="btn btn-ghost btn-sm btn-icon" disabled={busy || i === 0}
              aria-label="Move up" title="Move up" onClick={() => act(() => api.moveQueued(sb.id, t.id, -1))}>
              <Icon name="arrowUp" size={14} />
            </button>
            <button type="button" className="btn btn-ghost btn-sm btn-icon" disabled={busy || i === n - 1}
              aria-label="Move down" title="Move down" onClick={() => act(() => api.moveQueued(sb.id, t.id, 1))}>
              <Icon name="arrowDown" size={14} />
            </button>
            <button type="button" className="btn btn-ghost btn-sm btn-icon" disabled={busy}
              aria-label="Remove from the queue" title="Remove" onClick={() => act(() => api.dequeue(sb.id, t.id))}>
              <Icon name="clear" size={14} />
            </button>
          </li>
        ))}
      </ol>
    </div>
  );
}

function RunView({ initial, onChange, onContinue, onRerun, onOpen, canPr, system }: {
  initial: Run;
  system: SystemInfo | null;
  onChange: (run: Run) => void;
  onContinue?: (run: Run) => void;
  onRerun?: (run: Run) => Promise<void>;
  onOpen?: (runId: string) => void;
  canPr: boolean;
}) {
  const [run, setRun] = useState(initial);
  const [now, setNow] = useState(Date.now() / 1000);
  const [cancelling, setCancelling] = useState(false);
  const [rerunning, setRerunning] = useState(false);
  const [opening, setOpening] = useState(false);
  const [details, setDetails] = useState(false);
  const openPr = async () => {
    setOpening(true);
    try {
      const r = await api.openPr(run.id);
      setRun(r);
      onChange(r);
      toast("success", "Pull request opened");
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setOpening(false);
    }
  };
  const toast = useToast();
  const active = ACTIVE.includes(run.state);

  const refresh = useCallback(async () => {
    try {
      const r = await api.run(initial.id);
      setRun(r);
      onChange(r);
    } catch {
      /* transient */
    }
  }, [initial.id, onChange]);

  const { events, conn } = useRunEvents(initial.id, refresh);
  // The sidebar's Live list follows runs starting and ending.
  useEffect(() => {
    window.dispatchEvent(new Event(RUNS_CHANGED_EVENT));
  }, [run.state]);
  const { items: openRequests, reload: reloadRequests } = usePendingRequests(initial.id, active);

  // Usage, budget and paused time change without log events: re-read the run while it's live.
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => document.visibilityState === "visible" && refresh(), 4000);
    return () => clearInterval(t);
  }, [active, refresh]);

  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => clearInterval(t);
  }, [active]);

  // Messages to the agent show as "not read yet" until the agent reads them (a `user` event);
  // it reads them in order, so message n is read once there are base + n + 1 user events.
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState<string[]>([]);
  const base = useRef<number | null>(null);
  const read = events.filter((e) => e.type === "log" && e.kind === "user").length;
  const unread = sent.filter((_, n) => read < (base.current ?? 0) + n + 1);
  const sendMessage = async () => {
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    try {
      await api.sendRunMessage(run.id, text);
      if (base.current === null) base.current = read;
      setSent((s) => [...s, text]);
      setDraft("");
      setFollow(true);
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSending(false);
    }
  };

  const cancel = async () => {
    setCancelling(true);
    try {
      setRun(await api.cancelRun(run.id));
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setCancelling(false);
    }
  };

  // Follow the bottom unless the reader scrolled up.
  const logRef = useRef<HTMLDivElement>(null);
  const [follow, setFollow] = useState(true);
  useLayoutEffect(() => {
    const el = logRef.current;
    if (el && follow) el.scrollTop = el.scrollHeight;
  }, [events, follow]);
  const onScroll = () => {
    const el = logRef.current;
    if (el) setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 40);
  };

  const cost = [...events].reverse().find((e) => e.type === "cost") as Extract<RunEvent, { type: "cost" }> | undefined;
  const costUsd = run.cost_usd ?? cost?.cost_usd ?? null;
  const turnsUsed = run.num_turns ?? cost?.turns ?? null;

  const [prefs, updatePrefs] = useLogPrefs();
  const viewRef = useRef<HTMLDivElement>(null);
  const headRef = useRef<HTMLElement>(null);
  // Keep following the bottom when the log's size or text size changes.
  useLayoutEffect(() => {
    const el = logRef.current;
    if (el && follow) el.scrollTop = el.scrollHeight;
  }, [prefs, follow]);
  useEffect(() => {
    if (!prefs.max) return;
    const onKey = (e: globalThis.KeyboardEvent) => e.key === "Escape" && updatePrefs({ max: false });
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [prefs.max, updatePrefs]);

  return (
    <div ref={viewRef} className={`card run-view ${prefs.max ? "is-log-max" : ""} ${!active && run.report ? "has-report" : ""}`}
      style={prefs.head != null ? ({ "--head-max": `${prefs.head}px` } as CSSProperties) : undefined}>
      <header className="run-head" ref={headRef}>
        <div className="run-head-top">
          <RunTitle run={run} active={active} onUpdated={(r) => { setRun(r); onChange(r); }}
            actions={<>
              {conn !== "live" && active && <span className="muted run-reconnecting">reconnecting…</span>}
              {!active && run.pr_url && (
                <a className="btn btn-sm" href={run.pr_url} target="_blank" rel="noreferrer">
                  Pull request <Icon name="external" size={14} />
                </a>
              )}
              {active && (
                <button className="btn btn-danger btn-sm" onClick={cancel} disabled={cancelling}>
                  <Icon name="stop" size={14} /> {cancelling ? "Cancelling…" : "Stop run"}
                </button>
              )}
            </>}
            more={[
              !active && onContinue && !!run.base_branch && run.runner === "claude-code" && {
                label: "Continue", hint: "A new run on this branch, in the same agent session", onSelect: () => onContinue(run),
              },
              !active && !run.pr_url && canPr && !!run.commit_sha && {
                label: opening ? "Opening pull request…" : "Open pull request", disabled: opening,
                hint: run.verify === "failed" ? "Its checks fail; the pull request says so" : `Into ${run.base_branch}`,
                onSelect: openPr,
              },
              !active && onRerun && {
                label: rerunning ? "Starting…" : "Rerun", disabled: rerunning, hint: "The same task from scratch, on a new branch",
                onSelect: async () => { setRerunning(true); try { await onRerun(run); } finally { setRerunning(false); } },
              },
            ]} />
          <div className="run-facts">
            <RunBadge state={run.state} />
            {run.verify && <CheckBadge passed={run.verify === "passed"} rounds={run.verify_attempts} />}
            {run.branch && <span className="mono run-branch" title={run.commit_sha ?? undefined}>{run.branch}{run.base_branch ? ` → ${run.base_branch}` : ""}</span>}
            <span className="num">{duration(run, now)}</span>
            {run.usage ? (
              <span className="num" title={usageTitle(run)}>
                ≈${run.usage.cost.toFixed(2)}{run.budget_usd ? ` of $${run.budget_usd.toFixed(2)}` : ""}
              </span>
            ) : costUsd != null && <span className="num" title="Estimated by Claude Code">${costUsd.toFixed(3)}</span>}
            {turnsUsed != null && <span className="num">{turnsUsed}/{run.max_turns} turns</span>}
            {run.pushed && <span className="run-pushed">pushed</span>}
            <RunChips run={run} />
            <button type="button" className="link-button run-details-toggle" aria-expanded={details}
              onClick={() => setDetails((d) => !d)}>
              {details ? "Hide details" : "Details"}
            </button>
          </div>
        </div>
        {run.role === "builder" && run.lead_run_id && (
          <p className="mission-builder-of">
            Builder for task <strong className="mono">{run.task_id}</strong> of a mission, in <span className="mono">{run.workdir}</span>.{" "}
            <button type="button" className="link-button" onClick={() => onOpen?.(run.lead_run_id!)}>Open the lead's run</button>
          </p>
        )}
        <AttemptOf run={run} onOpen={onOpen} />
        {details && (
          <div className="run-details">
            {(run.title || run.prompt.trim() !== runTitle(run)) && <RunPrompt text={run.prompt} />}
            <AttachmentList items={run.attachments} />
            <div className="run-meta">
              {run.commit_sha && <span>Commit <span className="mono" title={run.commit_sha}>{run.commit_sha.slice(0, 10)}</span></span>}
              {run.usage && run.usage.context > 0 && (
                <span className="num" title={`Prompt size of the last ${run.usage.model} call`}>
                  {Math.round(run.usage.context / 1000)}k context
                </span>
              )}
              <RunOrigin run={run} />
              <span>Run <span className="mono">{run.id}</span></span>
            </div>
          </div>
        )}
        <PullRequestStatus run={run} onOpen={onOpen} />
        {!active && <ReviewBar run={run} where="runs" onChange={(r) => { setRun(r); onChange(r); }} />}
        {run.error && !active && <div className="banner banner-danger" style={{ marginTop: 10 }}><div>{run.error}</div></div>}
        {!active && run.report && !(run.role === "attempts" && !run.commit_sha) && (
          <ReportCard run={run} onChange={(r) => { setRun(r); onChange(r); }} onContinue={onContinue} />
        )}
        {!active && <EvidenceStrip runId={run.id} events={events} />}
        <TeamStrip events={events} active={active} />
        {run.role === "lead" && <MissionPanel run={run} active={active} events={events} onOpen={onOpen} />}
        {run.role === "attempts" && (
          <AttemptsPanel group={run} active={active} onOpen={onOpen} onChange={(r) => { setRun(r); onChange(r); }} />
        )}
        <Timeline events={events} run={run} />
      </header>
      <LogBar prefs={prefs} update={updatePrefs} viewRef={viewRef} headRef={headRef} />
      {prefs.view === "agents" && <AgentMap run={run} events={events} active={active} system={system} onOpen={onOpen} />}
      <div className="run-log" ref={logRef} onScroll={onScroll} aria-live="polite" hidden={prefs.view !== "log"}
        style={prefs.zoom !== 1 ? { zoom: prefs.zoom } : undefined}>
        <LogEvents events={events} active={active} />
        {active && openRequests.map((r) => (
          <div key={r.id} className="ev"><RequestCard req={r} onDone={() => { reloadRequests(); refresh(); }} /></div>
        ))}
        {active && unread.map((text, i) => (
          <div key={`p${i}`} className="ev ev-user ev-user-pending">
            <span className="ev-user-label">You · not read yet</span>
            {text}
          </div>
        ))}
        {active && <div className="ev ev-pending"><span className="dot run-dot-running" /> working…</div>}
      </div>
      {!follow && prefs.view === "log" && (
        <button className="btn btn-sm jump" onClick={() => setFollow(true)}>Jump to latest <Icon name="arrowDown" size={14} /></button>
      )}
      {active && run.runner === "claude-code" && (
        <form className="run-steer" onSubmit={(e) => { e.preventDefault(); sendMessage(); }}>
          <textarea
            className="input run-steer-input"
            rows={1}
            maxLength={4000}
            placeholder="Message the agent while it works…"
            aria-label="Message the agent"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                sendMessage();
              }
            }}
          />
          <button className="btn btn-sm" type="submit" disabled={sending || !draft.trim()}>
            {sending ? "Sending…" : "Send"}
          </button>
        </form>
      )}
    </div>
  );
}

function usageTitle(run: Run): string {
  const u = run.usage!;
  const k = (n: number) => (n >= 10000 ? `${Math.round(n / 1000)}k` : String(n));
  return [
    `${u.requests} API calls, measured at the gateway`,
    `${k(u.input)} input, ${k(u.cache_read)} cache read, ${k(u.cache_write)} cache write, ${k(u.output)} output tokens`,
    "Cost estimated at API list prices (a subscription isn't billed per token)",
    u.unpriced ? `${u.unpriced} calls to models without a known price aren't counted` : "",
    run.paused_seconds > 1 ? `Waited ${Math.round(run.paused_seconds / 60)} min on you (not counted against the time limit)` : "",
  ].filter(Boolean).join("\n");
}

function CheckBadge({ passed, rounds }: { passed: boolean; rounds: number }) {
  const title = rounds ? `The agent was sent back ${rounds} time${rounds === 1 ? "" : "s"} by failing checks` : undefined;
  return (
    <span className={`badge ${passed ? "run-succeeded" : "run-failed"}`} title={title}>
      <Icon name={passed ? "check" : "clear"} size={12} />
      Checks {passed ? "pass" : "fail"}
    </span>
  );
}

type CheckEvent = Extract<RunEvent, { kind: "check" }>;

const STEP_NAME: Record<string, [string, string]> = {
  checks: ["Checks pass", "Checks fail"],
  protected: ["Protected files unchanged", "Protected files changed"],
  coverage: ["Changed lines covered", "Changed lines not covered"],
  fast: ["Fast check passes", "Fast check fails"],
  review: ["Reviewed and approved", "Review gate"],
  merge: ["Checks pass after the merge", "Checks fail after the merge: undone"],
  setup: ["Setup done", "Setup failed"],
};

function CheckLine({ e }: { e: CheckEvent }) {
  const [open, setOpen] = useState(!e.passed);
  const when = e.phase === "final" ? "after the run" : e.phase === "edit" ? `after editing ${e.file ?? "a file"}`
    : e.phase === "merge" ? `merging ${e.task ?? "a task"}` : e.phase === "setup" ? "before the agent started"
    : `before finishing, round ${e.attempt ?? 1}`;
  const [ok, bad] = STEP_NAME[e.step ?? "checks"] ?? STEP_NAME.checks;
  const result = e.passed ? ok : e.timed_out ? `${bad} (took too long)`
    : (e.step ?? "checks") === "checks" || e.step === "fast" || e.step === "setup" ? `${bad} (exit ${e.exit_code ?? "?"})` : bad;
  return (
    <div className={`ev ev-check ${e.passed ? "ev-check-pass" : "ev-check-fail"}`}>
      <button className="ev-check-head" onClick={() => setOpen((o) => !o)} aria-expanded={open} disabled={!e.text}>
        <Icon name={e.passed ? "check" : "clear"} size={14} />
        <strong>{result}</strong>
        <span className="muted">{when} · {e.seconds.toFixed(1)} s</span>
      </button>
      {open && e.text && <pre>{e.text}</pre>}
    </div>
  );
}

type AgentEvent = Extract<RunEvent, { kind: "agent" }>;
type AgentDone = Extract<RunEvent, { kind: "agent_done" }>;

/** The log, with each helper's events folded under the call that started it. */
function LogEvents({ events, active }: { events: RunEvent[]; active: boolean }) {
  const { children, done } = useMemo(() => {
    const children = new Map<string, RunEvent[]>();
    const done = new Map<string, AgentDone>();
    for (const e of events) {
      if (e.parent) children.set(e.parent, [...(children.get(e.parent) ?? []), e]);
      if (e.type === "log" && e.kind === "agent_done") done.set(e.id, e);
    }
    return { children, done };
  }, [events]);
  return (
    <>
      {events.map((e) => {
        if (e.parent) return null;
        if (e.type === "log" && e.kind === "agent_done") return null;
        if (e.type === "log" && e.kind === "agent") {
          return <HelperBlock key={e.seq} e={e} steps={children.get(e.id) ?? []} done={done.get(e.id)} active={active} />;
        }
        return <EventLine key={e.seq} e={e} />;
      })}
    </>
  );
}

function roleLabel(role: string): string {
  return role.split(":").pop() ?? role;
}

function HelperBlock({ e, steps, done, active }: { e: AgentEvent; steps: RunEvent[]; done?: AgentDone; active: boolean }) {
  const [open, setOpen] = useState(false);
  const state = done ? (done.is_error ? "failed" : "done") : active ? "running" : "stopped";
  const tools = steps.filter((s) => s.type === "log" && s.kind === "tool").length;
  return (
    <div className={`ev ev-helper ev-helper-${state}`}>
      <button className="ev-helper-head" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className={`ev-helper-caret ${open ? "open" : ""}`}><Icon name="chevron" size={12} /></span>
        <span className="badge ev-helper-role">{roleLabel(e.role)}</span>
        <span className="ev-helper-desc">{e.text || "(no description)"}</span>
        <span className="muted mono ev-helper-meta">
          {state === "running" ? <><span className="dot run-dot-running" /> working</> : state}
          {tools > 0 && ` · ${tools} step${tools === 1 ? "" : "s"}`}
        </span>
      </button>
      {open && (
        <div className="ev-helper-body">
          {steps.map((s) => <EventLine key={s.seq} e={s} />)}
          {done && <div className={`ev ev-helper-return ${done.is_error ? "ev-out-error" : ""}`}><pre>{done.text}</pre></div>}
        </div>
      )}
    </div>
  );
}

/** Lead → helpers, as a small tree above the log, once the lead has started any. */
const TASK_STATE: Record<MissionTask["state"], string> = {
  proposed: "awaiting approval",
  planned: "planned",
  running: "building",
  done: "ready to merge",
  failed: "failed",
  conflict: "merge conflict",
  gate_failed: "checks failed on merge",
  merged: "merged",
  cancelled: "cancelled",
};

/** A mission lead's task board, its builders, and the questions and decisions between them. */
function MissionPanel({ run, active, events, onOpen }: {
  run: Run;
  active: boolean;
  events: RunEvent[];
  onOpen?: (runId: string) => void;
}) {
  const [mission, setMission] = useState<Mission | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  const missionEvents = events.filter((e) => e.type === "log" && e.kind === "mission").length;
  useEffect(() => {
    let live = true;
    const load = () => api.mission(run.id).then((m) => live && setMission(m)).catch(() => {});
    load();
    if (!active) return () => { live = false; };
    const t = setInterval(() => document.visibilityState === "visible" && load(), 4000);
    return () => { live = false; clearInterval(t); };
  }, [run.id, active, missionEvents]);
  if (!mission) return null;
  const talk = mission.log.filter((l) => l.kind === "question" || l.kind === "answer" || l.kind === "decision");
  const why = [...mission.log].reverse().find((l) => l.kind === "note" && l.author === "lead");
  const merged = mission.tasks.filter((t) => t.state === "merged").length;
  const building = mission.tasks.filter((t) => t.state === "running").length;
  return (
    <section className="mission" aria-label="Mission">
      <div className="mission-head">
        <strong>Mission</strong>
        <span className="muted">
          {mission.tasks.length === 0 ? (active ? "the lead is planning" : "no tasks were planned")
            : `${merged}/${mission.tasks.length} tasks merged${building ? ` · ${building} building` : ""}`}
        </span>
        {mission.plan_request && <span className="badge badge-creating">plan awaits your approval</span>}
      </div>
      {mission.tasks.length === 0 && why && <p className="mission-why">{why.text}</p>}
      {mission.tasks.length > 0 && (
        <ul className="mission-tasks">
          {mission.tasks.map((t) => (
            <li key={t.key} className={`mission-task mission-task-${t.state}`}>
              <button type="button" className="mission-task-row" aria-expanded={open === t.key}
                onClick={() => setOpen((o) => (o === t.key ? null : t.key))}>
                <span className="mono mission-key">{t.key}</span>
                <span className="mission-title">{t.title}</span>
                {t.depends_on.length > 0 && <span className="muted mission-deps">after {t.depends_on.join(", ")}</span>}
                <span className={`mission-state mission-state-${t.state}`}>{TASK_STATE[t.state]}</span>
              </button>
              {open === t.key && (
                <div className="mission-task-detail">
                  <p>{t.spec.objective}</p>
                  <p className="mono muted">owns {t.spec.owns.join(", ")}
                    {t.spec.contracts.length > 0 && ` · contracts ${t.spec.contracts.join(", ")}`}
                    {t.spec.acceptance_tests.length > 0 && ` · tests ${t.spec.acceptance_tests.join(", ")}`}</p>
                  {t.report && <p><strong>Report:</strong> {t.report.summary}</p>}
                  {t.builder && (
                    <p className="mission-builder">
                      <button type="button" className="link-button" onClick={() => onOpen?.(t.builder!.id)}>
                        Open the builder's run
                      </button>
                      <span className="mono muted"> {t.builder.id} · {STATE_LABEL[t.builder.state]}
                        {t.builder.verify && ` · checks ${t.builder.verify === "passed" ? "pass" : "fail"}`}
                        {t.builder.cost_est != null && ` · ≈$${t.builder.cost_est.toFixed(2)}`}
                        {t.runs.length > 1 && ` · attempt ${t.runs.length}`}</span>
                    </p>
                  )}
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      {talk.length > 0 && (
        <details className="mission-talk">
          <summary>Questions and decisions ({talk.filter((l) => l.kind !== "answer").length})</summary>
          <ul>
            {talk.map((l) => (
              <li key={l.id}>
                <span className="mono mission-key">
                  {l.kind === "question" ? `Q-${l.n} · ${l.task}` : l.kind === "decision" ? `D-${l.n}` : `↳ Q-${l.ref}`}
                </span>{" "}
                {l.text}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

function TeamStrip({ events, active }: { events: RunEvent[]; active: boolean }) {
  const helpers = useMemo(() => {
    const done = new Set(events.flatMap((e) => (e.type === "log" && e.kind === "agent_done" ? [e.id] : [])));
    const byRole = new Map<string, { total: number; running: number }>();
    for (const e of events) {
      if (e.type !== "log" || e.kind !== "agent") continue;
      const r = byRole.get(roleLabel(e.role)) ?? { total: 0, running: 0 };
      r.total += 1;
      if (!done.has(e.id) && active) r.running += 1;
      byRole.set(roleLabel(e.role), r);
    }
    return [...byRole.entries()];
  }, [events, active]);
  if (helpers.length === 0) return null;
  return (
    <div className="team-strip" aria-label="Helpers">
      <span className="badge team-lead">lead</span>
      <span className="muted" aria-hidden>→</span>
      {helpers.map(([role, n]) => (
        <span key={role} className={`badge team-helper ${n.running ? "team-helper-running" : ""}`}
          title={n.running ? `${n.running} working now` : undefined}>
          {role} ×{n.total}{n.running ? ` · ${n.running} working` : ""}
        </span>
      ))}
    </div>
  );
}

function EventLine({ e }: { e: RunEvent }) {
  const [open, setOpen] = useState(false);
  if (e.type === "status") return null;
  if (e.type === "cost") return null;
  if (e.type === "done") {
    return (
      <div className={`ev ev-done ev-done-${e.state}`}>
        <RunBadge state={e.state} />
        <span>
          {e.commit ? <>Changes committed to <span className="mono">{e.branch}</span></> : "No commit"}
          {e.pushed && " and pushed"}
        </span>
      </div>
    );
  }
  switch (e.kind) {
    case "text":
      return <Prose className="ev ev-text" text={e.text} />;
    case "result":
      return <Prose className="ev ev-result" text={e.text} />;
    case "check":
      return <CheckLine e={e} />;
    case "request":
      return (
        <div className="ev ev-request">
          <Icon name="inbox" size={14} />
          <span>
            <strong>{e.request_kind === "question" ? "Asked you" : e.request_kind === "budget" ? "Over budget" : e.request_kind === "plan" ? "Plan for your approval" : "Wants your OK"}:</strong>{" "}
            {e.title}
          </span>
        </div>
      );
    case "answer":
      return <div className="ev ev-system">{e.text}</div>;
    case "checkpoint":
      return (
        <div className="ev ev-checkpoint" title={e.files.join("\n")}>
          <span className="ev-cp-dot" aria-hidden /> {e.text}
        </div>
      );
    case "review":
      return (
        <div className={`ev ev-review ${e.verdict === "approve" ? "ev-check-pass" : "ev-check-fail"}`}>
          <strong>Review: {e.verdict === "approve" ? "approved" : e.verdict === "changes" ? "changes asked for" : "no verdict"}</strong>
          {e.verdict !== "approve" && <pre>{e.text}</pre>}
        </div>
      );
    case "loop":
      return <div className="ev ev-loop"><Icon name="refresh" size={14} /> {e.text}</div>;
    case "mission":
      return <div className="ev ev-mission">{e.task && <span className="mono mission-key">{e.task}</span>} {e.text}</div>;
    case "user":
      return (
        <div className="ev ev-user">
          <span className="ev-user-label">You</span>
          {e.text}
        </div>
      );
    case "tool":
      return (
        <div className="ev ev-tool">
          <span className="ev-tool-name">{e.name}</span>
          <span className="ev-tool-arg">{e.text}</span>
        </div>
      );
    case "tool_result": {
      const lines = e.text.split("\n");
      const long = lines.length > 4 || e.text.length > 400;
      return (
        <div className={`ev ev-out ${e.is_error ? "ev-out-error" : ""}`}>
          <pre>{open || !long ? e.text : lines.slice(0, 4).join("\n").slice(0, 400) + " …"}</pre>
          {long && (
            <button className="ev-more" onClick={() => setOpen((o) => !o)}>
              {open ? "Show less" : `Show all ${lines.length} lines`}
            </button>
          )}
        </div>
      );
    }
    case "error":
      return <div className="ev ev-error">{e.text}</div>;
    case "stderr":
      return <div className="ev ev-stderr">{e.text}</div>;
    case "stdout":
      return <div className="ev ev-stdout">{e.text}</div>;
    default:
      return <div className="ev ev-system">{e.text}</div>;
  }
}

/** The run's prompt: the first few lines, with the rest a click away (no scroll box inside the header). */
function RunPrompt({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const long = text.split("\n").length > 3 || text.length > 320;
  return (
    <div className={`run-prompt ${long && !open ? "is-clamped" : ""}`}>
      <Prose text={text} />
      {long && (
        <button type="button" className="link-button run-prompt-toggle" onClick={() => setOpen((o) => !o)}>
          {open ? "Show less" : "Show the whole prompt"}
        </button>
      )}
    </div>
  );
}
