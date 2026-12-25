import { ago, clock } from "../lib/format";
import {
  cardStatus,
  elapsed,
  minutesLeft,
  money,
  prLabel,
  sourceBadge,
  type Card,
  type QueuedCard,
  type RequestCard,
  type RunCard,
} from "../lib/board";
import "../styles/board.css";

function Status({ card }: { card: Card }) {
  const { label, tone } = cardStatus(card);
  return (
    <span className={`bstatus bstatus-${tone}`}>
      <span className="bstatus-dot" aria-hidden />
      {label}
    </span>
  );
}

function Meta({ parts }: { parts: (string | null | false | undefined)[] }) {
  const shown = parts.filter(Boolean) as string[];
  if (!shown.length) return null;
  return (
    <span className="bcard-meta">
      <span className="bcard-meta-in">
        {shown.map((p, i) => (
          <span key={i} className={i === 0 ? "bcard-where" : undefined}>{p}</span>
        ))}
      </span>
    </span>
  );
}

function RunBody({ card, now }: { card: RunCard; now: number }) {
  const active = card.state === "queued" || card.state === "running";
  const source = sourceBadge(card);
  const pr = prLabel(card);
  const model = card.model ? `${card.model}${card.effort ? ` · ${card.effort}` : ""}` : null;
  const badges = card.verify || pr || source || card.attempts;
  return (
    <>
      <span className="bcard-top">
        <Status card={card} />
        {active ? (
          <span className="bcard-time mono" title={card.started_at ? `Started ${clock(card.started_at)}; time spent waiting on you isn't counted` : undefined}>
            {elapsed(card, now)}
          </span>
        ) : (
          <span className="bcard-time mono" title={clock(card.at)}>{ago(card.at)}</span>
        )}
      </span>
      <span className="bcard-title">{card.title}</span>
      {card.error && <span className="bcard-error">{card.error}</span>}
      <Meta parts={[card.sandbox_name, money(card.cost, card.cost_estimated), model,
        active && card.account ? `Account ${card.account}` : null]} />
      {card.mission && card.mission.total > 0 && (
        <span className="bcard-mission">
          <span className="bcard-mission-text">Mission · {card.mission.done} of {card.mission.total} tasks done</span>
          <span className="bcard-bar" aria-hidden>
            <span style={{ width: `${Math.round((100 * card.mission.done) / card.mission.total)}%` }} />
          </span>
        </span>
      )}
      {badges && (
        <span className="bcard-badges">
          {card.verify && (
            <span className={`bbadge ${card.verify === "passed" ? "bbadge-success" : "bbadge-danger"}`}>
              {card.verify === "passed" ? "Checks pass" : "Checks fail"}
            </span>
          )}
          {pr && <span className={`bbadge ${card.pr_state === "merged" ? "bbadge-success" : ""}`}>{pr}</span>}
          {card.attempts != null && card.attempts > 1 && <span className="bbadge">{card.attempts} attempts</span>}
          {source && !(card.source_kind === "attempts" && card.attempts != null && card.attempts > 1) && (
            <span className="bbadge bbadge-source" title={source.title}>{source.label}</span>
          )}
        </span>
      )}
    </>
  );
}

function QueuedBody({ card }: { card: QueuedCard }) {
  const source = sourceBadge(card);
  return (
    <>
      <span className="bcard-top">
        <Status card={card} />
        <span className="bcard-time mono" title={`Queued ${clock(card.at)}`}>#{card.position}</span>
      </span>
      <span className="bcard-title">{card.title}</span>
      <Meta parts={[card.sandbox_name, card.model, card.mode === "mission" ? "Mission" : null,
        card.continues ? "Continues a run" : null]} />
      {(card.paused || source) && (
        <span className="bcard-badges">
          {card.paused && <span className="bbadge bbadge-warning" title={card.note ?? undefined}>Queue paused</span>}
          {source && <span className="bbadge bbadge-source" title={source.title}>{source.label}</span>}
        </span>
      )}
    </>
  );
}

function RequestBody({ card, now }: { card: RequestCard; now: number }) {
  const left = minutesLeft(card.deadline, now);
  const detail = card.body && !card.body.startsWith(card.title) ? card.body : null;
  return (
    <>
      <span className="bcard-top">
        <Status card={card} />
        <span className="bcard-time mono" title={clock(card.at)}>{ago(card.at)}</span>
      </span>
      <span className="bcard-title">{card.title}</span>
      {detail && <span className="bcard-detail">{detail}</span>}
      <Meta parts={[card.sandbox_name, card.run_title]} />
      {left && <span className="bcard-badges"><span className="bbadge bbadge-warning">{left}</span></span>}
    </>
  );
}

/** One piece of work on the board: a link to its run (or to the sandbox's queue). */
export default function BoardCard({ card, now, col, index }: { card: Card; now: number; col: string; index: number }) {
  const { tone } = cardStatus(card);
  return (
    <a href={card.href} className={`bcard bcard-${tone} bcard-${card.kind}`} data-col={col} data-index={index}>
      {card.kind === "run" && <RunBody card={card} now={now} />}
      {card.kind === "queued" && <QueuedBody card={card} />}
      {card.kind === "request" && <RequestBody card={card} now={now} />}
    </a>
  );
}
