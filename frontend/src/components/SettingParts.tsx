import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Icon } from "./ui";

export type SaveStatus = "idle" | "saving" | "saved" | "error";

/**
 * One save model for every setting: it saves itself. Switches and menus save on change; text saves
 * once typing pauses, or at once on blur or Enter. `status` drives the inline Saving / Saved note,
 * so no setting needs its own Save button or a toast.
 */
export function useAutoSave<T>(value: T, saved: T, save: (v: T) => Promise<void>, opts: { valid?: boolean; delay?: number } = {}) {
  const { valid = true, delay = 800 } = opts;
  const [status, setStatus] = useState<SaveStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const timer = useRef<number | null>(null);
  const latest = useRef(value);
  latest.current = value;
  const saveRef = useRef(save);
  saveRef.current = save;
  const changed = JSON.stringify(value) !== JSON.stringify(saved);

  const flush = async () => {
    if (timer.current) window.clearTimeout(timer.current);
    timer.current = null;
    const v = latest.current;
    if (!valid || JSON.stringify(v) === JSON.stringify(saved)) return;
    setStatus("saving");
    setError(null);
    try {
      await saveRef.current(v);
      setStatus("saved");
    } catch (e) {
      setStatus("error");
      setError((e as Error).message);
    }
  };

  useEffect(() => {
    if (!changed || !valid) return;
    timer.current = window.setTimeout(flush, delay);
    return () => {
      if (timer.current) window.clearTimeout(timer.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(value), valid]);

  useEffect(() => {
    if (status !== "saved") return;
    const t = window.setTimeout(() => setStatus("idle"), 2500);
    return () => window.clearTimeout(t);
  }, [status]);

  return { status, error, flush, pending: changed && valid };
}

/** Wraps a save that happens on change (a switch, a menu), for the same Saving / Saved note. */
export function useInstantSave() {
  const [status, setStatus] = useState<SaveStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (status !== "saved") return;
    const t = window.setTimeout(() => setStatus("idle"), 2500);
    return () => window.clearTimeout(t);
  }, [status]);
  const run = async (fn: () => Promise<unknown>) => {
    setStatus("saving");
    setError(null);
    try {
      await fn();
      setStatus("saved");
    } catch (e) {
      setStatus("error");
      setError((e as Error).message);
    }
  };
  return { status, error, run, busy: status === "saving" };
}

export function SaveState({ status, error, pending, note }: {
  status: SaveStatus;
  error?: string | null;
  pending?: boolean;
  /** When it takes effect, shown with Saved. */
  note?: string;
}) {
  if (status === "error") return <span className="save-state save-state-error" role="alert">Not saved: {error}</span>;
  if (status === "saving") return <span className="save-state" aria-live="polite">Saving…</span>;
  if (status === "saved") {
    return (
      <span className="save-state save-state-ok" aria-live="polite">
        <Icon name="check" size={14} /> Saved{note ? `; ${note}` : ""}
      </span>
    );
  }
  if (pending) return <span className="save-state">Unsaved</span>;
  return null;
}

/** An (i) button that shows the longer explanation of a setting; the setting itself keeps one line. */
export function Info({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(false);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  return (
    <span className="info" ref={ref}>
      <button type="button" className="info-button" aria-expanded={open} aria-controls={id}
        aria-label={`More about ${label}`} title={`More about ${label}`} onClick={() => setOpen((o) => !o)}>
        <Icon name="info" size={14} />
      </button>
      {open && <span id={id} className="info-pop" role="note">{children}</span>}
    </span>
  );
}

/** A setting: its name, one line on what it does, the (i) for the rest, its control, and the save note. */
export function Setting({ label, htmlFor, line, info, control, state, children }: {
  label: string;
  htmlFor?: string;
  line: ReactNode;
  info?: ReactNode;
  control?: ReactNode;
  state?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="setting">
      <div className="setting-text">
        <div className="setting-label">
          {htmlFor ? <label htmlFor={htmlFor}>{label}</label> : <span>{label}</span>}
          {info && <Info label={label}>{info}</Info>}
        </div>
        <p className="setting-line">{line}</p>
      </div>
      {control && <div className="setting-control">{control}</div>}
      {children && <div className="setting-body">{children}</div>}
      {state && <div className="setting-state">{state}</div>}
    </div>
  );
}

/** A group of settings with a heading, one card. */
export function SettingsGroup({ id, title, line, children, aside }: {
  id?: string;
  title: string;
  line?: ReactNode;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="card settings-group" id={id} aria-labelledby={id ? `${id}-title` : undefined}>
      <header className="settings-group-head">
        <div>
          <h2 id={id ? `${id}-title` : undefined}>{title}</h2>
          {line && <p>{line}</p>}
        </div>
        {aside}
      </header>
      {children}
    </section>
  );
}
