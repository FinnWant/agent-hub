import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import BoardCard from "../components/BoardCard";
import { NEEDS_YOU_EVENT } from "../components/Requests";
import { RUNS_CHANGED_EVENT } from "../components/SidebarActivity";
import { Icon } from "../components/ui";
import {
  boardApi,
  COLUMN_IDS,
  COLUMN_LABEL,
  COLUMN_TONE,
  columnEmptyText,
  defaultColumn,
  type Board as BoardData,
  type Card,
  type ColumnId,
} from "../lib/board";
import { clock } from "../lib/format";
import { navigate, useQuery, useTitle, withQuery } from "../lib/router";
import { usePoll } from "../lib/usePoll";
import "../styles/board.css";

const PHONE = "(max-width: 760px)";
const TAB_LABEL: Record<ColumnId, string> = { ...COLUMN_LABEL, ready: "Review" };

function useMediaQuery(query: string): boolean {
  const [matches, setMatches] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mq = window.matchMedia(query);
    const on = () => setMatches(mq.matches);
    on();
    mq.addEventListener("change", on);
    return () => mq.removeEventListener("change", on);
  }, [query]);
  return matches;
}

/** Seconds since the epoch, ticking every second while something runs (elapsed times), else every 30. */
function useNow(fast: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), fast ? 1000 : 30000);
    return () => clearInterval(t);
  }, [fast]);
  return now;
}

function countLabel(id: ColumnId, board: BoardData): string {
  const col = board.columns[id];
  return `${col.count}${col.more ? "+" : ""}`;
}

function CardList({ cards, col, now }: { cards: Card[]; col: ColumnId; now: number }) {
  const runs = cards.filter((c) => c.kind !== "queued");
  const next = cards.filter((c) => c.kind === "queued");
  return (
    <>
      {runs.length > 0 && (
        <ul className="bcol-list">
          {runs.map((c, i) => <li key={`${c.kind}:${c.id}`}><BoardCard card={c} now={now} col={col} index={i} /></li>)}
        </ul>
      )}
      {next.length > 0 && (
        <>
          <h3 className="bcol-sub">Up next<span className="num">{next.length}</span></h3>
          <ul className="bcol-list">
            {next.map((c, i) => (
              <li key={`${c.kind}:${c.id}`}><BoardCard card={c} now={now} col={col} index={runs.length + i} /></li>
            ))}
          </ul>
        </>
      )}
    </>
  );
}

function ColumnFoot({ id, board }: { id: ColumnId; board: BoardData }) {
  const col = board.columns[id];
  return (
    <>
      {col.more && <p className="bcol-note">Showing the latest {col.count}.</p>}
      {id === "needs_you" && col.items.length > 0 && (
        <p className="bcol-note">Answer in the run, or all together on <a href="/">Home</a>.</p>
      )}
    </>
  );
}

/** Arrow keys move between cards: up and down in a column, left and right to the next column with cards. */
function moveFocus(e: KeyboardEvent<HTMLElement>, root: HTMLElement | null, columns: ColumnId[]) {
  if (!root || !["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
  if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
  const from = (e.target as HTMLElement).closest<HTMLAnchorElement>("a[data-col]");
  if (!from) return;
  const cardsOf = (col: string) => [...root.querySelectorAll<HTMLAnchorElement>(`a[data-col="${col}"]`)];
  const col = from.dataset.col!;
  const here = cardsOf(col);
  const i = here.indexOf(from);
  let target: HTMLAnchorElement | undefined;
  if (e.key === "ArrowDown") target = here[i + 1];
  else if (e.key === "ArrowUp") target = here[i - 1];
  else if (e.key === "Home") target = here[0];
  else if (e.key === "End") target = here[here.length - 1];
  else {
    const step = e.key === "ArrowRight" ? 1 : -1;
    for (let c = columns.indexOf(col as ColumnId) + step; c >= 0 && c < columns.length; c += step) {
      const there = cardsOf(columns[c]);
      if (there.length) {
        target = there[Math.min(i, there.length - 1)];
        break;
      }
    }
  }
  if (target) {
    e.preventDefault();
    target.focus();
    target.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
}

function Columns({ board, now, filtered }: { board: BoardData; now: number; filtered: boolean }) {
  const ref = useRef<HTMLDivElement>(null);
  return (
    <div className="board-cols" ref={ref} onKeyDown={(e) => moveFocus(e, ref.current, COLUMN_IDS)}>
      {COLUMN_IDS.map((id) => {
        const col = board.columns[id];
        const empty = col.items.length === 0;
        return (
          <section key={id} className={`bcol bcol-${COLUMN_TONE[id]}${empty ? " is-empty" : ""}`} aria-labelledby={`bcol-${id}`}>
            <header className="bcol-head">
              <span className="bcol-dot" aria-hidden />
              <h2 id={`bcol-${id}`}>{COLUMN_LABEL[id]}</h2>
              {!empty && (
                <span className="bcol-count num" aria-label={`${countLabel(id, board)} ${id === "running" ? "running" : "cards"}`}>
                  {countLabel(id, board)}
                </span>
              )}
              {id === "running" && (col.queued ?? 0) > 0 && (
                <span className="bcol-extra muted">+{col.queued} up next</span>
              )}
            </header>
            {empty ? (
              <p className="bcol-empty">{columnEmptyText(id, board.window_days, filtered)}</p>
            ) : (
              <div className="bcol-body">
                <CardList cards={col.items} col={id} now={now} />
                <ColumnFoot id={id} board={board} />
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}

function PhoneBoard({ board, now, filtered }: { board: BoardData; now: number; filtered: boolean }) {
  const [shown, setTab] = useState<ColumnId>(() => defaultColumn(board));
  const tabs = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const onTabKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const next = COLUMN_IDS[(COLUMN_IDS.indexOf(shown) + step + COLUMN_IDS.length) % COLUMN_IDS.length];
    setTab(next);
    tabs.current?.querySelector<HTMLButtonElement>(`#btab-${next}`)?.focus();
  };
  const col = board.columns[shown];
  return (
    <>
      <div className="board-tabs" role="tablist" aria-label="Columns" ref={tabs} onKeyDown={onTabKey}>
        {COLUMN_IDS.map((id) => (
          <button key={id} id={`btab-${id}`} type="button" role="tab" aria-selected={id === shown}
            aria-controls="board-panel" tabIndex={id === shown ? 0 : -1}
            className={`btab btab-${COLUMN_TONE[id]}${board.columns[id].count ? "" : " is-empty"}`} onClick={() => setTab(id)}>
            <span className="btab-label">{TAB_LABEL[id]}</span>
            {board.columns[id].count > 0 && <span className="btab-count num">{countLabel(id, board)}</span>}
          </button>
        ))}
      </div>
      <div id="board-panel" role="tabpanel" aria-labelledby={`btab-${shown}`} className="board-panel" ref={list}
        onKeyDown={(e) => moveFocus(e, list.current, [shown])}>
        {col.items.length === 0 ? (
          <p className="bcol-empty card">{columnEmptyText(shown, board.window_days, filtered)}</p>
        ) : (
          <>
            <CardList cards={col.items} col={shown} now={now} />
            <ColumnFoot id={shown} board={board} />
          </>
        )}
      </div>
    </>
  );
}

function Skeleton() {
  return (
    <div className="board-cols" aria-hidden>
      {COLUMN_IDS.map((id) => (
        <section key={id} className={`bcol bcol-${COLUMN_TONE[id]}`}>
          <header className="bcol-head"><span className="bcol-dot" /><h2>{COLUMN_LABEL[id]}</h2></header>
          <div className="bcol-body"><div className="bcard-skeleton skeleton" /><div className="bcard-skeleton skeleton" /></div>
        </section>
      ))}
    </div>
  );
}

/** Every sandbox's work on one screen, by where it stands. */
export default function Board() {
  useTitle("Board");
  const query = useQuery();
  const sandbox = query.get("sandbox");
  const mine = query.get("mine") === "1";
  const key = `${sandbox ?? ""}|${mine}`;
  const phone = useMediaQuery(PHONE);

  const { data, error, reload } = usePoll(
    () => boardApi.board({ sandbox, mine }).then((board) => ({ key, board, at: Date.now() / 1000 })),
    5000,
  );
  const lastKey = useRef(key);
  useEffect(() => {
    if (lastKey.current === key) return;
    lastKey.current = key;
    reload();
  }, [key, reload]);
  useEffect(() => {
    window.addEventListener(NEEDS_YOU_EVENT, reload);
    window.addEventListener(RUNS_CHANGED_EVENT, reload);
    return () => {
      window.removeEventListener(NEEDS_YOU_EVENT, reload);
      window.removeEventListener(RUNS_CHANGED_EVENT, reload);
    };
  }, [reload]);

  const board = data?.board ?? null;
  const running = !!board?.columns.running.count;
  const now = useNow(running);
  const stale = !!data && data.key !== key;
  const setFilter = useCallback((params: Record<string, string | null>) => navigate(withQuery(params), true), []);
  const sandboxes = board?.sandboxes ?? [];
  const unknownSandbox = !!sandbox && !!board && !stale && !sandboxes.some((s) => s.id === sandbox);
  const nothingAtAll = !!board && !sandbox && !mine && COLUMN_IDS.every((id) => board.columns[id].items.length === 0);

  return (
    <div className="page page-wide board-page">
      <header className="page-head board-head">
        <div>
          <h1>Board</h1>
          <p>Every sandbox's work, by where it stands. Open a card to go to its run.</p>
        </div>
        <div className="board-filters">
          <label className="visually-hidden" htmlFor="board-sandbox">Sandbox</label>
          <select id="board-sandbox" className="input board-select" value={sandbox ?? ""}
            onChange={(e) => setFilter({ sandbox: e.target.value || null })}>
            <option value="">All sandboxes</option>
            {sandboxes.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            {unknownSandbox && <option value={sandbox!}>(a sandbox that's gone)</option>}
          </select>
          <div className="segmented compact board-who" role="radiogroup" aria-label="Whose work">
            <button type="button" role="radio" aria-checked={!mine} onClick={() => setFilter({ mine: null })}
              title="Include what schedules, issues and pull request fixes started">With automations</button>
            <button type="button" role="radio" aria-checked={mine} onClick={() => setFilter({ mine: "1" })}
              title="Only what you started yourself">Only mine</button>
          </div>
        </div>
      </header>

      {error && (
        <div className={`banner ${board ? "banner-warning" : "banner-danger"} board-banner`} role="alert">
          <div>
            {board
              ? `Couldn't refresh the board (${error.message}). Showing it as it was at ${clock(data!.at)}.`
              : `Couldn't load the board: ${error.message}`}
          </div>
          <button type="button" className="btn btn-sm" onClick={reload}><Icon name="refresh" size={14} /> Try again</button>
        </div>
      )}

      {!board ? (
        !error && <Skeleton />
      ) : nothingAtAll ? (
        <div className="card empty">
          <Icon name="board" size={20} />
          <h2>Nothing on the board yet</h2>
          <p>When you start a run in any sandbox, it shows up here while it works, when it needs you and when it's ready for review.</p>
          <a className="btn" href="/sandboxes">Go to sandboxes</a>
        </div>
      ) : (
        <div className={`board-wrap${stale ? " is-stale" : ""}`} aria-busy={stale}>
          {phone
            ? <PhoneBoard board={board} now={now} filtered={!!sandbox || mine} />
            : <Columns board={board} now={now} filtered={!!sandbox || mine} />}
        </div>
      )}
    </div>
  );
}
