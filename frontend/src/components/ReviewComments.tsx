import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError } from "../lib/api";
import { ago } from "../lib/format";
import { lineLabel, reviewApi, type ReviewComment, type ReviewView } from "../lib/review";
import { useToast } from "./ui";
import "../styles/review.css";

const SAVE_KEY = /Mac|iPhone|iPad/.test(navigator.userAgent) ? "⌘↵" : "Ctrl ↵";

/** The run's review (comments, note, rounds sent), reloaded after every change. */
export function useReview(runId: string | null) {
  const [view, setView] = useState<ReviewView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const reload = useCallback(async () => {
    if (!runId) return;
    try {
      setView(await reviewApi.view(runId));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, [runId]);
  useEffect(() => {
    setView(null);
    reload();
  }, [reload]);
  const drafts = view ? view.comments.filter((c) => c.state === "draft").length + (view.note ? 1 : 0) : 0;
  return { view: view?.run_id === runId ? view : null, error, reload, drafts };
}

/** The comments under one line of the diff, and the form for a new one when it's open there. */
export function CommentThread({ comments, editable, onChanged, form }: {
  comments: ReviewComment[];
  editable: boolean;
  onChanged: () => void;
  form?: ReactNode;
}) {
  return (
    <div className="review-thread">
      {comments.map((c) => <CommentItem key={c.id} c={c} editable={editable} onChanged={onChanged} />)}
      {form}
    </div>
  );
}

function CommentItem({ c, editable, onChanged }: { c: ReviewComment; editable: boolean; onChanged: () => void }) {
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const draft = c.state === "draft";
  const remove = async () => {
    setBusy(true);
    try {
      await reviewApi.deleteComment(c.run_id, c.id);
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
      setBusy(false);
    }
  };
  if (editing) {
    return (
      <CommentForm label={lineLabel(c)} initial={c.body} submitLabel="Save"
        onCancel={() => setEditing(false)}
        onSubmit={async (body) => {
          await reviewApi.editComment(c.run_id, c.id, body);
          setEditing(false);
          onChanged();
        }} />
    );
  }
  return (
    <article className={`review-comment ${draft ? "is-draft" : "is-sent"}`}>
      <header className="review-comment-head">
        <span className="review-comment-where">{lineLabel(c)}</span>
        <span className={`review-comment-state ${draft ? "" : "is-sent"}`}>{draft ? "Draft" : "Sent"}</span>
        <span className="muted">{ago(c.created_at)}</span>
        {draft && editable && (
          <span className="review-comment-tools">
            <button type="button" className="btn btn-ghost btn-sm" onClick={() => setEditing(true)} disabled={busy}>Edit</button>
            <button type="button" className="btn btn-ghost btn-sm" onClick={remove} disabled={busy}
              aria-label={`Delete the comment on ${lineLabel(c).toLowerCase()}`}>Delete</button>
          </span>
        )}
      </header>
      <p className="review-comment-body">{c.body}</p>
    </article>
  );
}

/** A comment being written. Ctrl/⌘+Enter saves, Escape cancels. */
export function CommentForm({ label, hint, initial = "", submitLabel, onSubmit, onCancel, onText, max = 4000 }: {
  label: string;
  hint?: string;
  initial?: string;
  submitLabel: string;
  onSubmit: (body: string) => Promise<void>;
  onCancel: () => void;
  /** Told each change, so the text survives the form moving (a range grown downwards). */
  onText?: (body: string) => void;
  max?: number;
}) {
  const [body, setBody] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    ref.current?.focus({ preventScroll: true });
    ref.current?.scrollIntoView({ block: "nearest" });
  }, []);
  const submit = async () => {
    if (!body.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSubmit(body.trim());
    } catch (e) {
      setError((e as ApiError).message);
      setBusy(false);
    }
  };
  const id = useRef(`c${Math.random().toString(36).slice(2, 9)}`).current;
  return (
    <form className="review-form" onSubmit={(e) => { e.preventDefault(); submit(); }}>
      <label htmlFor={id} className="review-form-label">
        {label}
        {hint && <span className="muted"> · {hint}</span>}
      </label>
      <textarea id={id} ref={ref} className="input review-form-input" rows={3} maxLength={max} value={body}
        placeholder="What should the agent change here?"
        onChange={(e) => { setBody(e.target.value); onText?.(e.target.value); }}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); submit(); }
          if (e.key === "Escape") { e.preventDefault(); onCancel(); }
        }} />
      {error && <p className="composer-error">{error}</p>}
      <div className="review-form-foot">
        <span className="muted review-form-keys">{SAVE_KEY} to save · Esc to cancel</span>
        <button type="button" className="btn btn-sm btn-ghost" onClick={onCancel}>Cancel</button>
        <button type="submit" className="btn btn-sm btn-primary" disabled={!body.trim() || busy}>
          {busy ? "Saving…" : submitLabel}
        </button>
      </div>
    </form>
  );
}

/** Comments whose lines aren't in the diff as it's shown now (e.g. the branch was rewound). */
export function LooseComments({ title, comments, editable, onChanged }: {
  title: string;
  comments: ReviewComment[];
  editable: boolean;
  onChanged: () => void;
}) {
  if (!comments.length) return null;
  return (
    <div className="review-loose">
      <p className="review-loose-title">{title}</p>
      <CommentThread comments={comments} editable={editable} onChanged={onChanged} />
    </div>
  );
}

/** The one general note sent with the comments, and the notes sent in earlier rounds. */
export function NotePanel({ runId, view, editable, onChanged }: {
  runId: string;
  view: ReviewView;
  editable: boolean;
  onChanged: () => void;
}) {
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const note = view.note;
  const save = async (body: string) => {
    await reviewApi.setNote(runId, body);
    setOpen(false);
    onChanged();
  };
  const remove = async () => {
    try {
      await reviewApi.setNote(runId, "");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    }
  };
  if (!editable && !note && !view.notes.length) return null;
  return (
    <section className="card review-note" aria-label="General note">
      {view.notes.map((n) => (
        <article key={n.id} className="review-comment is-sent">
          <header className="review-comment-head">
            <span className="review-comment-where">General note</span>
            <span className="review-comment-state is-sent">Sent</span>
            <span className="muted">{ago(n.created_at)}</span>
          </header>
          <p className="review-comment-body">{n.body}</p>
        </article>
      ))}
      {open ? (
        <CommentForm label="General note" hint="sent with your comments" initial={note?.body ?? ""} max={view.limits.note}
          submitLabel="Save note" onSubmit={save} onCancel={() => setOpen(false)} />
      ) : note ? (
        <article className="review-comment is-draft">
          <header className="review-comment-head">
            <span className="review-comment-where">General note</span>
            <span className="review-comment-state">Draft</span>
            {editable && (
              <span className="review-comment-tools">
                <button type="button" className="btn btn-ghost btn-sm" onClick={() => setOpen(true)}>Edit</button>
                <button type="button" className="btn btn-ghost btn-sm" onClick={remove} aria-label="Delete the general note">Delete</button>
              </span>
            )}
          </header>
          <p className="review-comment-body">{note.body}</p>
        </article>
      ) : editable && (
        <button type="button" className="btn btn-sm btn-ghost review-note-add" onClick={() => setOpen(true)}>
          Add a general note
        </button>
      )}
    </section>
  );
}
