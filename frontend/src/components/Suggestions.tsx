import { useCallback, useEffect, useId, useState } from "react";
import { api } from "../lib/api";
import { ago } from "../lib/format";
import { navigate, useQuery, withQuery } from "../lib/router";
import { usePoll } from "../lib/usePoll";
import { automations, type Suggestion, type SuggestionKind, type Suggestions } from "../lib/automations";
import { Icon, useToast } from "./ui";
import { errorText } from "./Playbooks";

const KIND: Record<SuggestionKind, string> = {
  checks: "Failing checks",
  failed: "Failed run",
  agent: "Agent's idea",
  markers: "Notes in the code",
};

function Card({ s, busy, onQueue, onDismiss }: {
  s: Suggestion; busy: boolean; onQueue: () => void; onDismiss: () => void;
}) {
  const [open, setOpen] = useState(false);
  const titleId = `sug-${s.id}`;
  return (
    <li className={`card sug sug-${s.kind}`} aria-labelledby={titleId}>
      <div className="sug-head">
        <span className={`tag sug-kind sug-kind-${s.kind}`}>{KIND[s.kind]}</span>
        {s.run_id && (
          <a className="sug-run mono" href={`/sandboxes/${s.sandbox_id}/runs?run=${s.run_id}`}
            title={s.kind === "agent" ? "The run that proposed it" : "The run it's about"}>
            run {s.run_id.slice(0, 6)}
          </a>
        )}
      </div>
      <h3 className="sug-title" id={titleId}>{s.title}</h3>
      {s.kind === "markers" && s.data ? (
        <ul className="sug-lines" aria-label="Lines">
          {s.data.lines.map(([n, text]) => (
            <li key={n}><span className="sug-line-n">{n}</span><span className="sug-line-text">{text}</span></li>
          ))}
          {s.data.more > 0 && <li className="muted">and {s.data.more} more</li>}
        </ul>
      ) : s.detail ? <p className="sug-detail">{s.detail}</p> : null}
      {open && <pre className="auto-prompt" tabIndex={0} aria-label="Proposed prompt">{s.prompt}</pre>}
      <div className="sug-actions">
        <button type="button" className="btn btn-ghost btn-sm" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
          {open ? "Hide the prompt" : "Show the prompt"}
        </button>
        <span className="spacer" />
        <button type="button" className="btn btn-ghost btn-sm" disabled={busy} onClick={onDismiss}
          aria-label={`Dismiss: ${s.title}`}>
          Dismiss
        </button>
        <button type="button" className="btn btn-sm" disabled={busy} onClick={onQueue}
          aria-label={`Queue it: ${s.title}`}
          title={s.continue_from ? "Queue a run that continues the failed one" : "Add it to this sandbox's queue"}>
          <Icon name="plus" size={14} /> Queue it
        </button>
      </div>
    </li>
  );
}

export function SuggestionsTab() {
  const toast = useToast();
  const id = useId();
  const { data: sandboxes, error: sbError } = usePoll(api.sandboxes, 30_000);
  const wanted = useQuery().get("sandbox");
  const live = (sandboxes ?? []).filter((s) => s.state !== "destroyed");
  const sb = live.find((s) => s.id === wanted) ?? live.find((s) => s.state === "running") ?? live[0] ?? null;
  const [view, setView] = useState<Suggestions | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!sb) return;
    try {
      setView(await automations.suggestions(sb.id));
      setError(null);
    } catch (e) {
      setError(errorText(e));
    }
  }, [sb?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    setView(null);
    load();
    const t = setInterval(() => document.visibilityState === "visible" && load(), 8000);
    return () => clearInterval(t);
  }, [load]);

  const act = async (key: string, fn: () => Promise<Suggestions>, done?: (v: Suggestions) => string | null) => {
    setBusy(key);
    try {
      const v = await fn();
      setView(v);
      const msg = done?.(v);
      if (msg) toast("success", msg);
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setBusy(null);
    }
  };

  if (sbError && !sandboxes) {
    return <div className="banner banner-danger"><strong>Couldn't load sandboxes.</strong> {sbError.message}</div>;
  }
  if (sandboxes && !sb) {
    return (
      <div className="card empty">
        <h2>No sandboxes</h2>
        <p>Suggestions come from a sandbox's code and runs. Create a sandbox first.</p>
        <a className="btn" href="/sandboxes">Go to Sandboxes</a>
      </div>
    );
  }

  const thinking = view?.ideas_run || view?.ideas_waiting;
  return (
    <section aria-label="Suggestions">
      <div className="sug-toolbar card">
        <div className="field sug-sandbox">
          <label htmlFor={`${id}-sb`}>Sandbox</label>
          <select id={`${id}-sb`} className="input" value={sb?.id ?? ""}
            onChange={(e) => navigate(withQuery({ sandbox: e.target.value }), true)}>
            {live.map((s) => <option key={s.id} value={s.id}>{s.name}{s.state !== "running" ? ` (${s.state})` : ""}</option>)}
          </select>
        </div>
        <div className="sug-toolbar-actions">
          <button className="btn btn-primary" disabled={!sb || busy !== null}
            onClick={() => sb && act("scan", () => automations.findTasks(sb.id),
              (v) => `${v.items.length} suggestion${v.items.length === 1 ? "" : "s"}`)}>
            <Icon name="refresh" size={14} /> {busy === "scan" ? "Looking…" : "Find tasks"}
          </button>
          <button className="btn" disabled={!sb || busy !== null || !!thinking || !view?.ideas_playbook}
            title={!view?.ideas_playbook ? "The \"Find tasks worth doing\" playbook was deleted; restore it on the Playbooks tab"
              : "Queue a read-only agent run that ends with a list of proposed tasks"}
            onClick={() => sb && act("ask", () => automations.askForIdeas(sb.id),
              (v) => v.started ? "An agent is looking for ideas" : "Queued: it starts when the sandbox is free")}>
            {busy === "ask" ? "Queueing…" : "Ask an agent for ideas"}
          </button>
        </div>
        <label className="composer-check sug-weekly">
          <input type="checkbox" checked={!!view?.weekly} disabled={!view || busy !== null}
            onChange={(e) => sb && act("weekly", () => automations.setWeekly(sb.id, e.target.checked),
              (v) => v.weekly ? "Kiln looks for tasks here once a week" : "Weekly look turned off")} />
          Look for tasks every week (while the sandbox is running)
        </label>
      </div>

      <div className="sug-status" aria-live="polite">
        {view?.scanned_at ? <span>Last looked {ago(view.scanned_at)}.</span>
          : view ? <span>Kiln hasn't looked yet.</span> : null}
        {view?.note && <span> {view.note}</span>}
        {thinking && view && (
          <span>
            {" "}An agent is looking for ideas
            {view.ideas_run ? <> (<a href={`/sandboxes/${view.sandbox_id}/runs?run=${view.ideas_run.id}`}>run {view.ideas_run.id.slice(0, 6)}</a>)</>
              : " (waiting in the queue)"}; its proposals appear here when it's done.
          </span>
        )}
      </div>

      {error && <div className="banner banner-danger"><strong>Couldn't load suggestions.</strong> {error}</div>}
      {!view && !error && <div className="card"><div className="skeleton" /><div className="skeleton" /></div>}
      {view && view.items.length === 0 && (
        <div className="card empty">
          <h2>{view.scanned_at ? "Nothing to suggest right now" : "Find tasks worth doing"}</h2>
          <p>
            {view.scanned_at
              ? "No TODO notes, failing checks or failed runs left without a follow-up. Ask an agent for ideas to look deeper."
              : "Find tasks looks for TODO, FIXME, XXX and HACK notes in the code, the last run's failing checks, and runs that failed without a follow-up. Nothing runs until you queue it."}
          </p>
        </div>
      )}
      {view && view.items.length > 0 && (
        <ul className="sug-grid">
          {view.items.map((s) => (
            <Card key={s.id} s={s} busy={busy !== null}
              onQueue={() => act(s.id, () => automations.queueSuggestion(s.id),
                (v) => v.started ? "Started" : "Added to the queue")}
              onDismiss={() => act(s.id, () => automations.dismissSuggestion(s.id), () => "Dismissed; it won't come back")} />
          ))}
        </ul>
      )}
      {view && view.dismissed > 0 && (
        <p className="sug-dismissed muted">
          {view.dismissed} dismissed.{" "}
          <button type="button" className="link-button" disabled={busy !== null}
            onClick={() => sb && act("restore", () => automations.restoreDismissed(sb.id),
              () => "They'll show again the next time Kiln looks")}>
            Bring them back
          </button>
        </p>
      )}
    </section>
  );
}
