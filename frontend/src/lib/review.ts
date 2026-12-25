// Review of a finished run: comments on its diff, merge, send back, discard.
import { request, type ReviewState, type Run } from "./api";

export type Side = "old" | "new";

export interface ReviewComment {
  id: string;
  run_id: string;
  kind: "line" | "note";
  path: string | null;
  start_side: Side | null;
  start_line: number | null;
  end_side: Side | null;
  end_line: number | null;
  /** The diff lines it's about, as shown when it was written (+ added, - removed). */
  code: string | null;
  body: string;
  state: "draft" | "sent";
  /** The round of comments it went out with. */
  send_id: string | null;
  created_at: number;
  updated_at: number;
}

export interface ReviewSend {
  id: string;
  /** The run that took the comments; null while it waits in the queue. */
  continuation: string | null;
  task_id: string | null;
  queued: boolean;
  comments: number;
  created_at: number;
}

export interface ReviewView {
  run_id: string;
  review: ReviewState | null;
  reviewed_at: number | null;
  comments: ReviewComment[];
  /** General notes that went out with earlier rounds. */
  notes: ReviewComment[];
  /** The draft general note. */
  note: ReviewComment | null;
  sends: ReviewSend[];
  merge: { mode: "local" | "github"; base: string | null; method: MergeMethod };
  limits: { comment: number; note: number; drafts: number };
}

export type MergeMethod = "squash" | "merge" | "rebase";

export interface NewComment {
  path: string;
  start_side: Side;
  start_line: number;
  end_side: Side;
  end_line: number;
  code: string;
  body: string;
}

const base = (runId: string) => `/runs/${encodeURIComponent(runId)}/review`;

export const reviewApi = {
  view: (runId: string) => request<ReviewView>("GET", base(runId)),
  addComment: (runId: string, c: NewComment) => request<ReviewComment>("POST", `${base(runId)}/comments`, c),
  editComment: (runId: string, id: string, body: string) =>
    request<ReviewComment>("PATCH", `${base(runId)}/comments/${encodeURIComponent(id)}`, { body }),
  deleteComment: (runId: string, id: string) =>
    request<void>("DELETE", `${base(runId)}/comments/${encodeURIComponent(id)}`),
  setNote: (runId: string, body: string) => request<{ note: ReviewComment | null }>("PUT", `${base(runId)}/note`, { body }),
  send: (runId: string) => request<{ run: Run; started: Run | null; queued: boolean }>("POST", `${base(runId)}/send`),
  merge: (runId: string, method?: MergeMethod) =>
    request<{ run: Run; message: string; carried: string[] }>("POST", `${base(runId)}/merge`, method ? { method } : {}),
  discard: (runId: string, closePr: boolean) =>
    request<{ run: Run; message: string }>("POST", `${base(runId)}/discard`, { close_pr: closePr }),
  reopen: (runId: string) => request<{ run: Run }>("POST", `${base(runId)}/reopen`),
};

export const REVIEW_LABEL: Record<ReviewState, string> = {
  ready: "Ready for review",
  changes: "Changes requested",
  merged: "Merged",
  discarded: "Discarded",
  pick: "Choose an attempt",
};

/** A finished run whose work can be reviewed: it left commits on a branch that still exists.
 * An attempt is picked in its group instead, and the group's run is reviewed. */
export function reviewable(run: Run): boolean {
  return !["queued", "running"].includes(run.state) && run.role !== "builder" && run.role !== "attempt"
    && !!run.commit_sha
    && !!run.branch && !run.tidied_at;
}

/** Where a comment points, in words. */
export function lineLabel(c: Pick<ReviewComment, "start_side" | "start_line" | "end_side" | "end_line">): string {
  const { start_side: ss, start_line: sl, end_side: es, end_line: el } = c;
  if (ss === es) {
    const old = ss === "old" ? " (removed)" : "";
    return sl === el ? `Line ${sl}${old}` : `Lines ${sl}–${el}${old}`;
  }
  return `Old line ${sl} to new line ${el}`;
}
