import { useCallback, useEffect, useState } from "react";
import type { Effort, Run } from "../lib/api";
import {
  ATTEMPT_COUNTS, EFFORT_CHOICES, MODELS, attemptsApi, effortLabel, loadChoices, modelLabel, runModel, saveChoices,
} from "../lib/attempts";
import "../styles/attempts.css";

/** The composer's run options: the model, the effort and how many attempts. */
export interface RunOptions {
  model: string;
  effort: Effort | "";
  attempts: number;
  /** A model per attempt ("" = the model above), used when attempts > 1. */
  perAttempt: string[];
  open: boolean;
  /** How many attempts the sandbox has memory for (null while unknown). */
  limit: number | null;
  setModel: (m: string) => void;
  setEffort: (e: Effort | "") => void;
  setAttempts: (n: number) => void;
  setPerAttempt: (i: number, m: string) => void;
  setOpen: (open: boolean) => void;
  /** After a submit: back to one attempt (the model and effort are kept, per sandbox). */
  done: () => void;
}

export function useRunOptions(sandboxId: string, memory: number): RunOptions {
  const [choices, setChoices] = useState(() => loadChoices(sandboxId));
  const [attempts, setAttempts] = useState(1);
  const [perAttempt, setPer] = useState<string[]>(["", "", "", ""]);
  const [open, setOpen] = useState(false);
  const [limit, setLimit] = useState<number | null>(null);
  useEffect(() => {
    setChoices(loadChoices(sandboxId));
    setAttempts(1);
    setPer(["", "", "", ""]);
  }, [sandboxId]);
  useEffect(() => {
    let live = true;
    attemptsApi.limit(sandboxId).then((l) => live && setLimit(l.limit)).catch(() => live && setLimit(null));
    return () => { live = false; };
  }, [sandboxId, memory]);
  const update = useCallback((patch: Partial<typeof choices>) => {
    setChoices((c) => {
      const next = { ...c, ...patch };
      saveChoices(sandboxId, next);
      return next;
    });
  }, [sandboxId]);
  return {
    ...choices, attempts, perAttempt, open, limit,
    setModel: (model) => update({ model }),
    setEffort: (effort) => update({ effort }),
    setAttempts,
    setPerAttempt: (i, m) => setPer((p) => p.map((v, n) => (n === i ? m : v))),
    setOpen,
    done: () => { setAttempts(1); setPer(["", "", "", ""]); },
  };
}

/** What the options add to a start or queue request. */
export function optionsBody(o: RunOptions, attemptsOk: boolean) {
  const count = attemptsOk ? o.attempts : 1;
  const choice = { ...(o.model ? { model: o.model } : {}), ...(o.effort ? { effort: o.effort as Effort } : {}) };
  const per = o.perAttempt.slice(0, count);
  const models = count > 1 && per.some(Boolean) ? per.map((m) => m || o.model || null) : undefined;
  return { count, choice, models };
}

function summary(o: RunOptions, attemptsOk: boolean): string {
  const parts = [o.model && modelLabel(o.model), o.effort && effortLabel(o.effort),
    attemptsOk && o.attempts > 1 && `×${o.attempts}`].filter(Boolean);
  return parts.length ? parts.join(" · ") : "Options";
}

export function RunOptionsButton({ opts, attemptsOk }: { opts: RunOptions; attemptsOk: boolean }) {
  const label = summary(opts, attemptsOk);
  return (
    <button type="button" className={`btn btn-ghost btn-sm run-options-toggle ${label !== "Options" ? "is-set" : ""}`}
      aria-expanded={opts.open} aria-controls="run-options" onClick={() => opts.setOpen(!opts.open)}
      title="Model, effort and attempts" aria-label={label === "Options" ? "Run options" : `Run options: ${label}`}>
      {label}
    </button>
  );
}

/** `blocked`: why attempts aren't available for this request (a mission, a continued run), or null. */
export function RunOptionsPanel({ opts, blocked }: { opts: RunOptions; blocked: string | null }) {
  if (!opts.open) return null;
  const limit = opts.limit ?? 4;
  const count = blocked ? 1 : opts.attempts;
  const mainLabel = opts.model ? modelLabel(opts.model) : "default";
  return (
    <div id="run-options" className="run-options" role="group" aria-label="Run options">
      <div className="run-options-row">
        <label className="run-options-field">
          <span>Model</span>
          <select className="input" value={opts.model} onChange={(e) => opts.setModel(e.target.value)}>
            {MODELS.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
          </select>
        </label>
        <label className="run-options-field">
          <span>Effort</span>
          <select className="input" value={opts.effort} onChange={(e) => opts.setEffort(e.target.value as Effort | "")}>
            {EFFORT_CHOICES.map((c) => <option key={c.value} value={c.value}>{c.label}</option>)}
          </select>
        </label>
      </div>
      <div className="run-options-field">
        <span id="attempts-label">Attempts</span>
        <div className="segmented compact" role="radiogroup" aria-labelledby="attempts-label">
          {ATTEMPT_COUNTS.map((n) => (
            <button key={n} type="button" role="radio" aria-checked={count === n}
              disabled={n > 1 && (!!blocked || n > limit)} onClick={() => opts.setAttempts(n)}
              title={n > limit ? `This sandbox has memory for ${limit} agent${limit === 1 ? "" : "s"} at once` : undefined}>
              {n}
            </button>
          ))}
        </div>
      </div>
      {blocked ? <p className="run-options-note">{blocked}</p> : count > 1 ? (
        <>
          <p className="run-options-note">
            {count} agents work on the same prompt at once, each on its own branch. You compare them and keep one.
            It costs about {count} times as much.
          </p>
          <div className="run-options-models">
            {Array.from({ length: count }, (_, i) => (
              <label key={i} className="run-options-field">
                <span>Attempt {i + 1}</span>
                <select className="input" value={opts.perAttempt[i]} onChange={(e) => opts.setPerAttempt(i, e.target.value)}>
                  <option value="">Same ({mainLabel})</option>
                  {MODELS.filter((m) => m.value).map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
                </select>
              </label>
            ))}
          </div>
        </>
      ) : limit < 2 ? (
        <p className="run-options-note">This sandbox has memory for one agent at a time, so it can't run attempts.</p>
      ) : null}
    </div>
  );
}

/** A run's model and effort as small chips; without a chosen model, the one it used, marked as the default. */
export function RunChips({ run }: { run: Run }) {
  const model = runModel(run);
  return (
    <>
      {run.role === "attempts" && run.attempt != null && <span className="run-chip">{run.attempt} attempts</span>}
      {model && (
        <span className={`run-chip ${model.chosen ? "" : "is-default"}`}
          title={model.chosen ? "Model chosen for this run" : "No model was chosen: the default, which the run used"}>
          {model.label}
        </span>
      )}
      {run.effort && <span className="run-chip" title="Effort chosen for this run">{effortLabel(run.effort)} effort</span>}
    </>
  );
}
