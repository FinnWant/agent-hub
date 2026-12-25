import { createContext, useCallback, useContext, useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from "react";
import type { SandboxState } from "../lib/api";

const STATE_LABEL: Record<SandboxState, string> = {
  creating: "Creating",
  running: "Running",
  stopped: "Stopped",
  error: "Error",
  destroyed: "Destroyed",
};

export function StatusDot({ state }: { state: SandboxState }) {
  return <span className={`dot dot-${state}`} aria-hidden />;
}

export function StatusBadge({ state }: { state: SandboxState }) {
  return (
    <span className={`badge badge-${state}`}>
      <StatusDot state={state} />
      {STATE_LABEL[state]}
    </span>
  );
}

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="kbd">{children}</kbd>;
}

export function Dialog({
  title,
  description,
  onClose,
  children,
  footer,
  labelledBy = "dialog-title",
}: {
  title: string;
  description?: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer: ReactNode;
  labelledBy?: string;
}) {
  const ref = useRef<HTMLDivElement>(null);
  // Parents pass a fresh onClose on every render (and pages re-render on each poll). Read it
  // through a ref so the effect below runs once on open; re-running it would yank focus
  // back to the first field mid-typing.
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    const prev = document.activeElement as HTMLElement | null;
    const first = ref.current?.querySelector<HTMLElement>("[autofocus], input, select, textarea, button");
    first?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCloseRef.current();
      if (e.key === "Tab" && ref.current) {
        // keep focus inside the dialog
        const items = ref.current.querySelectorAll<HTMLElement>(
          "button:not(:disabled), input:not(:disabled), select, textarea, [tabindex]:not([tabindex='-1'])",
        );
        if (!items.length) return;
        const [a, z] = [items[0], items[items.length - 1]];
        if (e.shiftKey && document.activeElement === a) {
          e.preventDefault();
          z.focus();
        } else if (!e.shiftKey && document.activeElement === z) {
          e.preventDefault();
          a.focus();
        }
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      prev?.focus?.();
    };
  }, []);

  return (
    <div className="dialog-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="dialog" role="dialog" aria-modal="true" aria-labelledby={labelledBy} ref={ref}>
        <div className="dialog-head">
          <h2 id={labelledBy}>{title}</h2>
          {description && <p>{description}</p>}
        </div>
        <div className="dialog-body">{children}</div>
        <div className="dialog-foot">{footer}</div>
      </div>
    </div>
  );
}

interface Toast {
  id: number;
  kind: "error" | "success" | "info";
  text: string;
}

const ToastCtx = createContext<(kind: Toast["kind"], text: string) => void>(() => {});

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const push = useCallback((kind: Toast["kind"], text: string) => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t.slice(-3), { id, kind, text }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), kind === "error" ? 8000 : 4000);
  }, []);
  return (
    <ToastCtx.Provider value={push}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {toasts.map((t) => (
          <div key={t.id} className={`toast toast-${t.kind}`}>
            <span className="dot" aria-hidden />
            <span>{t.text}</span>
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

export const useToast = () => useContext(ToastCtx);

const paths = {
  plus: "M8 3.5v9M3.5 8h9",
  terminal: "M3 4.5l3.5 3.5L3 11.5M8 12h5",
  play: "M5 3.5v9l7-4.5z",
  stop: "M4.5 4.5h7v7h-7z",
  trash: "M3 4.5h10M6.5 4.5V3h3v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5",
  back: "M9.5 3.5L5 8l4.5 4.5",
  box: "M8 2l5.5 3v6L8 14l-5.5-3V5zM2.5 5L8 8l5.5-3M8 8v6",
  list: "M5.5 4.5h8M5.5 8h8M5.5 11.5h8M2.5 4.5h.5M2.5 8h.5M2.5 11.5h.5",
  logout: "M6 3H3.5v10H6M10 5l3 3-3 3M13 8H6",
  refresh: "M12.5 6A5 5 0 1 0 13 9M12.5 2.5V6H9",
  clear: "M4 4l8 8M12 4l-8 8",
  bell: "M4 11.5V7a4 4 0 0 1 8 0v4.5l1 1H3zM6.5 13.5a1.5 1.5 0 0 0 3 0",
  external: "M9.5 3H13v3.5M13 3L7.5 8.5M11.5 9.5V13h-8.5V4.5H6.5",
  broom: "M10.5 2.5L7 8M4 8.5h6l1 5H3zM6 11v2.5M8 11v2.5",
  chevron: "M6 4l4 4-4 4",
  check: "M3.5 8.5l3 3 6-7",
  inbox: "M2.5 9.5h3l1 2h3l1-2h3M2.5 9.5L4 3.5h8l1.5 6v3.5h-11z",
  arrowDown: "M8 3v10M4 9l4 4 4-4",
  arrowUp: "M8 13V3M4 7l4-4 4 4",
  expand: "M3 6.5V3h3.5M13 6.5V3H9.5M3 9.5V13h3.5M13 9.5V13H9.5",
  collapse: "M6.5 3v3.5H3M9.5 3v3.5H13M6.5 13V9.5H3M9.5 13V9.5H13",
  paperclip: "M10.5 5L6 9.5a1.4 1.4 0 0 0 2 2L13 6.5a2.8 2.8 0 0 0-4-4L4 7.5a4.2 4.2 0 0 0 6 6l3-3",
  search: "M7 12a5 5 0 1 0 0-10 5 5 0 0 0 0 10zM10.5 10.5L14 14",
  pin: "M6 2.5h4M7 2.5v4L4.5 9h7L9 6.5v-4M8 9v4.5",
  archive: "M2.5 3.5h11v3h-11zM3.5 6.5v6h9v-6M6.5 9h3",
  file: "M4 2.5h5l3 3v8H4zM9 2.5v3h3",
  board: "M2.5 3h3v10h-3zM6.5 3h3v6h-3zM10.5 3h3v8h-3z",
  clock: "M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12zM8 4.5V8l2.5 1.5",
  more: "M3.5 8h.01M8 8h.01M12.5 8h.01",
  info: "M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12zM8 7.5v3.5M8 5h.01",
};

export function Icon({ name, size = 16 }: { name: keyof typeof paths; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 16 16" fill="none" aria-hidden
      stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
      <path d={paths[name]} />
    </svg>
  );
}

export interface MenuItem {
  label: string;
  /** Why it's off, or what it does when that isn't obvious from the label. */
  hint?: string;
  disabled?: boolean;
  danger?: boolean;
  onSelect?: () => void;
  href?: string;
}

/**
 * A labelled "More" button that opens a short list of actions: the secondary actions of a page
 * live here, with words, instead of as a row of bare icons.
 */
export function Menu({ label = "More", items }: { label?: string; items: (MenuItem | false | null | undefined)[] }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const shown = items.filter(Boolean) as MenuItem[];
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(false);
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setOpen(false);
      ref.current?.querySelector<HTMLButtonElement>(".menu-button")?.focus();
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    ref.current?.querySelector<HTMLElement>(".menu-item:not(:disabled)")?.focus();
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  if (!shown.length) return null;
  const onListKey = (e: ReactKeyboardEvent) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    const all = [...(ref.current?.querySelectorAll<HTMLElement>(".menu-item:not(:disabled)") ?? [])];
    const at = all.indexOf(document.activeElement as HTMLElement);
    all[(at + (e.key === "ArrowDown" ? 1 : all.length - 1)) % all.length]?.focus();
  };
  return (
    <div className="menu" ref={ref}>
      <button type="button" className="btn btn-sm menu-button" aria-haspopup="menu" aria-expanded={open}
        onClick={() => setOpen((o) => !o)} title={`${label} actions`}>
        <Icon name="more" size={14} /> {label}
      </button>
      {open && (
        <div className="menu-list" role="menu" onKeyDown={onListKey}>
          {shown.map((it) => it.href ? (
            <a key={it.label} role="menuitem" className="menu-item" href={it.href} target="_blank" rel="noreferrer"
              onClick={() => setOpen(false)}>
              <span>{it.label}</span>{it.hint && <small>{it.hint}</small>}
            </a>
          ) : (
            <button key={it.label} type="button" role="menuitem" disabled={it.disabled}
              className={`menu-item${it.danger ? " menu-item-danger" : ""}`}
              onClick={() => { setOpen(false); it.onSelect?.(); }}>
              <span>{it.label}</span>{it.hint && <small>{it.hint}</small>}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
