import { useEffect, useId, useState, type ReactNode } from "react";
import { ApiError, EFFORTS, type Effort } from "../lib/api";
import { automations, forgetAutomationNames, MODEL_CHOICES, type Mode, type Playbook, type PlaybookFields,
  type PlaybookList } from "../lib/automations";
import { Dialog, Icon, useToast } from "./ui";

export const errorText = (e: unknown) => {
  const err = e as ApiError;
  return err.reasons?.length ? err.reasons.join(" ") : err.message;
};

/** Ask before something that can't be undone. */
export function ConfirmDialog({ title, body, action, onConfirm, onClose }: {
  title: string; body: ReactNode; action: string; onConfirm: () => Promise<void>; onClose: () => void;
}) {
  const [busy, setBusy] = useState(false);
  return (
    <Dialog title={title} onClose={onClose} footer={
      <>
        <button className="btn btn-ghost" onClick={onClose} autoFocus>Cancel</button>
        <button className="btn btn-danger" disabled={busy}
          onClick={async () => { setBusy(true); try { await onConfirm(); onClose(); } catch { setBusy(false); } }}>
          {busy ? "Working…" : action}
        </button>
      </>
    }>
      <p className="auto-confirm">{body}</p>
    </Dialog>
  );
}

/** The model picker: the configured default, an alias, or a full model id typed in. */
export function ModelField({ id, value, onChange }: { id: string; value: string | null; onChange: (v: string | null) => void }) {
  const custom = value !== null && !MODEL_CHOICES.includes(value);
  const [typing, setTyping] = useState(custom);
  return (
    <div className="auto-model">
      <select id={id} className="input" value={typing ? "custom" : value ?? ""}
        onChange={(e) => {
          if (e.target.value === "custom") {
            setTyping(true);
          } else {
            setTyping(false);
            onChange(e.target.value || null);
          }
        }}>
        <option value="">Default</option>
        {MODEL_CHOICES.map((m) => <option key={m} value={m}>{m}</option>)}
        <option value="custom">Another model id…</option>
      </select>
      {typing && (
        <input className="input mono" aria-label="Model id" placeholder="claude-…" maxLength={80}
          value={value ?? ""} onChange={(e) => onChange(e.target.value.trim() || null)} />
      )}
    </div>
  );
}

export function Segmented<T extends string>({ label, value, options, onChange }: {
  label: string; value: T; options: { value: T; label: string; hint?: string }[]; onChange: (v: T) => void;
}) {
  return (
    <div className="segmented compact auto-segmented" role="radiogroup" aria-label={label}>
      {options.map((o) => (
        <button key={o.value} type="button" role="radio" aria-checked={value === o.value} title={o.hint}
          onClick={() => onChange(o.value)}>
          {o.label}
        </button>
      ))}
    </div>
  );
}

const EMPTY: PlaybookFields = { name: "", description: "", template: "", input_label: null, sections: [],
  mode: "single", model: null, effort: null, timeout_minutes: null, max_turns: null, fresh: false };

function PlaybookEditor({ initial, onClose, onSaved }: {
  initial: Playbook | null; onClose: () => void; onSaved: (pb: Playbook) => void;
}) {
  const id = useId();
  const [f, setF] = useState<PlaybookFields>(initial ? { ...EMPTY, ...initial } : EMPTY);
  const [sections, setSections] = useState((initial?.sections ?? []).join("\n"));
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const set = <K extends keyof PlaybookFields>(k: K, v: PlaybookFields[K]) => setF((x) => ({ ...x, [k]: v }));
  const needsInput = f.template.includes("{input}");

  const save = async () => {
    setBusy(true);
    setError(null);
    const body = { ...f, sections: sections.split("\n").map((s) => s.trim()).filter(Boolean),
      input_label: needsInput ? f.input_label : null };
    try {
      const pb = initial ? await automations.updatePlaybook(initial.id, body) : await automations.createPlaybook(body);
      forgetAutomationNames();
      onSaved(pb);
      onClose();
    } catch (e) {
      setError(errorText(e));
      setBusy(false);
    }
  };

  return (
    <Dialog title={initial ? "Edit playbook" : "New playbook"} onClose={onClose}
      description="A prompt you can start runs and schedules from, with the run's defaults."
      footer={
        <>
          <button className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn btn-primary" onClick={save} disabled={busy || !f.name.trim() || !f.template.trim()}>
            {busy ? "Saving…" : initial ? "Save" : "Create playbook"}
          </button>
        </>
      }>
      <div className="auto-editor">
        <div className="field">
          <label htmlFor={`${id}-name`}>Name</label>
          <input id={`${id}-name`} className="input" maxLength={80} value={f.name} autoFocus
            onChange={(e) => set("name", e.target.value)} placeholder="e.g. Bump dependencies" />
        </div>
        <div className="field">
          <label htmlFor={`${id}-desc`}>One-line description</label>
          <input id={`${id}-desc`} className="input" maxLength={200} value={f.description}
            onChange={(e) => set("description", e.target.value)} placeholder="What it's for, at a glance" />
        </div>
        <div className="field">
          <label htmlFor={`${id}-tpl`}>Prompt</label>
          <textarea id={`${id}-tpl`} className="input auto-textarea" rows={9} maxLength={20000} value={f.template}
            onChange={(e) => set("template", e.target.value)} aria-describedby={`${id}-tpl-hint`} />
          <span id={`${id}-tpl-hint`} className="hint">
            Write <span className="mono">{"{input}"}</span> where something should be filled in each time it's used.
          </span>
        </div>
        {needsInput && (
          <div className="field">
            <label htmlFor={`${id}-in`}>What <span className="mono">{"{input}"}</span> asks for</label>
            <input id={`${id}-in`} className="input" maxLength={80} value={f.input_label ?? ""}
              onChange={(e) => set("input_label", e.target.value || null)} placeholder="e.g. Module or folder" />
          </div>
        )}
        <div className="field">
          <label htmlFor={`${id}-sec`}>Report sections</label>
          <textarea id={`${id}-sec`} className="input auto-textarea" rows={3} value={sections}
            onChange={(e) => setSections(e.target.value)} aria-describedby={`${id}-sec-hint`}
            placeholder={"Updated\nHeld back\nBreaking changes"} />
          <span id={`${id}-sec-hint`} className="hint">
            One heading per line, at most 8. The agent ends its summary with them, in this order.
          </span>
        </div>
        <fieldset className="auto-fieldset">
          <legend>Defaults for the run</legend>
          <RunDefaults id={id} mode={f.mode} model={f.model} effort={f.effort}
            onMode={(v) => set("mode", v)} onModel={(v) => set("model", v)} onEffort={(v) => set("effort", v)} />
          <div className="auto-row">
            <div className="field">
              <label htmlFor={`${id}-min`}>Time limit (min)</label>
              <input id={`${id}-min`} className="input mono" type="number" min={1} max={1440} placeholder="Default"
                value={f.timeout_minutes ?? ""} onChange={(e) => set("timeout_minutes", e.target.value ? Number(e.target.value) : null)} />
            </div>
            <div className="field">
              <label htmlFor={`${id}-turns`}>Turns</label>
              <input id={`${id}-turns`} className="input mono" type="number" min={1} max={10000} placeholder="Default"
                value={f.max_turns ?? ""} onChange={(e) => set("max_turns", e.target.value ? Number(e.target.value) : null)} />
            </div>
          </div>
          <div className="field">
            <span className="field-label" id={`${id}-start`}>Where it starts</span>
            <Segmented label="Where it starts" value={f.fresh ? "fresh" : "latest"}
              options={[{ value: "latest", label: "Build on the latest work" }, { value: "fresh", label: "Start fresh" }]}
              onChange={(v) => set("fresh", v === "fresh")} />
          </div>
        </fieldset>
        {error && <p className="composer-error" role="alert">{error}</p>}
      </div>
    </Dialog>
  );
}

/** Mode, model and effort, shared by the playbook and schedule editors. */
export function RunDefaults({ id, mode, model, effort, onMode, onModel, onEffort }: {
  id: string; mode: Mode; model: string | null; effort: Effort | null;
  onMode: (v: Mode) => void; onModel: (v: string | null) => void; onEffort: (v: Effort | null) => void;
}) {
  return (
    <>
      <div className="field">
        <span className="field-label">Who works on it</span>
        <Segmented label="Who works on it" value={mode} onChange={onMode}
          options={[{ value: "single", label: "Single agent" },
            { value: "mission", label: "Mission", hint: "A lead plans the work and hands parts to builders" }]} />
      </div>
      <div className="auto-row">
        <div className="field">
          <label htmlFor={`${id}-model`}>Model</label>
          <ModelField id={`${id}-model`} value={model} onChange={onModel} />
        </div>
        <div className="field">
          <label htmlFor={`${id}-effort`}>Effort</label>
          <select id={`${id}-effort`} className="input" value={effort ?? ""}
            onChange={(e) => onEffort((e.target.value || null) as Effort | null)}>
            <option value="">Default</option>
            {EFFORTS.map((x) => <option key={x} value={x}>{x}</option>)}
          </select>
        </div>
      </div>
    </>
  );
}

function defaultsText(pb: Playbook): string[] {
  return [
    pb.mode === "mission" ? "Mission" : null,
    pb.model,
    pb.effort ? `${pb.effort} effort` : null,
    pb.timeout_minutes ? `${pb.timeout_minutes} min` : null,
    pb.max_turns ? `${pb.max_turns} turns` : null,
    pb.fresh ? "Starts fresh" : null,
  ].filter((x): x is string => !!x);
}

export function PlaybooksTab() {
  const toast = useToast();
  const [list, setList] = useState<PlaybookList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState<Playbook | "new" | null>(null);
  const [deleting, setDeleting] = useState<Playbook | null>(null);
  const [open, setOpen] = useState<string | null>(null);

  const load = () => automations.playbooks().then((l) => { setList(l); setError(null); }, (e) => setError(errorText(e)));
  useEffect(() => {
    load();
  }, []);

  const restore = async () => {
    try {
      const r = await automations.restorePlaybooks();
      setList(r);
      forgetAutomationNames();
      toast("success", r.added.length ? `Restored: ${r.added.join(", ")}` : "Nothing to restore");
    } catch (e) {
      toast("error", errorText(e));
    }
  };

  return (
    <section aria-label="Playbooks">
      <div className="auto-toolbar">
        <p className="muted auto-toolbar-text">
          Pick one in a sandbox's run composer, or use it in a schedule. Its prompt is filled in, and the agent ends
          its summary with the playbook's report sections.
        </p>
        {list && list.missing_builtins.length > 0 && (
          <button className="btn btn-ghost" onClick={restore}
            title={`Add back: ${list.missing_builtins.join(", ")}`}>
            <Icon name="refresh" size={14} /> Restore built-ins ({list.missing_builtins.length})
          </button>
        )}
        <button className="btn btn-primary" onClick={() => setEditing("new")}>
          <Icon name="plus" size={14} /> New playbook
        </button>
      </div>
      {error && <div className="banner banner-danger"><strong>Couldn't load playbooks.</strong> {error}</div>}
      {!list && !error && <div className="card"><div className="skeleton" /><div className="skeleton" /></div>}
      {list && list.items.length === 0 && (
        <div className="card empty">
          <h2>No playbooks</h2>
          <p>Write a prompt you'd otherwise type again and again, with the sections you want in the report.</p>
          <button className="btn" onClick={() => setEditing("new")}>New playbook</button>
        </div>
      )}
      {list && list.items.length > 0 && (
        <ul className="auto-cards">
          {list.items.map((pb) => (
            <li key={pb.id} className="card auto-card">
              <div className="auto-card-head">
                <h3 className="auto-card-title">{pb.name}</h3>
                {pb.builtin && <span className="tag" title="One of Kiln's examples; edit it as you like">built-in</span>}
              </div>
              <p className="auto-card-desc">{pb.description || <span className="muted">No description.</span>}</p>
              <dl className="auto-facts">
                {pb.needs_input && <><dt>Asks for</dt><dd>{pb.input_label || "an input"}</dd></>}
                {pb.sections.length > 0 && <><dt>Report</dt><dd>{pb.sections.join(" · ")}</dd></>}
                <dt>Defaults</dt>
                <dd>{defaultsText(pb).length ? defaultsText(pb).map((t) => <span key={t} className="tag">{t}</span>)
                  : <span className="muted">Kiln's defaults</span>}</dd>
              </dl>
              {open === pb.id && <pre className="auto-prompt" tabIndex={0} aria-label="Prompt">{pb.template}</pre>}
              <div className="auto-card-actions">
                <button type="button" className="btn btn-ghost btn-sm" aria-expanded={open === pb.id}
                  onClick={() => setOpen(open === pb.id ? null : pb.id)}>
                  {open === pb.id ? "Hide the prompt" : "Show the prompt"}
                </button>
                <span className="spacer" />
                <button type="button" className="btn btn-sm" onClick={() => setEditing(pb)}>Edit</button>
                <button type="button" className="btn btn-ghost btn-sm btn-icon" aria-label={`Delete ${pb.name}`}
                  title="Delete" onClick={() => setDeleting(pb)}>
                  <Icon name="trash" size={14} />
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
      {editing && (
        <PlaybookEditor initial={editing === "new" ? null : editing} onClose={() => setEditing(null)}
          onSaved={() => { load(); toast("success", "Playbook saved"); }} />
      )}
      {deleting && (
        <ConfirmDialog title={`Delete "${deleting.name}"?`} action="Delete playbook" onClose={() => setDeleting(null)}
          body={<>Runs that used it keep their prompt.{deleting.builtin
            ? " It's a built-in: Restore built-ins brings it back." : " This can't be undone."}</>}
          onConfirm={async () => {
            try {
              await automations.deletePlaybook(deleting.id);
              forgetAutomationNames();
              toast("success", "Playbook deleted");
              load();
            } catch (e) {
              toast("error", errorText(e));
              throw e;
            }
          }} />
      )}
    </section>
  );
}
