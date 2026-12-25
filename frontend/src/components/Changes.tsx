import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { Diff, Hunk, getChangeKey, isDelete, isInsert, parseDiff, type ChangeData, type FileData,
  type GutterOptions } from "react-diff-view";
import "react-diff-view/style/index.css";
import { api, ApiError, type Run, type RunDiff, type Sandbox } from "../lib/api";
import { ago } from "../lib/format";
import { navigate, useQuery, withQuery } from "../lib/router";
import { REVIEW_LABEL, lineLabel, reviewApi, reviewable, type ReviewComment, type Side } from "../lib/review";
import { attemptsApi, modelLabel } from "../lib/attempts";
import { RunBadge } from "./Runs";
import { ReviewBar } from "./ReviewBar";
import { CommentForm, CommentThread, LooseComments, NotePanel, useReview } from "./ReviewComments";
import { useToast } from "./ui";
import { EvidenceStrip } from "./EvidenceStrip";

type View = "unified" | "split";

/** Where a line of the diff is: removed lines by their old number, the rest by their new one. */
function lineOf(c: ChangeData): [Side, number] {
  if (isInsert(c)) return ["new", c.lineNumber];
  if (isDelete(c)) return ["old", c.lineNumber];
  return ["new", c.newLineNumber];
}

const sigil = (c: ChangeData) => (isInsert(c) ? "+" : isDelete(c) ? "-" : " ");

/** Lines picked for a new comment, as positions in the file's list of changes. */
interface Selection {
  path: string;
  anchor: number;
  start: number;
  end: number;
  text: string;
}

// Phones and tablets: a tap anywhere on a line picks it, not just on its number.
const coarse = () => window.matchMedia?.("(pointer: coarse)").matches ?? false;

/** Review a run: its branch against the point where it left the base branch, with comments. */
export default function Changes({ sb }: { sb: Sandbox }) {
  const toast = useToast();
  const [runs, setRuns] = useState<Run[] | null>(null);
  const picked = useQuery().get("run");
  const [diff, setDiff] = useState<RunDiff | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<View>(() => (window.innerWidth > 1100 ? "split" : "unified"));
  const [canPr, setCanPr] = useState(false);
  const [sel, setSel] = useState<Selection | null>(null);
  const [sending, setSending] = useState(false);

  const loadRuns = useCallback(() => api.runs(sb.id).then(async (rs) => {
    // Attempts aren't in the run list: each follows its group.
    const attempts = await Promise.all(rs.map((r) => (r.role === "attempts"
      ? attemptsApi.get(r.id).then((g) => g.attempts, () => [] as Run[]) : Promise.resolve([] as Run[]))));
    setRuns(rs.flatMap((r, i) => [r, ...attempts[i]]).filter((r) => r.commit_sha && r.role !== "builder"));
  }).catch((e) => setError((e as Error).message)), [sb.id]);
  useEffect(() => { loadRuns(); }, [loadRuns]);
  useEffect(() => {
    api.system().then((s) => setCanPr(!!s.agent.github_token && !!sb.repo_url && /^https:\/\/github\.com\//.test(sb.repo_url)))
      .catch(() => {});
  }, [sb.repo_url]);

  // Opens on the run named in the URL, else the newest one waiting for review, else the newest.
  const runId = (picked && runs?.some((r) => r.id === picked) ? picked : null)
    ?? runs?.find((r) => r.review === "ready")?.id ?? runs?.[0]?.id ?? null;
  const pick = (id: string) => navigate(withQuery({ run: id }), true);
  const run = runs?.find((r) => r.id === runId) ?? null;
  const updateRun = (r: Run) => setRuns((rs) => rs?.map((x) => (x.id === r.id ? r : x)) ?? rs);
  const { view: review, reload: reloadReview, drafts } = useReview(runId);

  useEffect(() => {
    setSel(null);
    if (!runId || sb.state !== "running") return;
    setDiff(null);
    setError(null);
    api.runDiff(runId).then(setDiff).catch((e) => setError((e as Error).message));
  }, [runId, sb.state]);

  const parsed: FileData[] = useMemo(() => {
    if (!diff?.patch) return [];
    try {
      return parseDiff(diff.patch, { nearbySequences: "zip" });
    } catch {
      return [];
    }
  }, [diff]);

  if (sb.state !== "running") {
    return <div className="card empty"><h2>Sandbox is stopped</h2><p>Start it to review changes.</p></div>;
  }
  if (runs && !runs.length) {
    return (
      <div className="card empty">
        <h2>Nothing to review yet</h2>
        <p>When a run changes files, its commit on <span className="mono">agent/&lt;run-id&gt;</span> shows up here as a diff.</p>
      </div>
    );
  }

  const totals = diff?.files.reduce((t, f) => ({ a: t.a + (f.added ?? 0), r: t.r + (f.removed ?? 0) }), { a: 0, r: 0 });
  const editable = !!run && reviewable(run) && !["merged", "discarded", "pick"].includes(run.review ?? "");
  const lineComments = review?.comments ?? [];
  const shownPaths = new Set(diff?.files.map((f) => f.path) ?? []);

  const send = async () => {
    if (!run) return;
    setSending(true);
    try {
      const out = await reviewApi.send(run.id);
      updateRun(out.run);
      toast("success", out.started ? `Sent to the agent: run ${out.started.id.slice(0, 6)} is starting`
        : "Sent. The run that takes your comments waits in the queue until this sandbox is free.");
      reloadReview();
    } catch (e) {
      const err = e as ApiError;
      toast("error", err.reasons?.length ? err.reasons.join(" ") : err.message);
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="changes">
      <div className="changes-bar">
        <label className="visually-hidden" htmlFor="run-pick">Run</label>
        <select id="run-pick" className="input changes-select" value={runId ?? ""} onChange={(e) => pick(e.target.value)}>
          {runs?.map((r) => (
            <option key={r.id} value={r.id}>
              {r.role === "attempt" && `↳ Attempt ${r.attempt}${r.model ? ` (${modelLabel(r.model)})` : ""} · `}
              {r.prompt.split("\n")[0].slice(0, 70)} · {ago(r.created_at)}{r.review ? ` · ${REVIEW_LABEL[r.review]}` : ""}
            </option>
          ))}
        </select>
        {run && <RunBadge state={run.state} />}
        <span className="spacer" />
        <div className="segmented compact" role="radiogroup" aria-label="Diff layout">
          {(["unified", "split"] as View[]).map((v) => (
            <button key={v} type="button" role="radio" aria-checked={view === v} onClick={() => setView(v)}>{v}</button>
          ))}
        </div>
      </div>

      {run && (
        <ReviewBar run={run} where="changes" onChange={updateRun} drafts={drafts} onSend={send} sending={sending}
          view={review} canPr={canPr} />
      )}
      {run && review && <NotePanel runId={run.id} view={review} editable={editable} onChanged={reloadReview} />}

      {diff && (
        <div className="changes-summary mono">
          <span>{diff.branch}</span>
          <span className="muted">vs {diff.base}</span>
          <span>{diff.files.length} file{diff.files.length === 1 ? "" : "s"}</span>
          {totals && <span><span className="add">+{totals.a}</span> <span className="del">−{totals.r}</span></span>}
        </div>
      )}
      {runId && <EvidenceStrip runId={runId} />}
      {error && <div className="banner banner-danger"><div>{error}</div></div>}
      {!diff && !error && <div className="card list" aria-busy="true"><div className="skeleton" /><div className="skeleton" /></div>}
      {diff?.too_large && (
        <div className="banner banner-warning"><div><strong>This diff is too large to show</strong> ({Math.round(diff.size / 1024)} KB). The file list is below; use the terminal for details.</div></div>
      )}
      {diff && run && (
        <LooseComments title="Comments on files that aren't in this diff" editable={editable} onChanged={reloadReview}
          comments={lineComments.filter((c) => !shownPaths.has(c.path ?? ""))} />
      )}

      {diff && run && (
        <div className="changes-files">
          {diff.files.map((f, i) => {
            // numstat and the patch list files in the same order; fall back to matching by path.
            const fd = parsed.length === diff.files.length ? parsed[i]
              : parsed.find((p) => p.newPath === f.path || p.oldPath === f.path);
            return (
              <section key={f.path} className="card diff-file">
                <header className="diff-file-head">
                  <span className="mono diff-file-path">{f.path}</span>
                  {fd && fd.type !== "modify" && <span className="tag">{fd.type === "add" ? "new" : fd.type === "delete" ? "deleted" : fd.type}</span>}
                  <span className="spacer" />
                  {f.added === null ? <span className="muted mono">binary</span> : (
                    <span className="mono"><span className="add">+{f.added}</span> <span className="del">−{f.removed}</span></span>
                  )}
                </header>
                {fd && fd.hunks.length > 0 && (
                  <FileDiff runId={run.id} path={f.path} file={fd} view={view} editable={editable}
                    comments={lineComments.filter((c) => c.path === f.path)}
                    sel={sel?.path === f.path ? sel : null} setSel={setSel} onChanged={reloadReview} />
                )}
              </section>
            );
          })}
        </div>
      )}
      {run && editable && drafts > 0 && diff && (
        <div className="review-send-foot">
          <span className="muted">{drafts} draft{drafts === 1 ? "" : "s"} waiting to be sent</span>
          <button type="button" className="btn btn-primary" onClick={send} disabled={sending}>
            {sending ? "Sending…" : `Send ${drafts} comment${drafts === 1 ? "" : "s"} to the agent`}
          </button>
        </div>
      )}
    </div>
  );
}

function FileDiff({ runId, path, file, view, editable, comments, sel, setSel, onChanged }: {
  runId: string;
  path: string;
  file: FileData;
  view: View;
  editable: boolean;
  comments: ReviewComment[];
  sel: Selection | null;
  setSel: (s: Selection | null) => void;
  onChanged: () => void;
}) {
  const changes = useMemo(() => file.hunks.flatMap((h) => h.changes), [file]);
  const index = useMemo(() => {
    const byKey = new Map<string, number>();
    const byLine = new Map<string, number>();
    changes.forEach((c, i) => {
      byKey.set(getChangeKey(c), i);
      byLine.set(lineOf(c).join(":"), i);
    });
    return { byKey, byLine };
  }, [changes]);

  const pickLine = (change: ChangeData) => {
    const i = index.byKey.get(getChangeKey(change));
    if (i === undefined || !editable) return;
    if (!sel) {
      setSel({ path, anchor: i, start: i, end: i, text: "" });
    } else if (sel.start === sel.end && sel.anchor === i && !sel.text.trim()) {
      setSel(null);
    } else {
      setSel({ ...sel, start: Math.min(sel.anchor, i), end: Math.max(sel.anchor, i) });
    }
  };

  // Each comment sits under the last line it's about; ones whose lines aren't shown go above the file.
  const { threads, loose } = useMemo(() => {
    const threads = new Map<string, ReviewComment[]>();
    const loose: ReviewComment[] = [];
    for (const c of comments) {
      const i = index.byLine.get(`${c.end_side}:${c.end_line}`);
      if (i === undefined) {
        loose.push(c);
        continue;
      }
      const key = getChangeKey(changes[i]);
      threads.set(key, [...(threads.get(key) ?? []), c]);
    }
    return { threads, loose };
  }, [comments, index, changes]);

  const selected = sel ? changes.slice(sel.start, sel.end + 1).map(getChangeKey) : [];
  const selKey = sel ? getChangeKey(changes[sel.end]) : null;
  const widgets: Record<string, ReactNode> = {};
  for (const key of new Set([...threads.keys(), ...(selKey ? [selKey] : [])])) {
    const form = key === selKey && sel ? (
      <NewCommentForm runId={runId} path={path} lines={changes.slice(sel.start, sel.end + 1)} text={sel.text}
        onText={(text) => setSel({ ...sel, text })}
        onDone={() => { setSel(null); onChanged(); }} onCancel={() => setSel(null)} />
    ) : undefined;
    widgets[key] = <CommentThread comments={threads.get(key) ?? []} editable={editable} onChanged={onChanged} form={form} />;
  }

  const renderGutter = ({ change, side, renderDefault }: GutterOptions) => {
    const [own, n] = lineOf(change);
    if (!editable || side !== own) return renderDefault();
    const key = getChangeKey(change);
    const label = `${threads.has(key) ? "Comments on" : "Comment on"} ${own === "old" ? "removed " : ""}line ${n}`;
    return (
      <button type="button" className={`diff-line-btn ${threads.has(key) ? "has-comments" : ""}`}
        aria-label={label} aria-pressed={selected.includes(key)} onClick={() => pickLine(change)}>
        {n}
      </button>
    );
  };

  return (
    <div className="diff-scroll">
      <LooseComments title="Comments on lines that aren't in this diff any more" comments={loose}
        editable={editable} onChanged={onChanged} />
      <Diff viewType={view} diffType={file.type} hunks={file.hunks}
        className={`kiln-diff ${editable ? "is-commentable" : ""}`}
        selectedChanges={selected} widgets={widgets} renderGutter={renderGutter}
        codeEvents={editable ? { onClick: ({ change }) => change && coarse() && pickLine(change) } : undefined}>
        {(hunks) => hunks.map((h) => <Hunk key={h.content} hunk={h} />)}
      </Diff>
    </div>
  );
}

function NewCommentForm({ runId, path, lines, text, onText, onDone, onCancel }: {
  runId: string;
  path: string;
  lines: ChangeData[];
  text: string;
  onText: (text: string) => void;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [ss, sl] = lineOf(lines[0]);
  const [es, el] = lineOf(lines[lines.length - 1]);
  const where = { start_side: ss, start_line: sl, end_side: es, end_line: el };
  return (
    <CommentForm label={lineLabel(where)} submitLabel="Add comment" onCancel={onCancel} initial={text} onText={onText}
      hint={lines.length === 1 ? (coarse() ? "tap another line for a range" : "click another line for a range") : undefined}
      onSubmit={async (body) => {
        await reviewApi.addComment(runId, {
          path, ...where, body,
          code: lines.map((c) => `${sigil(c)}${c.content}`).join("\n"),
        });
        onDone();
      }} />
  );
}
