import { useEffect, useId, useMemo, useState } from "react";
import { api, type Sandbox } from "../lib/api";
import { ago } from "../lib/format";
import { usePoll } from "../lib/usePoll";
import { automations, forgetAutomationNames, renderPlaybook, type CronPreview, type Playbook, type Schedule,
  type ScheduleFields, type Start } from "../lib/automations";
import { Dialog, Icon, useToast } from "./ui";
import { ConfirmDialog, RunDefaults, Segmented, errorText } from "./Playbooks";

const BROWSER_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;

const PRESETS = [
  { cron: "0 9 * * 1-5", label: "Weekdays 9:00" },
  { cron: "0 9 * * *", label: "Every day 9:00" },
  { cron: "0 9 * * 1", label: "Mondays 9:00" },
  { cron: "0 2 * * *", label: "Nightly 2:00" },
  { cron: "0 * * * *", label: "Every hour" },
  { cron: "0 9 1 * *", label: "1st of the month" },
];

const START_TEXT: Record<Start, string> = {
  latest: "builds on the latest work",
  fresh: "starts fresh",
  continue: "continues the last run",
};

const STATE_TEXT: Record<string, string> = {
  queued: "queued", running: "running", succeeded: "succeeded", failed: "failed", cancelled: "cancelled",
  timed_out: "timed out",
};

/** The schedule in words and its next times, worked out by the server as you type. */
function useCronPreview(cron: string, tz: string): CronPreview | null {
  const [preview, setPreview] = useState<CronPreview | null>(null);
  useEffect(() => {
    if (!cron.trim()) {
      setPreview(null);
      return;
    }
    let live = true;
    const t = setTimeout(() => {
      automations.preview(cron, tz).then((p) => live && setPreview(p),
        (e) => live && setPreview({ ok: false, error: errorText(e) }));
    }, 250);
    return () => { live = false; clearTimeout(t); };
  }, [cron, tz]);
  return preview;
}

function ScheduleEditor({ initial, sandboxes, playbooks, defaultTz, zones, onClose, onSaved }: {
  initial: Schedule | null;
  sandboxes: Sandbox[];
  playbooks: Playbook[];
  defaultTz: string;
  zones: string[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const id = useId();
  const [f, setF] = useState<ScheduleFields>(() => initial ? {
    sandbox_id: initial.sandbox_id, name: initial.name, prompt: initial.prompt, playbook_id: initial.playbook_id,
    playbook_input: initial.playbook_input, cron: initial.cron, tz: initial.tz, mode: initial.mode,
    model: initial.model, effort: initial.effort, start: initial.start, enabled: initial.enabled,
  } : {
    sandbox_id: sandboxes[0]?.id ?? "", name: null, prompt: "", playbook_id: null, playbook_input: null,
    cron: "0 9 * * 1-5", tz: defaultTz, mode: "single", model: null, effort: null, start: "latest", enabled: true,
  });
  const [what, setWhat] = useState<"prompt" | "playbook">(initial?.playbook_id ? "playbook" : "prompt");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const set = <K extends keyof ScheduleFields>(k: K, v: ScheduleFields[K]) => setF((x) => ({ ...x, [k]: v }));
  const preview = useCronPreview(f.cron, f.tz);
  const pb = playbooks.find((p) => p.id === f.playbook_id) ?? null;
  const zoneOk = zones.length === 0 || zones.includes(f.tz);

  const pickPlaybook = (pid: string) => {
    const p = playbooks.find((x) => x.id === pid);
    setF((x) => ({ ...x, playbook_id: p?.id ?? null, ...(p ? {
      mode: p.mode, model: p.model, effort: p.effort, start: p.fresh ? "fresh" : x.start === "fresh" ? "latest" : x.start,
    } : {}) }));
  };

  const save = async () => {
    setBusy(true);
    setError(null);
    const body: ScheduleFields = {
      ...f,
      prompt: what === "prompt" ? f.prompt : null,
      playbook_id: what === "playbook" ? f.playbook_id : null,
      playbook_input: what === "playbook" && pb?.needs_input ? f.playbook_input : null,
      name: f.name?.trim() || null,
    };
    try {
      if (initial) await automations.updateSchedule(initial.id, body);
      else await automations.createSchedule(body);
      forgetAutomationNames();
      onSaved();
      onClose();
    } catch (e) {
      setError(errorText(e));
      setBusy(false);
    }
  };

  const ready = f.sandbox_id && f.cron.trim() && zoneOk && preview?.ok !== false
    && (what === "prompt" ? !!f.prompt?.trim() : !!pb && (!pb.needs_input || !!f.playbook_input?.trim()));

  return (
    <Dialog title={initial ? "Edit schedule" : "New schedule"} onClose={onClose}
      description="Kiln queues the task in the sandbox at each time; it starts once the sandbox is free."
      footer={
        <>
          <label className="composer-check auto-enabled">
            <input type="checkbox" checked={f.enabled} onChange={(e) => set("enabled", e.target.checked)} /> On
          </label>
          <button className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn btn-primary" onClick={save} disabled={busy || !ready}>
            {busy ? "Saving…" : initial ? "Save" : "Create schedule"}
          </button>
        </>
      }>
      <div className="auto-editor">
        <div className="auto-row">
          <div className="field">
            <label htmlFor={`${id}-sb`}>Sandbox</label>
            <select id={`${id}-sb`} className="input" value={f.sandbox_id} onChange={(e) => set("sandbox_id", e.target.value)}>
              {!sandboxes.some((s) => s.id === f.sandbox_id) && <option value={f.sandbox_id}>(gone)</option>}
              {sandboxes.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
          </div>
          <div className="field">
            <label htmlFor={`${id}-name`}>Name <span className="muted">(optional)</span></label>
            <input id={`${id}-name`} className="input" maxLength={80} value={f.name ?? ""}
              placeholder="From the prompt" onChange={(e) => set("name", e.target.value)} />
          </div>
        </div>

        <div className="field">
          <span className="field-label">What it runs</span>
          <Segmented label="What it runs" value={what} onChange={setWhat}
            options={[{ value: "prompt", label: "A prompt" }, { value: "playbook", label: "A playbook" }]} />
        </div>
        {what === "prompt" ? (
          <div className="field">
            <label htmlFor={`${id}-prompt`} className="visually-hidden">Prompt</label>
            <textarea id={`${id}-prompt`} className="input auto-textarea" rows={4} maxLength={20000}
              value={f.prompt ?? ""} onChange={(e) => set("prompt", e.target.value)}
              placeholder="e.g. Run the test suite and fix anything that fails" />
          </div>
        ) : (
          <>
            <div className="field">
              <label htmlFor={`${id}-pb`}>Playbook</label>
              <select id={`${id}-pb`} className="input" value={f.playbook_id ?? ""} onChange={(e) => pickPlaybook(e.target.value)}>
                <option value="">Choose a playbook…</option>
                {playbooks.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
              </select>
              {pb && <span className="hint">{pb.description}</span>}
            </div>
            {pb?.needs_input && (
              <div className="field">
                <label htmlFor={`${id}-in`}>{pb.input_label || "Input"}</label>
                <input id={`${id}-in`} className="input" maxLength={2000} value={f.playbook_input ?? ""}
                  onChange={(e) => set("playbook_input", e.target.value)} />
              </div>
            )}
            {pb && (
              <details className="auto-details">
                <summary>The prompt it gives</summary>
                <pre className="auto-prompt">{renderPlaybook(pb, f.playbook_input?.trim() || "{input}")}</pre>
              </details>
            )}
          </>
        )}

        <fieldset className="auto-fieldset">
          <legend>When</legend>
          <div className="auto-presets" role="group" aria-label="Common schedules">
            {PRESETS.map((p) => (
              <button key={p.cron} type="button" className="btn btn-sm" aria-pressed={f.cron === p.cron}
                onClick={() => set("cron", p.cron)}>
                {p.label}
              </button>
            ))}
          </div>
          <div className="auto-row">
            <div className="field">
              <label htmlFor={`${id}-cron`}>Cron expression</label>
              <input id={`${id}-cron`} className="input mono" value={f.cron} maxLength={120} spellCheck={false}
                aria-invalid={preview?.ok === false} aria-describedby={`${id}-preview`}
                onChange={(e) => set("cron", e.target.value)} />
            </div>
            <div className="field">
              <label htmlFor={`${id}-tz`}>Time zone</label>
              <input id={`${id}-tz`} className="input" list={`${id}-zones`} value={f.tz} spellCheck={false}
                aria-invalid={!zoneOk} onChange={(e) => set("tz", e.target.value)} />
              <datalist id={`${id}-zones`}>{zones.map((z) => <option key={z} value={z} />)}</datalist>
            </div>
          </div>
          <div id={`${id}-preview`} className="auto-preview" aria-live="polite">
            {!zoneOk ? <span className="auto-preview-error">Choose a time zone from the list, such as {defaultTz}.</span>
              : preview?.ok === false ? <span className="auto-preview-error">{preview.error}</span>
              : preview?.ok ? (
                <>
                  <strong>{preview.description}</strong>
                  <span className="muted"> · Next: {preview.next.map((n) => n.label).join(", ")}</span>
                </>
              ) : <span className="muted">Minute, hour, day of month, month, day of week.</span>}
          </div>
          <p className="hint auto-hint">
            Times the clocks skip run at the next valid time; times they repeat run once. If Kiln is down at a
            scheduled time, the task runs once when it's back.
          </p>
        </fieldset>

        <fieldset className="auto-fieldset">
          <legend>How</legend>
          <RunDefaults id={id} mode={f.mode} model={f.model} effort={f.effort}
            onMode={(v) => set("mode", v)} onModel={(v) => set("model", v)} onEffort={(v) => set("effort", v)} />
          <div className="field">
            <span className="field-label">Where it starts</span>
            <Segmented label="Where it starts" value={f.start} onChange={(v) => set("start", v)}
              options={[{ value: "latest", label: "Latest work" }, { value: "fresh", label: "Fresh" },
                { value: "continue", label: "Continue", hint: "Continue the sandbox's last run, in the same agent session" }]} />
          </div>
        </fieldset>
        {error && <p className="composer-error" role="alert">{error}</p>}
      </div>
    </Dialog>
  );
}

function ScheduleItem({ s, onChange, onEdit, onDelete }: {
  s: Schedule; onChange: () => void; onEdit: () => void; onDelete: () => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const act = async (fn: () => Promise<unknown>, done?: string) => {
    setBusy(true);
    try {
      await fn();
      if (done) toast("success", done);
      onChange();
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setBusy(false);
    }
  };
  const labelId = `sched-${s.id}`;
  const runHref = (rid: string) => `/sandboxes/${s.sandbox_id}/runs?run=${rid}`;
  return (
    <li className={`card sched ${s.enabled ? "" : "is-off"}`}>
      <button className="toggle sched-toggle" role="switch" aria-checked={s.enabled} aria-labelledby={labelId}
        title={s.enabled ? "On: turn it off" : "Off: turn it on"} disabled={busy}
        onClick={() => act(() => automations.setScheduleEnabled(s.id, !s.enabled), s.enabled ? "Schedule off" : "Schedule on")} />
      <div className="sched-body">
        <div className="sched-title-row">
          <h3 className="sched-title" id={labelId}>{s.label}</h3>
          {s.playbook_name && <span className="tag">playbook</span>}
          {s.mode === "mission" && <span className="tag">mission</span>}
        </div>
        <p className="sched-when">
          <span>{s.description ?? s.cron}</span>
          {s.tz !== BROWSER_TZ && <span className="muted"> ({s.tz})</span>}
          <span className="muted"> · {s.sandbox_name ?? "sandbox gone"} · {START_TEXT[s.start]}</span>
        </p>
        <p className="sched-status">
          {s.enabled && s.next_label ? <span>Next: <strong>{s.next_label}</strong></span> : <span className="muted">Off</span>}
          {s.waiting && <span className="muted"> · waiting in the queue</span>}
          {s.last_run ? (
            <span>
              {" "}· Last:{" "}
              <a href={runHref(s.last_run.id)} className="sched-last">
                <span className={`dot run-dot-${s.last_run.state}`} aria-hidden />
                {STATE_TEXT[s.last_run.state] ?? s.last_run.state} {ago(s.last_run.created_at)}
              </a>
            </span>
          ) : <span className="muted"> · Hasn't run yet</span>}
        </p>
        {s.problem && <p className="sched-note is-problem">{s.problem}</p>}
        {!s.problem && s.note && (
          <p className="sched-note">{s.note}{s.note_at ? <span className="muted"> ({ago(s.note_at)})</span> : null}</p>
        )}
      </div>
      <div className="sched-actions">
        <button type="button" className="btn btn-sm" disabled={busy || !!s.problem}
          title="Queue its task now; the schedule stays as it is"
          onClick={() => act(() => automations.runSchedule(s.id), "Queued")}>
          <Icon name="play" size={14} /> Run now
        </button>
        <button type="button" className="btn btn-ghost btn-sm" disabled={busy} onClick={onEdit}>Edit</button>
        <button type="button" className="btn btn-ghost btn-sm btn-icon" disabled={busy} onClick={onDelete}
          aria-label={`Delete the schedule ${s.label}`} title="Delete">
          <Icon name="trash" size={14} />
        </button>
      </div>
    </li>
  );
}

export function SchedulesTab() {
  const toast = useToast();
  const { data, error, reload } = usePoll(automations.schedules, 10_000);
  const { data: sandboxes } = usePoll(api.sandboxes, 30_000);
  const [playbooks, setPlaybooks] = useState<Playbook[]>([]);
  const [zones, setZones] = useState<{ default: string; zones: string[] } | null>(null);
  const [editing, setEditing] = useState<Schedule | "new" | null>(null);
  const [deleting, setDeleting] = useState<Schedule | null>(null);
  useEffect(() => {
    automations.playbooks().then((l) => setPlaybooks(l.items), () => {});
    automations.timezones().then(setZones, () => {});
  }, [editing]);
  const live = useMemo(() => (sandboxes ?? []).filter((s) => s.state !== "destroyed"), [sandboxes]);

  return (
    <section aria-label="Schedules">
      <div className="auto-toolbar">
        <p className="muted auto-toolbar-text">
          A schedule never piles up: if its last task is still queued or running at the next time, that time is
          skipped.
        </p>
        <button className="btn btn-primary" onClick={() => setEditing("new")} disabled={!live.length}
          title={live.length ? undefined : "Create a sandbox first"}>
          <Icon name="plus" size={14} /> New schedule
        </button>
      </div>
      {error && <div className="banner banner-danger"><strong>Couldn't load schedules.</strong> {error.message}</div>}
      {!data && !error && <div className="card"><div className="skeleton" /><div className="skeleton" /></div>}
      {data && data.items.length === 0 && (
        <div className="card empty">
          <h2>No schedules yet</h2>
          <p>
            Run a prompt or a playbook in a sandbox on a schedule: the tests every night, dependencies every Monday.
            The runs show up in the sandbox like any other, for you to review.
          </p>
          {live.length ? <button className="btn" onClick={() => setEditing("new")}>New schedule</button>
            : <a className="btn" href="/sandboxes?new=1">Create a sandbox first</a>}
        </div>
      )}
      {data && data.items.length > 0 && (
        <ul className="auto-list">
          {data.items.map((s) => (
            <ScheduleItem key={s.id} s={s} onChange={reload} onEdit={() => setEditing(s)} onDelete={() => setDeleting(s)} />
          ))}
        </ul>
      )}
      {editing && (
        <ScheduleEditor initial={editing === "new" ? null : editing} sandboxes={live} playbooks={playbooks}
          defaultTz={data?.default_tz ?? zones?.default ?? "UTC"} zones={zones?.zones ?? []}
          onClose={() => setEditing(null)} onSaved={() => { reload(); toast("success", "Schedule saved"); }} />
      )}
      {deleting && (
        <ConfirmDialog title="Delete this schedule?" action="Delete schedule" onClose={() => setDeleting(null)}
          body={<>"{deleting.label}" stops running. Its earlier runs stay in the sandbox.</>}
          onConfirm={async () => {
            try {
              await automations.deleteSchedule(deleting.id);
              forgetAutomationNames();
              toast("success", "Schedule deleted");
              reload();
            } catch (e) {
              toast("error", errorText(e));
              throw e;
            }
          }} />
      )}
    </section>
  );
}
