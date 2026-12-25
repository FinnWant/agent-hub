import { useCallback, useEffect, useRef, useState } from "react";
import type { RunEvent } from "../lib/api";
import { evidenceApi, evidenceStamp, imageUrl, isPhoneShot, type Screenshot } from "../lib/evidence";
import { clock } from "../lib/format";
import { Icon } from "./ui";
import "../styles/evidence.css";

/** The screenshots the agent took of its running app, as a strip of thumbnails; nothing when there are none. */
export function EvidenceStrip({ runId, events }: { runId: string; events?: RunEvent[] }) {
  const [items, setItems] = useState<Screenshot[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<number | null>(null);
  const thumbs = useRef<(HTMLButtonElement | null)[]>([]);
  const stamp = evidenceStamp(events);

  useEffect(() => {
    let live = true;
    setError(null);
    evidenceApi.list(runId)
      .then((r) => live && setItems(r.items))
      .catch((e) => live && setError((e as Error).message));
    return () => { live = false; };
  }, [runId, stamp]);

  useEffect(() => {
    setItems(null);
    setOpen(null);
  }, [runId]);

  const close = useCallback(() => {
    setOpen(null);
    if (open !== null) requestAnimationFrame(() => thumbs.current[open]?.focus());
  }, [open]);

  if (error) {
    return <p className="evidence-error muted">Couldn't load the screenshots: {error}</p>;
  }
  if (!items || items.length === 0) return null;
  const phones = items.filter(isPhoneShot).length;
  return (
    <section className="evidence" aria-labelledby={`evidence-${runId}`}>
      <div className="evidence-head">
        <h4 id={`evidence-${runId}`}>Screenshots</h4>
        <span className="muted">
          {items.length} taken by the agent{phones > 0 && phones < items.length ? `, ${phones} at phone size` : ""}
        </span>
      </div>
      <ul className="evidence-strip">
        {items.map((s, i) => (
          <li key={s.id}>
            <button type="button" className="evidence-thumb" ref={(el) => { thumbs.current[i] = el; }}
              onClick={() => setOpen(i)} aria-label={`${s.name}: open screenshot ${i + 1} of ${items.length}`}>
              <span className="evidence-thumb-img">
                <img src={imageUrl(s.id, true)} alt="" loading="lazy" decoding="async" width={240} height={150} />
                {isPhoneShot(s) && <span className="evidence-tag">phone</span>}
              </span>
              <span className="evidence-thumb-name" title={s.name}>{s.name}</span>
            </button>
          </li>
        ))}
      </ul>
      {open !== null && items[open] && (
        <EvidenceViewer items={items} index={open} onIndex={setOpen} onClose={close} />
      )}
    </section>
  );
}

function EvidenceViewer({ items, index, onIndex, onClose }: {
  items: Screenshot[];
  index: number;
  onIndex: (i: number) => void;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const [loaded, setLoaded] = useState<string | null>(null);
  const s = items[index];
  const go = useCallback((i: number) => onIndex(Math.max(0, Math.min(items.length - 1, i))), [items.length, onIndex]);
  const keys = useRef({ go, onClose, index, last: items.length - 1 });
  keys.current = { go, onClose, index, last: items.length - 1 };

  useEffect(() => {
    ref.current?.querySelector<HTMLElement>(".evidence-close")?.focus();
    const onKey = (e: KeyboardEvent) => {
      const k = keys.current;
      if (e.key === "Escape") { e.preventDefault(); k.onClose(); }
      else if (e.key === "ArrowRight") { e.preventDefault(); k.go(k.index + 1); }
      else if (e.key === "ArrowLeft") { e.preventDefault(); k.go(k.index - 1); }
      else if (e.key === "Home") { e.preventDefault(); k.go(0); }
      else if (e.key === "End") { e.preventDefault(); k.go(k.last); }
      else if (e.key === "Tab" && ref.current) {
        const all = ref.current.querySelectorAll<HTMLElement>("button:not(:disabled), a[href], [tabindex='0']");
        if (!all.length) return;
        const [a, z] = [all[0], all[all.length - 1]];
        if (e.shiftKey && document.activeElement === a) { e.preventDefault(); z.focus(); }
        else if (!e.shiftKey && document.activeElement === z) { e.preventDefault(); a.focus(); }
      }
    };
    document.addEventListener("keydown", onKey);
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.removeEventListener("keydown", onKey);
      document.body.style.overflow = overflow;
    };
  }, []);

  useEffect(() => {
    stage.current?.scrollTo({ top: 0 });
  }, [index]);

  const tall = s.height > s.width * 1.6;
  // A phone screenshot is taken at twice the pixels; shown at the page's own width it reads like the phone did.
  const cssWidth = Number(s.viewport.split("x")[0]) || 0;
  return (
    <div className="evidence-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="evidence-viewer" role="dialog" aria-modal="true" aria-labelledby="evidence-viewer-title" ref={ref}>
        <header className="evidence-viewer-head">
          <div className="evidence-viewer-meta">
            <h2 id="evidence-viewer-title">{s.name}</h2>
            <p>
              {s.title && <span className="evidence-viewer-title">{s.title}</span>}
              {s.url && <span className="mono evidence-viewer-url">{s.url}</span>}
              <span className="muted mono">
                {s.viewport ? `${s.viewport.replace("x", "×")}${isPhoneShot(s) ? " (phone)" : ""} · ` : ""}{clock(s.taken_at)}
              </span>
            </p>
          </div>
          <span className="muted mono evidence-count" aria-live="polite">{index + 1} / {items.length}</span>
          <a className="btn btn-ghost btn-sm evidence-open" href={imageUrl(s.id)} target="_blank" rel="noopener noreferrer"
            title="Open the image at full size in a new tab">
            <Icon name="external" size={14} /> <span>Full size</span>
          </a>
          <button type="button" className="btn btn-ghost btn-sm evidence-close" onClick={onClose} aria-label="Close">
            <Icon name="clear" size={14} />
          </button>
        </header>
        <div className={`evidence-stage ${tall ? "is-tall" : ""}`} ref={stage} tabIndex={0}
          aria-label="Screenshot; scroll to see all of it">
          <img key={s.id} src={imageUrl(s.id)} alt={`Screenshot: ${s.name}${s.title ? `, ${s.title}` : ""}`}
            width={s.width || undefined} height={s.height || undefined}
            className={loaded === s.id ? "is-loaded" : ""} onLoad={() => setLoaded(s.id)}
            style={tall && cssWidth ? { width: cssWidth } : undefined} />
          {loaded !== s.id && <span className="evidence-loading muted">Loading…</span>}
        </div>
        {items.length > 1 && (
          <footer className="evidence-viewer-foot">
            <button type="button" className="btn btn-sm" onClick={() => go(index - 1)} disabled={index === 0}>
              <Icon name="back" size={14} /> Previous
            </button>
            <span className="muted evidence-hint">Use ← and → to step through</span>
            <button type="button" className="btn btn-sm" onClick={() => go(index + 1)} disabled={index === items.length - 1}>
              Next <span className="evidence-next-icon"><Icon name="back" size={14} /></span>
            </button>
          </footer>
        )}
      </div>
    </div>
  );
}
