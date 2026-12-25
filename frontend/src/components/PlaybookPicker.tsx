import { useEffect, useId, useRef, useState } from "react";
import type { Effort, Run } from "../lib/api";
import { automationNames, automations, renderPlaybook, type Mode, type Playbook } from "../lib/automations";
import { Icon } from "./ui";
import "../styles/automations.css";

/** What picking a playbook sets in the run composer. */
export interface PlaybookChoice {
  playbook: Playbook;
  prompt: string;
  mode: Mode;
  model: string | null;
  effort: Effort | null;
  timeout_minutes: number | null;
  max_turns: number | null;
  fresh: boolean;
}

/**
 * Pick a playbook in the run composer: fills the prompt and applies the playbook's defaults
 * through `onPick`. A playbook with {input} shows a field for it; typing there rewrites the prompt
 * until the prompt is edited by hand. `value` is the picked playbook's id (null: none), owned by
 * the composer so it can clear it after starting a run.
 */
export function PlaybookPicker({ value, prompt, disabled, onPick, onPrompt, onClear }: {
  value: string | null;
  prompt: string;
  disabled?: boolean;
  onPick: (choice: PlaybookChoice) => void;
  onPrompt: (text: string) => void;
  onClear: () => void;
}) {
  const [items, setItems] = useState<Playbook[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [input, setInput] = useState("");
  const rendered = useRef<string | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const id = useId();

  const load = () => automations.playbooks().then((r) => { setItems(r.items); setFailed(false); }, () => setFailed(true));
  useEffect(() => {
    load();
  }, []);
  useEffect(() => {
    if (value === null) {
      setInput("");
      rendered.current = null;
    }
  }, [value]);

  const picked = items?.find((p) => p.id === value) ?? null;
  const edited = picked !== null && rendered.current !== null && prompt !== rendered.current;

  const pick = (pbId: string) => {
    const pb = items?.find((p) => p.id === pbId);
    if (!pb) {
      onClear();
      return;
    }
    setInput("");
    const text = renderPlaybook(pb, "{input}");
    rendered.current = text;
    onPick({ playbook: pb, prompt: text, mode: pb.mode, model: pb.model, effort: pb.effort,
      timeout_minutes: pb.timeout_minutes, max_turns: pb.max_turns, fresh: pb.fresh });
    if (pb.needs_input) setTimeout(() => inputRef.current?.focus(), 0);
  };

  const type = (v: string) => {
    setInput(v);
    if (!picked || edited) return;
    const text = renderPlaybook(picked, v.trim() ? v : "{input}");
    rendered.current = text;
    onPrompt(text);
  };

  return (
    <div className="playbook-picker">
      <div className="playbook-picker-row">
        <label htmlFor={`${id}-pb`} className="playbook-picker-label">
          <Icon name="file" size={14} /> Playbook
        </label>
        <select id={`${id}-pb`} className="input playbook-select" value={value ?? ""} disabled={disabled || !items?.length}
          onFocus={load} onChange={(e) => pick(e.target.value)}>
          <option value="">{failed ? "Couldn't load playbooks" : items && !items.length ? "No playbooks yet" : "None: write your own"}</option>
          {items?.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        {picked && (
          <button type="button" className="btn btn-ghost btn-sm btn-icon" onClick={onClear} disabled={disabled}
            aria-label="Stop using this playbook" title="Stop using this playbook (keeps the prompt)">
            <Icon name="clear" size={14} />
          </button>
        )}
        {!picked && (
          <a className="playbook-picker-manage" href="/automations/playbooks">Manage</a>
        )}
      </div>
      {picked && <p className="playbook-picker-desc">{picked.description || "No description."}</p>}
      {picked?.needs_input && (
        <div className="playbook-picker-input">
          <label htmlFor={`${id}-in`}>{picked.input_label || "Input"}</label>
          <input id={`${id}-in`} ref={inputRef} className="input" value={input} maxLength={2000}
            disabled={disabled || edited} onChange={(e) => type(e.target.value)}
            placeholder="Fills {input} in the prompt" aria-describedby={edited ? `${id}-edited` : undefined} />
          {edited && (
            <p id={`${id}-edited`} className="playbook-picker-note">
              You edited the prompt, so this field no longer fills it.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

/** The playbook and schedule a run came from, for its meta line. */
export function RunOrigin({ run }: { run: Run }) {
  const [names, setNames] = useState<{ playbooks: Map<string, string>; schedules: Map<string, string> } | "failed" | null>(null);
  const name = (kind: "playbooks" | "schedules", key: string) =>
    names === null ? "…" : names === "failed" ? "" : names[kind].get(key) ?? "(deleted)";
  const scheduleId = run.source?.startsWith("schedule:") ? run.source.slice("schedule:".length) : null;
  useEffect(() => {
    if (!run.playbook_id && !scheduleId) return;
    let live = true;
    automationNames().then((n) => live && setNames(n), () => live && setNames("failed"));
    return () => { live = false; };
  }, [run.playbook_id, scheduleId]);
  if (!run.playbook_id && !scheduleId) return null;
  return (
    <>
      {run.playbook_id && (
        <a className="run-origin" href="/automations/playbooks" title="The playbook this run's prompt came from">
          playbook {name("playbooks", run.playbook_id)}
        </a>
      )}
      {scheduleId && (
        <a className="run-origin" href="/automations/schedules" title="Started by a schedule">
          schedule {name("schedules", scheduleId)}
        </a>
      )}
    </>
  );
}
