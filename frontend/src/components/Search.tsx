import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { api, type SearchResult } from "../lib/api";
import { ago } from "../lib/format";
import { navigate } from "../lib/router";
import { Icon, Kbd } from "./ui";

export const SEARCH_KEY = /Mac|iPhone|iPad/.test(navigator.userAgent) ? "⌘K" : "Ctrl K";

const STATE: Record<string, string> = {
  queued: "Queued", running: "Running", succeeded: "Succeeded", failed: "Failed", cancelled: "Cancelled",
  timed_out: "Timed out",
};

/** Opens on Cmd/Ctrl+K anywhere (and from the sidebar). */
export function useSearchShortcut(open: () => void) {
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key.toLowerCase() === "k" && (e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey) {
        // Leave the terminal its own Ctrl+K (clear line): only take it outside xterm.
        if ((e.target as HTMLElement | null)?.closest?.(".xterm")) return;
        e.preventDefault();
        open();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open]);
}

function Marked({ text, marks }: { text: string; marks: [number, number][] }) {
  const out: ReactNode[] = [];
  let at = 0;
  marks.forEach(([a, b], i) => {
    if (a > at) out.push(text.slice(at, a));
    out.push(<mark key={i}>{text.slice(a, b)}</mark>);
    at = b;
  });
  if (at < text.length) out.push(text.slice(at));
  return <>{out}</>;
}

export default function SearchDialog({ onClose }: { onClose: () => void }) {
  const [q, setQ] = useState("");
  const [results, setResults] = useState<SearchResult[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [active, setActive] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const prev = useRef<HTMLElement | null>(document.activeElement as HTMLElement | null);

  useEffect(() => {
    input.current?.focus();
    const back = prev.current;
    return () => back?.focus?.();
  }, []);

  // Search as you type, a moment after the last key; drop answers to older queries.
  useEffect(() => {
    const query = q.trim();
    if (!query) {
      setResults(null);
      setError(null);
      return;
    }
    let stale = false;
    const t = setTimeout(() => {
      api.search(query).then(
        (r) => { if (!stale) { setResults(r.results); setActive(0); setError(null); } },
        (e) => { if (!stale) setError((e as Error).message); },
      );
    }, 160);
    return () => { stale = true; clearTimeout(t); };
  }, [q]);

  useEffect(() => {
    listRef.current?.querySelector<HTMLElement>(`[data-i="${active}"]`)?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const open = (r: SearchResult) => {
    onClose();
    navigate(`/sandboxes/${encodeURIComponent(r.sandbox_id)}/runs?run=${encodeURIComponent(r.id)}`);
  };

  const onKey = (e: KeyboardEvent) => {
    const n = results?.length ?? 0;
    if (e.key === "Escape") { e.preventDefault(); onClose(); }
    else if (e.key === "ArrowDown" && n) { e.preventDefault(); setActive((a) => (a + 1) % n); }
    else if (e.key === "ArrowUp" && n) { e.preventDefault(); setActive((a) => (a - 1 + n) % n); }
    else if (e.key === "Enter" && results?.[active]) { e.preventDefault(); open(results[active]); }
  };

  return (
    <div className="dialog-backdrop search-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="dialog search-dialog" role="dialog" aria-modal="true" aria-label="Search runs" onKeyDown={onKey}>
        <div className="search-field">
          <Icon name="search" />
          <input ref={input} className="search-input" type="search" value={q} onChange={(e) => setQ(e.target.value)}
            placeholder="Search runs: prompts, titles, reports, branches, sandboxes" aria-label="Search runs"
            role="combobox" aria-expanded={!!results?.length} aria-controls="search-results"
            aria-activedescendant={results?.length ? `search-r-${active}` : undefined} maxLength={200} />
          <Kbd>Esc</Kbd>
        </div>
        <div className="search-body">
          {error && <p className="search-empty" role="alert">{error}</p>}
          {!error && results === null && (
            <p className="search-empty">
              Every word has to match. Put <span className="mono">"quotes"</span> around a phrase. Archived runs are
              found too.
            </p>
          )}
          {!error && results?.length === 0 && <p className="search-empty">No runs match “{q.trim()}”.</p>}
          {!!results?.length && (
            <ul className="search-results" id="search-results" role="listbox" ref={listRef}>
              {results.map((r, i) => (
                <li key={r.id} id={`search-r-${i}`} data-i={i} role="option" aria-selected={i === active}
                  className="search-result" onMouseEnter={() => setActive(i)} onMouseDown={(e) => e.preventDefault()}
                  onClick={() => open(r)}>
                  <span className="search-result-top">
                    <span className={`dot run-dot-${r.state}`} aria-hidden />
                    <span className="search-result-title">{r.title || "(no prompt)"}</span>
                    {r.pinned && <span className="search-tag" title="Pinned"><Icon name="pin" size={12} /></span>}
                    {r.archived && <span className="search-tag">Archived</span>}
                  </span>
                  <span className="search-result-meta">
                    {r.sandbox_name ?? r.sandbox_id} · {r.role === "lead" ? "Mission · " : r.role === "builder" ? "Builder · " : ""}
                    {STATE[r.state] ?? r.state} · {ago(r.created_at)} · <span className="mono">{r.id.slice(0, 6)}</span>
                  </span>
                  {r.match && r.match.field !== "title" && (
                    <span className="search-result-snippet">
                      <span className="search-result-field">{r.match.field}</span>
                      <Marked text={r.match.text} marks={r.match.marks} />
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </div>
  );
}
