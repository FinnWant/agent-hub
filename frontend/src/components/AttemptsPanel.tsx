import { useCallback, useEffect, useState } from "react";
import type { Run, RunState } from "../lib/api";
import { attemptsApi, clock, costOf, effortLabel, runModel, seconds, type AttemptGroup } from "../lib/attempts";
import { navigate } from "../lib/router";
import { Prose } from "./Prose";
import { Icon, useToast } from "./ui";
import "../styles/attempts.css";

const ACTIVE: RunState[] = ["queued", "running"];
const STATE: Record<RunState, string> = {
  queued: "Waiting", running: "Working", succeeded: "Succeeded", failed: "Failed", cancelled: "Cancelled",
  timed_out: "Timed out",
};

/** The attempts of a group run, live while they work, then side by side to pick the one to keep. */
export function AttemptsPanel({ group, active, onOpen, onChange }: {
  group: Run;
  active: boolean;
  onOpen?: (runId: string) => void;
  onChange: (run: Run) => void;
}) {
  const toast = useToast();
  const [data, setData] = useState<AttemptGroup | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [now, setNow] = useState(Date.now() / 1000);
  const live = active || !!data?.attempts.some((a) => ACTIVE.includes(a.state));

  const load = useCallback(async () => {
    try {
      setData(await attemptsApi.get(group.id));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [group.id]);
  useEffect(() => {
    load();
  }, [load, group.state, group.review]);
  useEffect(() => {
    if (!live) return;
    const t = setInterval(() => document.visibilityState === "visible" && load(), 3000);
    const tick = setInterval(() => setNow(Date.now() / 1000), 1000);
    return () => { clearInterval(t); clearInterval(tick); };
  }, [live, load]);

  const act = async (key: string, fn: () => Promise<AttemptGroup>, done: (g: AttemptGroup) => string) => {
    setBusy(key);
    try {
      const res = await fn();
      setData(res);
      onChange(res.group);
      toast("success", done(res));
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setBusy(null);
      setConfirming(false);
    }
  };

  if (!data) {
    return error ? <div className="banner banner-danger attempts-error"><div>{error}</div></div> : null;
  }
  const g = data.group;
  const atts = data.attempts;
  const picking = g.review === "pick" && !active;
  const pickedId = (g.report as { picked?: string | null } | null)?.picked;
  const picked = pickedId ? atts.find((a) => a.id === pickedId) : undefined;
  const running = atts.filter((a) => ACTIVE.includes(a.state)).length;
  const status = active ? (running ? `${running} of ${atts.length} working` : "starting")
    : picking ? "Compare them and pick the one to keep"
    : picked ? `You kept attempt ${picked.attempt}`
    : g.review === "discarded" ? "You kept none of them"
    : g.state === "cancelled" ? "Cancelled" : "None to keep";
  return (
    <section className={`attempts ${picking ? "is-picking" : ""}`} aria-label="Attempts">
      <div className="attempts-head">
        <strong>{atts.length} attempts</strong>
        <span className="muted">{status}</span>
        <span className="spacer" />
        {picking && (confirming ? (
          <span className="attempts-confirm" role="group" aria-label="Discard every attempt?">
            <span>Keep none of them?</span>
            <button type="button" className="btn btn-danger btn-sm" disabled={!!busy}
              onClick={() => act("discard", () => attemptsApi.discard(g.id), () => "Discarded all the attempts")}>
              {busy === "discard" ? "Discarding…" : "Discard all"}
            </button>
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => setConfirming(false)}>Cancel</button>
          </span>
        ) : (
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => setConfirming(true)}>Discard all</button>
        ))}
      </div>
      <ol className="attempts-grid">
        {atts.map((a) => (
          <AttemptCard key={a.id} run={a} now={now} picking={picking} busy={busy}
            kept={picked ? picked.id === a.id : undefined}
            onOpen={onOpen}
            onPick={() => act(a.id, () => attemptsApi.pick(g.id, a.id),
              (res) => `Kept attempt ${a.attempt}: its work is on ${res.group.branch}`)} />
        ))}
      </ol>
    </section>
  );
}

function AttemptCard({ run, now, picking, busy, kept, onOpen, onPick }: {
  run: Run;
  now: number;
  picking: boolean;
  busy: string | null;
  kept: boolean | undefined;
  onOpen?: (runId: string) => void;
  onPick: () => void;
}) {
  const live = ACTIVE.includes(run.state);
  const model = runModel(run);
  const secs = seconds(run, now);
  const cost = costOf(run);
  const f = run.report?.facts;
  const keepable = run.state === "succeeded" && !!run.commit_sha;
  const summary = run.report ? (run.report.sections?.Done ?? run.report.summary) : "";
  const title = `Attempt ${run.attempt}`;
  return (
    <li className={`attempt-card attempt-${run.state} ${kept ? "is-kept" : kept === false ? "is-dropped" : ""}`}
      aria-label={title}>
      <div className="attempt-top">
        <strong>{title}</strong>
        {kept ? <span className="badge attempt-kept"><Icon name="check" size={12} /> Kept</span> : (
          <span className={`badge run-${run.state}`}>
            <span className={`dot run-dot-${run.state}`} aria-hidden />
            {STATE[run.state]}
          </span>
        )}
      </div>
      <div className="attempt-chips">
        <span className={`run-chip ${model && !model.chosen ? "is-default" : ""}`}
          title={model?.chosen ? "Model chosen for this attempt" : "The default model"}>
          {model ? model.label : "Default model"}
        </span>
        {run.effort && <span className="run-chip">{effortLabel(run.effort)} effort</span>}
      </div>
      <dl className="attempt-facts">
        <div><dt>Time</dt><dd className="mono">{secs != null ? clock(secs) : "—"}</dd></div>
        <div><dt>Cost</dt><dd className="mono">{cost != null ? `≈$${cost.toFixed(2)}` : "—"}</dd></div>
        <div>
          <dt>Checks</dt>
          <dd className={run.verify === "passed" ? "attempt-pass" : run.verify === "failed" ? "attempt-fail" : ""}>
            {run.verify === "passed" ? "Pass" : run.verify === "failed" ? "Fail" : live ? "Not yet" : "None"}
          </dd>
        </div>
        <div>
          <dt>Changes</dt>
          <dd className="mono">
            {f?.files != null && run.commit_sha ? (
              <>{f.files} file{f.files === 1 ? "" : "s"} <span className="add">+{f.insertions ?? 0}</span>{" "}
                <span className="del">−{f.deletions ?? 0}</span></>
            ) : live ? "—" : "None"}
          </dd>
        </div>
      </dl>
      {summary ? <Prose className="attempt-summary" text={summary} />
        : run.error && !live ? <p className="attempt-error">{run.error.split("\n")[0]}</p>
        : live ? <p className="attempt-summary muted">Working on it…</p> : null}
      <div className="attempt-actions">
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => onOpen?.(run.id)}>
          {live ? "Watch" : "Log"}
        </button>
        {run.commit_sha && !live && (
          <button type="button" className="btn btn-ghost btn-sm"
            onClick={() => navigate(`/sandboxes/${run.sandbox_id}/changes?run=${run.id}`)}>
            View changes
          </button>
        )}
        {picking && keepable && (
          <button type="button" className="btn btn-primary btn-sm attempt-pick" disabled={!!busy} onClick={onPick}>
            {busy === run.id ? "Keeping…" : "Pick this one"}
          </button>
        )}
      </div>
    </li>
  );
}

/** On an attempt's own run: which group it belongs to, and the way back to it. */
export function AttemptOf({ run, onOpen }: { run: Run; onOpen?: (runId: string) => void }) {
  if (run.role !== "attempt" || !run.group_id) return null;
  return (
    <p className="mission-builder-of">
      Attempt <strong>{run.attempt}</strong> of several at the same prompt, on its own branch.{" "}
      <button type="button" className="link-button" onClick={() => onOpen?.(run.group_id!)}>Open the group's run</button>
    </p>
  );
}
