import { useEffect, useState } from "react";
import { api, ApiError, type ReviewState, type Run } from "../lib/api";
import { ago } from "../lib/format";
import { navigate } from "../lib/router";
import { REVIEW_LABEL, reviewApi, reviewable, type MergeMethod, type ReviewView } from "../lib/review";
import { Dialog, Icon, useToast } from "./ui";
import "../styles/review.css";

const errorText = (e: unknown) => {
  const err = e as ApiError;
  return err.reasons?.length ? `${err.message} ${err.reasons.join(" ")}` : err.message;
};

/** A run's review state as a small label (the run list, the Changes picker). */
export function ReviewTag({ review }: { review?: ReviewState | null }) {
  if (!review) return null;
  return <span className={`review-tag review-tag-${review}`}>{REVIEW_LABEL[review]}</span>;
}

const prNumber = (url: string | null) => url?.match(/\/pull\/(\d+)/)?.[1] ?? null;
const changesUrl = (run: Run) => `/sandboxes/${run.sandbox_id}/changes?run=${run.id}`;
const runUrl = (run: Run, id = run.id) => `/sandboxes/${run.sandbox_id}/runs?run=${id}`;

/**
 * What the owner can do with a finished run's work: merge it, send it back with comments, or
 * discard it. On the Runs tab "Request changes" opens the diff, where comments are written; on
 * the Changes tab the draft comments are sent from here.
 */
export function ReviewBar({ run, where, onChange, drafts = 0, onSend, sending = false, view, canPr = false }: {
  run: Run;
  where: "runs" | "changes";
  onChange: (run: Run) => void;
  /** Draft comments and note waiting to be sent (Changes tab). */
  drafts?: number;
  onSend?: () => void;
  sending?: boolean;
  /** The review as the Changes tab loaded it; fetched here when needed otherwise. */
  view?: ReviewView | null;
  /** Show Open PR (a sandbox with a GitHub repository and GitHub access set up). */
  canPr?: boolean;
}) {
  const toast = useToast();
  const [dialog, setDialog] = useState<"merge" | "discard" | null>(null);
  const [busy, setBusy] = useState(false);
  const [own, setOwn] = useState<ReviewView | null>(null);
  const review = run.review ?? null;
  const v = view ?? own;

  // "Changes requested" links to the run that took the comments: that's in the review's sends.
  useEffect(() => {
    if (view !== undefined || review !== "changes") return;
    let live = true;
    reviewApi.view(run.id).then((r) => live && setOwn(r)).catch(() => {});
    return () => { live = false; };
  }, [run.id, review, view]);

  if (run.role === "attempt") {
    return where === "changes" && run.group_id ? (
      <section className="review-bar review-bar-pick" aria-label="Review">
        <p className="review-bar-text">
          Attempt {run.attempt} of several at this task. You pick one in the group's run, and that run is reviewed and merged.
        </p>
        <a className="btn btn-sm" href={runUrl(run, run.group_id)}>Open the group's run</a>
      </section>
    ) : null;
  }
  if (!reviewable(run) && review !== "pick") return null;

  const openPr = async () => {
    setBusy(true);
    try {
      onChange(await api.openPr(run.id));
      toast("success", "Pull request opened");
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setBusy(false);
    }
  };
  const reopen = async () => {
    setBusy(true);
    try {
      onChange((await reviewApi.reopen(run.id)).run);
      toast("success", "Back for review");
    } catch (e) {
      toast("error", errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const prLink = run.pr_url && (
    <a className="btn btn-sm btn-ghost" href={run.pr_url} target="_blank" rel="noreferrer">
      Pull request #{prNumber(run.pr_url)} <Icon name="external" size={14} />
    </a>
  );

  if (review === "pick") {
    return (
      <section className="review-bar review-bar-pick" aria-label="Review">
        <ReviewTag review="pick" />
        <p className="review-bar-text">This task ran as several attempts. Pick the one to keep.</p>
        {where === "changes" && <a className="btn btn-sm" href={runUrl(run)}>Choose an attempt</a>}
      </section>
    );
  }
  if (review === "merged") {
    return (
      <section className="review-bar review-bar-done" aria-label="Review">
        <ReviewTag review="merged" />
        <p className="review-bar-text">
          Its work is in <span className="mono">{run.base_branch}</span>
          {run.reviewed_at ? ` · ${ago(run.reviewed_at)}` : ""}.
        </p>
        <span className="review-bar-actions">{prLink}</span>
      </section>
    );
  }
  if (review === "discarded") {
    return (
      <section className="review-bar review-bar-done" aria-label="Review">
        <ReviewTag review="discarded" />
        <p className="review-bar-text">
          New runs don't build on it. Tidy up can remove its branch.
        </p>
        <span className="review-bar-actions">
          {prLink}
          <button type="button" className="btn btn-sm btn-ghost" onClick={reopen} disabled={busy}>Reopen</button>
        </span>
      </section>
    );
  }

  const ready = review === "ready" || (review === null && run.state === "succeeded");
  const sendFirst = where === "changes" && drafts > 0;
  const latest = v?.sends.length ? v.sends[v.sends.length - 1] : null;

  const mergeBtn = (
    <button type="button" className={`btn btn-sm ${ready && !sendFirst ? "btn-primary" : ""}`}
      onClick={() => setDialog("merge")} disabled={busy}>
      <Icon name="check" size={14} /> Merge
    </button>
  );
  const sendBtn = where === "changes" && onSend && drafts > 0 && (
    <button type="button" className={`btn btn-sm ${sendFirst ? "btn-primary" : ""}`} onClick={onSend}
      disabled={sending}>
      {sending ? "Sending…" : `Send ${drafts} comment${drafts === 1 ? "" : "s"} to the agent`}
    </button>
  );

  return (
    <section className={`review-bar ${ready ? "review-bar-ready" : ""}`} aria-label="Review">
      {review ? <ReviewTag review={review} /> : <span className="review-tag">Not reviewed</span>}
      <p className="review-bar-text">
        {review === "changes" ? (
          latest?.continuation ? (
            <>Sent back with comments; <a href={runUrl(run, latest.continuation)}>run {latest.continuation.slice(0, 6)}</a> took them.</>
          ) : latest?.queued ? "Sent back with comments; the run that takes them waits in the queue." : "Sent back with comments."
        ) : ready ? (
          where === "changes"
            ? (drafts ? "Send your comments to the agent, or merge as it is." : "Merge it, or pick a line in the diff to comment on it.")
            : "The agent finished. Look at the diff, then merge it or send it back."
        ) : "This run didn't finish cleanly, but it left commits you can review."}
      </p>
      <span className="review-bar-actions">
        {sendFirst ? <>{sendBtn}{mergeBtn}</> : <>{mergeBtn}{sendBtn}</>}
        {where === "runs" && (
          <button type="button" className="btn btn-sm" onClick={() => navigate(changesUrl(run))}
            title="Comment on lines of the diff, then send the comments to the agent">
            Request changes
          </button>
        )}
        {where === "changes" && prLink}
        {where === "changes" && canPr && !run.pr_url && (
          <button type="button" className="btn btn-sm" onClick={openPr} disabled={busy}
            title={`Push ${run.branch} if needed and open a pull request into ${run.base_branch}`}>
            Open PR
          </button>
        )}
        <button type="button" className="btn btn-sm btn-ghost review-discard" onClick={() => setDialog("discard")} disabled={busy}>
          Discard
        </button>
      </span>
      {dialog === "merge" && (
        <MergeDialog run={run} drafts={drafts} view={v} onClose={() => setDialog(null)}
          onDone={(r, msg) => { onChange(r); toast("success", msg); setDialog(null); }} />
      )}
      {dialog === "discard" && (
        <DiscardDialog run={run} onClose={() => setDialog(null)}
          onDone={(r, msg) => { onChange(r); toast("success", msg); setDialog(null); }} />
      )}
    </section>
  );
}

const METHODS: { id: MergeMethod; label: string; detail: string }[] = [
  { id: "squash", label: "Squash", detail: "One commit on the base branch with all the run's changes." },
  { id: "merge", label: "Merge commit", detail: "Keeps the run's commits and adds a merge commit." },
  { id: "rebase", label: "Rebase", detail: "Replays the run's commits on top of the base branch." },
];

function MergeDialog({ run, drafts, view, onClose, onDone }: {
  run: Run;
  drafts: number;
  view: ReviewView | null;
  onClose: () => void;
  onDone: (run: Run, message: string) => void;
}) {
  const [v, setV] = useState<ReviewView | null>(view);
  const [method, setMethod] = useState<MergeMethod | null>(view?.merge.method ?? null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (view) return;
    reviewApi.view(run.id).then((r) => { setV(r); setMethod(r.merge.method); }, (e) => setError(errorText(e)));
  }, [run.id, view]);

  const github = v?.merge.mode === "github";
  const base = run.base_branch ?? "the base branch";
  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await reviewApi.merge(run.id, github && method ? method : undefined);
      onDone(out.run, out.carried.length
        ? `${out.message}, with the ${out.carried.length} earlier run${out.carried.length === 1 ? "" : "s"} it builds on`
        : out.message);
    } catch (e) {
      setError(errorText(e));
      setBusy(false);
    }
  };

  return (
    <Dialog title={github ? "Merge on GitHub?" : `Merge into ${base}?`} labelledBy="merge-title" onClose={onClose}
      description={!v ? undefined : github ? (
        <>Kiln {run.pr_url ? `merges pull request #${prNumber(run.pr_url)}` : `pushes ${run.branch}, opens a pull request`}{" "}
          {run.pr_url ? "" : "and merges it "}into <span className="mono">{base}</span> on GitHub, then updates the
          sandbox's copy. Branch protection applies: if GitHub wants reviews or checks first, Kiln tells you and changes nothing.</>
      ) : (
        <>Kiln merges <span className="mono">{run.branch}</span> into <span className="mono">{base}</span> inside
          /workspace: a fast-forward if {base} hasn't moved, else a merge commit. /workspace is left on {base}.</>
      )}
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button type="button" className="btn btn-primary" onClick={go} disabled={busy || !v}>
            {busy ? "Merging…" : "Merge"}
          </button>
        </>
      }>
      {!v && !error && <p className="muted">Looking…</p>}
      {github && method && (
        <fieldset className="review-methods">
          <legend>How</legend>
          {METHODS.map((m) => (
            <label key={m.id} className="review-method">
              <input type="radio" name="merge-method" value={m.id} checked={method === m.id} onChange={() => setMethod(m.id)} />
              <span><strong>{m.label}</strong> <span className="muted">{m.detail}</span></span>
            </label>
          ))}
        </fieldset>
      )}
      {drafts > 0 && (
        <p className="composer-note">
          You have {drafts} unsent comment{drafts === 1 ? "" : "s"}. They stay as drafts and the agent doesn't see them.
        </p>
      )}
      {run.verify === "failed" && <p className="composer-note">This run's checks fail.</p>}
      {error && <div className="banner banner-danger review-error" role="alert"><div>{error}</div></div>}
    </Dialog>
  );
}

function DiscardDialog({ run, onClose, onDone }: {
  run: Run;
  onClose: () => void;
  onDone: (run: Run, message: string) => void;
}) {
  const [closePr, setClosePr] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const openPr = !!run.pr_url && run.pr_state !== "closed" && run.pr_state !== "merged";
  const go = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await reviewApi.discard(run.id, openPr && closePr);
      onDone(out.run, out.message);
    } catch (e) {
      setError(errorText(e));
      setBusy(false);
    }
  };
  return (
    <Dialog title="Discard this run's work?" labelledBy="discard-title" onClose={onClose}
      description={<>New runs won't build on it, and Tidy up can then remove <span className="mono">{run.branch}</span>.
        Until it does, you can reopen the run.</>}
      footer={
        <>
          <button type="button" className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button type="button" className="btn btn-danger-solid" onClick={go} disabled={busy}>
            {busy ? "Discarding…" : closePr && openPr ? "Discard and close" : "Discard"}
          </button>
        </>
      }>
      {openPr && (
        <label className="composer-check review-close-pr">
          <input type="checkbox" checked={closePr} onChange={(e) => setClosePr(e.target.checked)} />
          Also close pull request #{prNumber(run.pr_url)} on GitHub
        </label>
      )}
      {error && <div className="banner banner-danger review-error" role="alert"><div>{error}</div></div>}
    </Dialog>
  );
}
