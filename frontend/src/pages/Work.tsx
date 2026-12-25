import { useEffect, useState, type ReactNode } from "react";
import { RequestCard, NEEDS_YOU_EVENT, usePendingRequests } from "../components/Requests";
import { RUNS_CHANGED_EVENT } from "../components/SidebarActivity";
import { Icon } from "../components/ui";
import { automations, type Schedule } from "../lib/automations";
import { boardApi, cardStatus, elapsed, money, prLabel, type Board, type RunCard } from "../lib/board";
import { ago, clock } from "../lib/format";
import { useTitle } from "../lib/router";
import { usePoll } from "../lib/usePoll";
import "../styles/board.css";
import "../styles/work.css";

const DONE_SHOWN = 6;

function useNow(fast: boolean): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now() / 1000), fast ? 1000 : 30000);
    return () => clearInterval(t);
  }, [fast]);
  return now;
}

/** Reloads on the hub's events as well as on its timer, so a finished run shows up at once. */
function useBoard() {
  const board = usePoll(() => boardApi.board({}), 5000);
  const { reload } = board;
  useEffect(() => {
    window.addEventListener(RUNS_CHANGED_EVENT, reload);
    window.addEventListener(NEEDS_YOU_EVENT, reload);
    return () => {
      window.removeEventListener(RUNS_CHANGED_EVENT, reload);
      window.removeEventListener(NEEDS_YOU_EVENT, reload);
    };
  }, [reload]);
  return board;
}

function Status({ card }: { card: RunCard }) {
  const { label, tone } = cardStatus(card);
  return (
    <span className={`bstatus bstatus-${tone}`}>
      <span className="bstatus-dot" aria-hidden />
      {label}
    </span>
  );
}

function plural(n: number, one: string, many = `${one}s`) {
  return `${n} ${n === 1 ? one : many}`;
}

function summary(needs: number, working: number, queued: number, next: Schedule | undefined): string {
  const parts: string[] = [];
  parts.push(needs ? `${plural(needs, "thing")} need${needs === 1 ? "s" : ""} you` : "Nothing needs you");
  parts.push(working ? `${plural(working, "agent")} working` : "no agents working");
  if (queued) parts.push(`${queued} queued`);
  if (next?.next_label) parts.push(`next scheduled ${next.next_label}`);
  return parts.join(" · ");
}

function ReviewCard({ card }: { card: RunCard }) {
  const pick = card.review === "pick";
  const facts = [
    card.verify === "passed" ? "checks pass" : card.verify === "failed" ? "checks fail" : null,
    pick && card.attempts ? `${card.attempts} attempts` : null,
    prLabel(card),
    money(card.cost, card.cost_estimated),
  ].filter(Boolean);
  return (
    <article className="work-card">
      <div className="work-card-top">
        <Status card={card} />
        <span className="work-where">{card.sandbox_name} · {ago(card.at)}</span>
      </div>
      <h3 className="work-card-title">{card.title}</h3>
      {facts.length > 0 && <p className="work-card-facts">{facts.join(" · ")}</p>}
      <div className="work-card-actions">
        <a className="btn" href={card.href}>{pick ? "Compare attempts" : "Review"}</a>
      </div>
    </article>
  );
}

function WorkingRow({ card, now }: { card: RunCard; now: number }) {
  const waiting = card.needs_you;
  return (
    <li>
      <a className="work-row" href={card.href}>
        <span className={`work-pulse${waiting ? " work-pulse-wait" : ""}`} aria-hidden />
        <span className="work-row-main">
          <span className="work-row-title">{card.title}</span>
          <span className="work-row-meta">
            {card.sandbox_name}
            {card.mission ? ` · step ${card.mission.done + 1} of ${card.mission.total}` : ""}
            {waiting ? " · waiting on you" : ""}
          </span>
        </span>
        <span className="work-row-time">{elapsed(card, now)}</span>
        <span className="work-row-go">Watch <Icon name="chevron" size={14} /></span>
      </a>
    </li>
  );
}

function DoneRow({ card }: { card: RunCard }) {
  return (
    <li>
      <a className="work-row" href={card.href}>
        <Status card={card} />
        <span className="work-row-main">
          <span className="work-row-title">{card.title}</span>
          <span className="work-row-meta">{card.sandbox_name}{card.error ? ` · ${card.error}` : ""}</span>
        </span>
        <span className="work-row-time">{ago(card.at)}</span>
      </a>
    </li>
  );
}

function Section({ title, count, link, children }: {
  title: string;
  count?: number;
  link?: { href: string; label: string };
  children: ReactNode;
}) {
  return (
    <section className="work-section" aria-label={title}>
      <header className="work-section-head">
        <h2>{title}</h2>
        {count != null && count > 0 && <span className="work-count">{count}</span>}
        {link && <a className="work-section-link" href={link.href}>{link.label}</a>}
      </header>
      {children}
    </section>
  );
}

function ComingUp({ schedules }: { schedules: Schedule[] | null }) {
  if (!schedules) return null;
  const next = schedules.filter((s) => s.enabled && s.next_at).sort((a, b) => a.next_at! - b.next_at!).slice(0, 4);
  return (
    <section className="work-rail-card" aria-label="Coming up">
      <h2>Coming up</h2>
      {next.length ? (
        <ul className="work-rail-list">
          {next.map((s) => (
            <li key={s.id}>
              <span className="work-rail-when">{s.next_label ?? clock(s.next_at!)}</span>
              <span className="work-rail-what">{s.name || s.label}</span>
              <span className="work-rail-where">{s.sandbox_name}</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="work-rail-empty">Nothing scheduled. Run a task on a timer, like a nightly dependency check.</p>
      )}
      <a className="btn btn-ghost btn-sm" href="/automations">{next.length ? "All automations" : "Add a schedule"}</a>
    </section>
  );
}

function FirstRun() {
  return (
    <div className="work-first">
      <h2>Start with a sandbox</h2>
      <p>A sandbox is a container with your repository in it. Agents work there, and their work comes back here for you to review.</p>
      <a className="btn btn-primary" href="/sandboxes?new=1"><Icon name="plus" /> New sandbox</a>
    </div>
  );
}

export default function Work() {
  useTitle("Home");
  const board = useBoard();
  const requests = usePendingRequests();
  const schedules = usePoll(() => automations.schedules().then((r) => r.items), 60000);
  const data: Board | null = board.data;
  const running = (data?.columns.running.items ?? []).filter((c): c is RunCard => c.kind === "run");
  const now = useNow(running.length > 0);

  if (!data) {
    if (board.error) {
      return (
        <div className="page">
          <div className="banner banner-danger"><strong>Couldn't load your work.</strong> {board.error.message}</div>
        </div>
      );
    }
    return <div className="page" aria-busy="true"><div className="skeleton" style={{ height: 240 }} /></div>;
  }

  const ready = data.columns.ready.items.filter((c): c is RunCard => c.kind === "run");
  const done = [...data.columns.done.items, ...data.columns.failed.items]
    .filter((c): c is RunCard => c.kind === "run")
    .sort((a, b) => b.at - a.at);
  const queued = data.columns.running.queued ?? 0;
  const needs = requests.items.length + ready.length;
  const nextSchedule = (schedules.data ?? []).filter((s) => s.enabled && s.next_at).sort((a, b) => a.next_at! - b.next_at!)[0];
  const empty = !data.sandboxes.length;

  return (
    <div className="page work">
      <header className="page-head">
        <div>
          <h1>Home</h1>
          <p>{empty ? "No sandboxes yet" : summary(needs, running.length, queued, nextSchedule)}</p>
        </div>
        {!empty && (
          <div className="page-head-actions">
            <a className={`btn${ready.length ? "" : " btn-primary"}`} href="/sandboxes">
              <Icon name="plus" /> New run
            </a>
            {ready.length > 0 && <a className="btn btn-primary" href={ready[0].href}>Review next</a>}
          </div>
        )}
      </header>

      {empty ? <FirstRun /> : (
        <div className="work-grid">
          <div className="work-main">
            {needs > 0 && (
              <Section title="Needs you" count={needs}>
                <div className="work-cards">
                  {requests.items.map((r) => <RequestCard key={r.id} req={r} onDone={requests.reload} showSandbox />)}
                  {ready.map((c) => <ReviewCard key={c.id} card={c} />)}
                </div>
              </Section>
            )}

            <Section title="Working now" count={running.length} link={{ href: "/board", label: "Open board" }}>
              {running.length ? (
                <ul className="work-list">{running.map((c) => <WorkingRow key={c.id} card={c} now={now} />)}</ul>
              ) : (
                <p className="work-empty">
                  No agents working{queued ? `; ${queued} task${queued === 1 ? "" : "s"} queued` : ""}.{" "}
                  <a href="/sandboxes">Start a run</a>
                </p>
              )}
            </Section>

            {done.length > 0 && (
              <Section title="Done recently" link={done.length > DONE_SHOWN ? { href: "/board", label: "See all" } : undefined}>
                <ul className="work-list">{done.slice(0, DONE_SHOWN).map((c) => <DoneRow key={c.id} card={c} />)}</ul>
              </Section>
            )}
          </div>
          <aside className="work-rail" aria-label="Schedules">
            <ComingUp schedules={schedules.data} />
          </aside>
        </div>
      )}
    </div>
  );
}
