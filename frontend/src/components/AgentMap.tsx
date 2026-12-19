import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api, type Mission, type MissionTask, type Run, type RunEvent, type SystemInfo } from "../lib/api";
import { useRunEvents } from "../lib/useRunEvents";

/*
 * The run's agents as a live tree: the lead, its builders (a mission) and the helpers each one sends
 * out (scouts, a reviewer). Working agents glow; one writing code glows brighter and names the file;
 * scouts appear when sent and fade once they report back. Built from the run's event stream (and each
 * running builder's own stream), so it needs nothing new from the server.
 */

type Status = "working" | "writing" | "reviewing" | "waiting" | "done" | "failed" | "planned";

type Activity = { verb: string; target?: string; code?: boolean };

type Helper = {
  id: string;
  role: string;
  desc: string;
  done: boolean;
  failed: boolean;
  doneSeq: number | null;
  activity: Activity | null;
};

const LINGER_MS = 3500; // a finished scout stays this long, fading, before it leaves the tree
const QUIET_S = 25;     // no step for this long: shown as waiting, not working

/* ---------------------------------------------------------------- Reading the event stream */

function roleOf(role: string): string {
  return (role.split(":").pop() ?? role).toLowerCase();
}

/** At most n words, with an ellipsis when cut. */
function words(text: string, n = 10): string {
  const w = text.trim().replace(/\s+/g, " ").split(" ");
  return w.length > n ? w.slice(0, n).join(" ") + "…" : w.join(" ");
}

/** A path as the last two parts, without the sandbox's prefixes. */
function shortPath(p: string): string {
  const clean = p.replace(/^\/workspace\/(\.kiln\/wt\/[^/]+\/)?/, "");
  const parts = clean.split("/").filter(Boolean);
  return parts.length > 2 ? "…/" + parts.slice(-2).join("/") : clean;
}

const KILN_VERBS: Record<string, string> = {
  plan: "Planning the tasks", delegate: "Starting a builder on", merge: "Merging", retry: "Retrying",
  cancel: "Cancelling", answer: "Answering a builder", decide: "Recording a decision", ask: "Asking the lead",
  report: "Reporting back", message: "Messaging", status: "Checking on the builders", note: "Leaving a note",
};

/** What a tool call means, in a few words. */
function activityOf(name: string, input: string): Activity {
  const text = input.trim();
  switch (name) {
    case "Edit": case "Write": case "MultiEdit": case "NotebookEdit":
      return { verb: "Writing", target: shortPath(text), code: true };
    case "Read":
      return { verb: "Reading", target: shortPath(text), code: true };
    case "Grep": case "Glob": case "LS":
      return { verb: "Searching for", target: words(text, 4), code: true };
    case "WebFetch": case "WebSearch":
      return { verb: "Looking up docs" };
    case "Agent": case "Task":
      return { verb: "Briefing a helper" };
    case "TodoWrite":
      return { verb: "Updating its plan" };
    case "Bash": {
      const kiln = text.match(/^kiln\s+(\w+)(?:\s+(T\d+))?/);
      if (kiln) return { verb: KILN_VERBS[kiln[1]] ?? `kiln ${kiln[1]}`, target: kiln[2], code: !!kiln[2] };
      if (/\b(pytest|vitest|jest|npm (run )?test|pnpm (run )?(test|verify)|make (test|check)|cargo test|go test)\b/.test(text)) {
        return { verb: "Running the tests" };
      }
      if (/\b(ruff|eslint|tsc|pyright|mypy|lint)\b/.test(text)) return { verb: "Running the linters" };
      if (/^git\s/.test(text)) return { verb: "Using git" };
      return { verb: "Running", target: words(text, 4), code: true };
    }
    default:
      return { verb: name || "Working" };
  }
}

/** The lead's (or a builder's) own steps and its helpers, from its event stream. */
function readStream(events: RunEvent[]) {
  const helpers = new Map<string, Helper>();
  let own: { activity: Activity; seq: number } | null = null;
  let lastSeq = -1;
  let verdict: "approve" | "changes" | null = null;
  let sent = 0;
  for (const e of events) {
    lastSeq = e.seq;
    if (e.type !== "log") continue;
    if (e.kind === "agent") {
      sent += 1;
      helpers.set(e.id, { id: e.id, role: roleOf(e.role), desc: e.text, done: false, failed: false, doneSeq: null, activity: null });
    } else if (e.kind === "agent_done") {
      const h = helpers.get(e.id);
      if (h) Object.assign(h, { done: true, failed: e.is_error, doneSeq: e.seq });
    } else if (e.kind === "review") {
      verdict = e.verdict;
    } else if (e.kind === "tool") {
      const a = activityOf(e.name ?? "", e.text);
      const h = e.parent ? helpers.get(e.parent) : undefined;
      if (h) h.activity = a;
      else if (!e.parent) own = { activity: a, seq: e.seq };
    }
  }
  return { helpers: [...helpers.values()], own, lastSeq, verdict, sent };
}

/** When this page first saw each key: the server's clock may differ from the browser's. */
function useFirstSeen() {
  const seen = useRef(new Map<string, number>());
  return (key: string) => {
    let t = seen.current.get(key);
    if (t == null) {
      t = Date.now();
      seen.current.set(key, t);
    }
    return t;
  };
}

function useNow(on: boolean, ms = 1000) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!on) return;
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [on, ms]);
  return now;
}

function modelName(m: string | null | undefined): string | null {
  if (!m) return null;
  return m.replace(/^claude-/, "").replace(/-(\d+)-(\d+)$/, " $1.$2").replace(/-(\d+)$/, " $1");
}

/* ---------------------------------------------------------------- The map */

export function AgentMap({ run, events, active, system, onOpen }: {
  run: Run;
  events: RunEvent[];
  active: boolean;
  system: SystemInfo | null;
  onOpen?: (runId: string) => void;
}) {
  const now = useNow(active);
  const firstSeen = useFirstSeen();
  const team = system?.agent.team;
  const lead = useMemo(() => readStream(events), [events]);

  const isMission = run.role === "lead";
  const [mission, setMission] = useState<Mission | null>(null);
  const missionEvents = events.filter((e) => e.type === "log" && e.kind === "mission").length;
  useEffect(() => {
    if (!isMission) return;
    let live = true;
    const load = () => api.mission(run.id).then((m) => live && setMission(m)).catch(() => {});
    load();
    if (!active) return () => { live = false; };
    const t = setInterval(() => document.visibilityState === "visible" && load(), 4000);
    return () => { live = false; clearInterval(t); };
  }, [run.id, isMission, active, missionEvents]);

  const ownSince = lead.own ? firstSeen(`own:${run.id}:${lead.own.seq}`) : null;
  const leadQuiet = ownSince == null || now - ownSince > QUIET_S * 1000;
  const builders = (mission?.tasks ?? []).filter((t) => t.builder);
  const anyBuilding = builders.some((t) => t.builder!.state === "running" || t.builder!.state === "queued");
  const leadNote = [...(mission?.log ?? [])].reverse().find((l) => l.kind === "note" && l.author === "lead");
  const waitingTasks = (mission?.tasks ?? []).filter((t) => !t.builder && (t.state === "planned" || t.state === "proposed")).length;

  let leadStatus: Status = active ? "working" : run.state === "succeeded" ? "done" : "failed";
  let leadActivity: Activity | null = lead.own?.activity ?? null;
  if (active && leadActivity?.code && leadActivity.verb === "Writing") leadStatus = "writing";
  if (active && leadQuiet && (anyBuilding || lead.helpers.some((h) => !h.done))) {
    leadStatus = "waiting";
    leadActivity = { verb: anyBuilding ? "Waiting on its builders" : "Waiting on its helpers" };
  }
  if (!active) leadActivity = { verb: run.state === "succeeded" ? "Finished" : `Ended: ${run.state.replace("_", " ")}` };

  const leadHelpers = visibleHelpers(lead.helpers, active, now, firstSeen, run.id);
  const isBuilder = run.role === "builder";
  const leadLabel = isBuilder ? `Builder · ${run.task_id ?? ""}` : isMission || run.team ? "Lead" : "Agent";
  const leadModel = modelName(isBuilder ? team?.builder
    : run.team || isMission ? (team?.lead ?? system?.agent.model) : system?.agent.model);
  const solo = !isMission && !isBuilder && !run.team && lead.sent === 0;
  const { boxRef, treeRef, fit } = useFit();
  // With builders below, the lead's own scouts and reviewer sit beside it, keeping the tree narrow.
  const side = builders.length > 0 && leadHelpers.length > 0;
  const leadNode = <Node role={isBuilder ? "builder" : "lead"} label={leadLabel} model={leadModel} status={leadStatus} activity={leadActivity} />;

  return (
    <div className="amap" aria-label="Agent architecture">
      <div className="amap-scroll" ref={boxRef}>
        <div className="amap-sizer" style={fit.scale < 1 ? { width: fit.w * fit.scale, height: fit.h * fit.scale } : undefined}>
        <ul className="amap-tree" ref={treeRef}
          style={fit.scale < 1 ? { transform: `scale(${fit.scale})`, transformOrigin: "top left" } : undefined}>
          <li>
            {side ? (
              <div className="amap-leadrow">
                <span aria-hidden />
                {leadNode}
                <div className="amap-side" aria-label="The lead's helpers">
                  {leadHelpers.map((h) => <HelperNode key={h.id} h={h} system={system} verdict={lead.verdict} />)}
                </div>
              </div>
            ) : leadNode}
            {(builders.length > 0 || (!side && leadHelpers.length > 0)) && (
              <ul>
                {builders.map((t) => (
                  <li key={t.key}>
                    <BuilderNode task={t} model={modelName(team?.builder)} system={system} onOpen={onOpen}
                      leadActive={active} />
                  </li>
                ))}
                {!side && leadHelpers.map((h) => (
                  <li key={h.id}><HelperNode h={h} system={system} verdict={lead.verdict} /></li>
                ))}
              </ul>
            )}
          </li>
        </ul>
        </div>
      </div>
      <div className="amap-foot">
        {isMission && (
          <span>
            {mission ? `${mission.tasks.length} task${mission.tasks.length === 1 ? "" : "s"}` : "Loading the mission…"}
            {waitingTasks > 0 && ` · ${waitingTasks} waiting for a builder`}
          </span>
        )}
        {isMission && mission?.tasks.length === 0 && leadNote && (
          <span className="amap-why">No builders: {leadNote.text.replace(/^Doing this myself:\s*/i, "")}</span>
        )}
        {lead.sent > 0 && <span>{lead.sent} helper{lead.sent === 1 ? "" : "s"} sent by the {leadLabel.toLowerCase()}</span>}
        {solo && <span>A single agent. Start a Mission, or turn on Lead with helpers in Settings, to see a team here.</span>}
        <span className="amap-legend" aria-hidden>
          <i className="k-work" /> working <i className="k-write" /> writing code <i className="k-review" /> reviewing
        </span>
      </div>
    </div>
  );
}

/** The smallest scale the tree is shrunk to; a wider team scrolls sideways. */
const MIN_SCALE = 0.7;
// Growing back waits this long, so an agent that appears and leaves again (a reviewer, a scout)
// doesn't make the tree shrink and grow in a burst.
const GROW_DELAY = 1200;

/** Scale the tree down to the box's width (never up, never below MIN_SCALE; then it scrolls).
 *  Only the width counts: every card has a fixed width, so the tree's width changes only when
 *  agents come or go. Its height changes whenever a card's text wraps differently (several times a
 *  second in a busy mission), so fitting the height made the tree zoom in and out; it scrolls
 *  instead. The scroll box keeps room for its scroll bar (scrollbar-gutter), so a scroll bar
 *  appearing can't change the width and start a loop. Shrinking happens at once, growing after
 *  GROW_DELAY, and the scale moves in steps of 2%. */
function useFit() {
  const boxRef = useRef<HTMLDivElement>(null);
  const treeRef = useRef<HTMLUListElement>(null);
  const [fit, setFit] = useState({ scale: 1, w: 0, h: 0 });
  useLayoutEffect(() => {
    const box = boxRef.current;
    const tree = treeRef.current;
    if (!box || !tree) return;
    let current = 1;
    let grow = 0;
    const compute = () => {
      // offsetWidth/offsetHeight ignore the transform: the tree's natural size, however it's scaled.
      const w = tree.offsetWidth;
      const h = tree.offsetHeight;
      let target = 1;
      if (w > 0 && !window.matchMedia?.("(max-width: 760px)").matches) { // a phone: an indented list, no scaling
        const style = getComputedStyle(box);
        const roomW = box.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
        target = Math.max(MIN_SCALE, Math.min(1, Math.floor((roomW / w) * 50) / 50));
      }
      return { target, w, h };
    };
    const apply = (scale: number, w: number, h: number) => {
      current = scale;
      setFit((old) => (old.scale === scale && Math.abs(old.w - w) <= 1 && Math.abs(old.h - h) <= 1
        ? old : { scale, w, h }));
    };
    const measure = () => {
      const { target, w, h } = compute();
      window.clearTimeout(grow);
      if (target <= current) {
        apply(target, w, h);
        return;
      }
      apply(current, w, h);
      grow = window.setTimeout(() => {
        const next = compute();
        if (next.target > current) apply(next.target, next.w, next.h);
      }, GROW_DELAY);
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(box);
    ro.observe(tree);
    return () => {
      ro.disconnect();
      window.clearTimeout(grow);
    };
  }, []);
  return { boxRef, treeRef, fit };
}

/** Running helpers, finished scouts for a moment while they fade out, and the latest reviewer. */
function visibleHelpers(helpers: Helper[], active: boolean, now: number, firstSeen: (k: string) => number, scope: string) {
  const lastReviewer = [...helpers].reverse().find((h) => h.role === "reviewer");
  return helpers.filter((h) => {
    if (!h.done) return active;
    if (h === lastReviewer) return true;
    return active && now - firstSeen(`done:${scope}:${h.id}`) < LINGER_MS;
  }).map((h) => ({ ...h, leaving: h.done && h !== lastReviewer }));
}

function BuilderNode({ task, model, system, onOpen, leadActive }: {
  task: MissionTask;
  model: string | null;
  system: SystemInfo | null;
  onOpen?: (runId: string) => void;
  leadActive: boolean;
}) {
  const b = task.builder!;
  const live = leadActive && (b.state === "running" || b.state === "queued");
  const { events } = useRunEvents(b.id, () => {}, live);
  const now = useNow(live);
  const firstSeen = useFirstSeen();
  const s = useMemo(() => readStream(events), [events]);
  let status: Status;
  let activity: Activity | null;
  if (live) {
    activity = s.own?.activity ?? { verb: b.state === "queued" ? "Starting up" : "Getting its bearings" };
    status = activity.code && activity.verb === "Writing" ? "writing" : "working";
    const since = s.own ? firstSeen(`own:${b.id}:${s.own.seq}`) : null;
    if (s.helpers.some((h) => !h.done && h.role === "reviewer") && (since == null || now - since > 3000)) {
      status = "waiting";
      activity = { verb: "Waiting on its reviewer" };
    }
  } else {
    const merged = task.state === "merged";
    status = b.state === "succeeded" ? "done" : b.state === "running" || b.state === "queued" ? "waiting" : "failed";
    activity = { verb: merged ? "Merged" : b.state === "succeeded" ? "Done, waiting to merge" : `Ended: ${b.state.replace("_", " ")}` };
  }
  const helpers = visibleHelpers(s.helpers, live, now, firstSeen, b.id);
  return (
    <>
      <Node role="builder" label={`Builder · ${task.key}`} model={model} status={status} activity={activity}
        sub={words(task.title, 8)} onClick={onOpen ? () => onOpen(b.id) : undefined} />
      {helpers.length > 0 && (
        <ul>
          {helpers.map((h) => <li key={h.id}><HelperNode h={h} system={system} verdict={s.verdict} /></li>)}
        </ul>
      )}
    </>
  );
}

function HelperNode({ h, system, verdict }: { h: Helper & { leaving: boolean }; system: SystemInfo | null; verdict: "approve" | "changes" | null }) {
  const team = system?.agent.team;
  const reviewer = h.role === "reviewer";
  const model = modelName(reviewer ? team?.reviewer : h.role === "scout" ? team?.scout : null);
  let status: Status = h.done ? (h.failed ? "failed" : "done") : reviewer ? "reviewing" : "working";
  let activity: Activity;
  if (h.done) {
    activity = reviewer
      ? { verb: verdict === "approve" ? "Approved the work" : verdict === "changes" ? "Asked for changes" : "Finished its review" }
      : { verb: h.failed ? "Came back with an error" : "Reported back" };
  } else {
    activity = { verb: words(h.desc || (reviewer ? "Reviewing the change" : "Looking into it"), 10) };
  }
  if (h.done && reviewer && verdict === "changes") status = "failed";
  const step = !h.done && h.activity?.target ? h.activity : null;
  return (
    <Node role={h.role === "reviewer" || h.role === "scout" ? h.role : "helper"} label={h.role} model={model}
      status={status} activity={activity} step={step} leaving={h.leaving} small={!reviewer} />
  );
}

const STATUS_LABEL: Record<Status, string> = {
  working: "working", writing: "writing code", reviewing: "reviewing", waiting: "waiting",
  done: "done", failed: "stopped", planned: "planned",
};

function Node({ role, label, model, status, activity, sub, step, onClick, leaving, small }: {
  role: string;
  label: string;
  model: string | null;
  status: Status;
  activity: Activity | null;
  sub?: string;
  step?: Activity | null;
  onClick?: () => void;
  leaving?: boolean;
  small?: boolean;
}) {
  const Tag = onClick ? "button" : "div";
  return (
    <Tag type={onClick ? "button" : undefined} onClick={onClick}
      className={`anode anode-${role} is-${status} ${leaving ? "is-leaving" : ""} ${small ? "is-small" : ""}`}
      title={onClick ? "Open this builder's run" : undefined}
      aria-label={`${label}: ${STATUS_LABEL[status]}${activity ? `, ${activity.verb} ${activity.target ?? ""}` : ""}`}>
      <span className="anode-head">
        <span className="anode-dot" aria-hidden />
        <strong>{label}</strong>
        {model && <span className="anode-model mono">{model}</span>}
      </span>
      {sub && <span className="anode-sub">{sub}</span>}
      {activity && <ActivityLine a={activity} />}
      {step && <ActivityLine a={step} faint />}
    </Tag>
  );
}

function ActivityLine({ a, faint }: { a: Activity; faint?: boolean }) {
  return (
    <span className={`anode-what ${faint ? "is-faint" : ""}`}>
      {a.verb}
      {a.target && <> {a.code ? <code>{a.target}</code> : a.target}</>}
    </span>
  );
}
