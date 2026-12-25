import { useCallback, useEffect, useState, type ReactNode } from "react";
import type { Run } from "../lib/api";
import { ago } from "../lib/format";
import { githubFollow, issueOf, type IssueStatus, type PullRequestStatus as PrStatus, type RunGitHub } from "../lib/github_follow";
import { Icon, useToast } from "./ui";
import "../styles/github_follow.css";

const PR_STATE: Record<NonNullable<PrStatus["state"]>, { label: string; tone: string }> = {
  open: { label: "Open", tone: "info" },
  merged: { label: "Merged", tone: "merged" },
  closed: { label: "Closed without merging", tone: "idle" },
};

const CHECKS: Record<NonNullable<PrStatus["checks"]>, { label: string; tone: string }> = {
  passing: { label: "Checks pass", tone: "ok" },
  failing: { label: "Checks fail", tone: "bad" },
  pending: { label: "Checks running", tone: "wait" },
  none: { label: "No checks", tone: "idle" },
};

const ISSUE_STATE: Partial<Record<NonNullable<IssueStatus["state"]>, string>> = {
  queued: "Kiln has it",
  finishing: "Opening a pull request…",
  pr: "Pull request opened",
  failed: "No pull request",
  removed: "Taken out of the queue",
};

const PR_PATH = "M4.5 5.5v5M4.5 5.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM4.5 13.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM11.5 13.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM11.5 10.5V6a2 2 0 0 0-2-2H7.5M9 2.5L7.5 4 9 5.5";
const ISSUE_PATH = "M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12zM8 9a1 1 0 1 0 0-2 1 1 0 0 0 0 2z";

function GitIcon({ d }: { d: string }) {
  return (
    <svg className="gh-icon" width={14} height={14} viewBox="0 0 16 16" fill="none" aria-hidden
      stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
      <path d={d} />
    </svg>
  );
}

/** Whether a run's panel has a GitHub line: it has (or fixes) a pull request, or came from an issue. */
export const hasGitHubLine = (run: Run) =>
  !!run.pr_url || !!run.source?.startsWith("pr:") || !!issueOf(run.source);

/** The pull request a run opened (or fixes) and the issue it came from, on the run panel. */
export function PullRequestStatus({ run, onOpen }: { run: Run; onOpen?: (runId: string) => void }) {
  const toast = useToast();
  const [data, setData] = useState<RunGitHub | null>(null);
  const [checking, setChecking] = useState(false);
  const [allowing, setAllowing] = useState(false);
  const shown = hasGitHubLine(run);

  const load = useCallback(async () => {
    try {
      setData(await githubFollow.run(run.id));
    } catch {
      /* transient; the next poll tries again */
    }
  }, [run.id]);

  useEffect(() => {
    if (!shown) return;
    load();
    const t = setInterval(() => document.visibilityState === "visible" && load(), 30_000);
    return () => clearInterval(t);
  }, [shown, load, run.state, run.pr_url]);

  if (!shown) return null;
  const pr = data?.pr ?? null;
  const issue = data?.issue ?? null;
  const fallbackIssue = issueOf(run.source);

  const checkNow = async () => {
    setChecking(true);
    try {
      setData(await githubFollow.checkNow(run.id));
    } catch (e) {
      toast("error", (e as Error).message);
      load();
    } finally {
      setChecking(false);
    }
  };
  const allowMore = async () => {
    setAllowing(true);
    try {
      setData(await githubFollow.allowFixes(run.id));
      toast("success", "Kiln may queue fixes for this pull request again");
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setAllowing(false);
    }
  };

  const runLink = (id: string) => onOpen && id !== run.id
    ? <button type="button" className="link-button mono" onClick={() => onOpen(id)}>{id.slice(0, 6)}</button>
    : <span className="mono">{id.slice(0, 6)}</span>;

  return (
    <div className="gh-lines">
      {(issue || fallbackIssue) && (
        <div className="gh-line" role="group" aria-label="GitHub issue">
          <GitIcon d={ISSUE_PATH} />
          <span className="gh-line-main">
            From issue{" "}
            <a href={(issue ?? fallbackIssue)!.url} target="_blank" rel="noreferrer" className="gh-link">
              {(issue ?? fallbackIssue)!.repo}#{(issue ?? fallbackIssue)!.number}
              <Icon name="external" size={12} />
            </a>
            {issue?.title && <span className="gh-title" title={issue.title}>{issue.title}</span>}
          </span>
          {issue?.state && ISSUE_STATE[issue.state] && (
            <span className={`gh-chip gh-${issue.state === "failed" ? "bad" : issue.state === "pr" ? "ok" : "idle"}`}>
              {ISSUE_STATE[issue.state]}
            </span>
          )}
        </div>
      )}
      {issue?.state === "failed" && issue.note && <p className="gh-note">{issue.note}</p>}
      {pr && <PrLine pr={pr} runLink={runLink} checking={checking} onCheck={checkNow} />}
      {pr && run.push_to && (
        <p className="gh-note">
          This run fixes the pull request of run {runLink(pr.run)}: its commits go onto{" "}
          <span className="mono">{run.push_to}</span>.
        </p>
      )}
      {pr && <PrNotes pr={pr} allowing={allowing} onAllow={allowMore} />}
      {!pr && run.pr_url && data && (
        <p className="gh-note">This pull request isn't in the sandbox's repository, so Kiln doesn't follow it.</p>
      )}
    </div>
  );
}

function PrLine({ pr, runLink, checking, onCheck }: {
  pr: PrStatus;
  runLink: (id: string) => ReactNode;
  checking: boolean;
  onCheck: () => void;
}) {
  const state = pr.state ? PR_STATE[pr.state] : null;
  const checks = pr.state === "open" && pr.checks ? CHECKS[pr.checks] : null;
  return (
    <div className="gh-line" role="group" aria-label="Pull request">
      <GitIcon d={PR_PATH} />
      <span className="gh-line-main">
        <a href={pr.url} target="_blank" rel="noreferrer" className="gh-link">
          Pull request{pr.number ? ` #${pr.number}` : ""}
          <Icon name="external" size={12} />
        </a>
      </span>
      <span className="gh-chips">
        {state ? <span className={`gh-chip gh-${state.tone}`}>{state.label}</span>
          : <span className="gh-chip gh-idle">Not checked yet</span>}
        {checks && <span className={`gh-chip gh-${checks.tone}`}>{checks.label}</span>}
        {pr.fix?.state === "waiting" && <span className="gh-chip gh-wait">Fix queued</span>}
        {pr.fix && pr.fix.run && <span className="gh-chip gh-wait">Fix {pr.fix.state} in run {runLink(pr.fix.run)}</span>}
        {!pr.fix && pr.fixed_in && <span className="gh-chip gh-ok">Fixed in run {runLink(pr.fixed_in)}</span>}
        {pr.gave_up && <span className="gh-chip gh-bad">Gave up after {pr.fixes} fix{pr.fixes === 1 ? "" : "es"}</span>}
      </span>
      <button type="button" className="btn btn-sm gh-check" onClick={onCheck} disabled={checking}
        title="Read the pull request's state, checks and reviews from GitHub now">
        <Icon name="refresh" size={14} /> {checking ? "Checking…" : "Check now"}
      </button>
    </div>
  );
}

function PrNotes({ pr, allowing, onAllow }: { pr: PrStatus; allowing: boolean; onAllow: () => void }) {
  const open = pr.state === "open" || pr.state === null;
  return (
    <>
      {pr.error && <div className="banner banner-danger gh-banner" role="status"><div>{pr.error}</div></div>}
      {open && pr.gave_up && (
        <div className="banner banner-warning gh-banner">
          <div>
            Kiln queued {pr.fixes} fix{pr.fixes === 1 ? "" : "es"} for this pull request, the most it does by itself, and
            it still has failing checks or new review comments. Look at it on GitHub, or let Kiln try again.
          </div>
          <button type="button" className="btn btn-sm" onClick={onAllow} disabled={allowing}>
            {allowing ? "Allowing…" : "Allow more fixes"}
          </button>
        </div>
      )}
      {open && pr.outside && (
        <p className="gh-note">
          The pull request has commits that weren't made in Kiln, so Kiln doesn't push fixes to it; it never
          force-pushes.
        </p>
      )}
      {open && !pr.following && (
        <p className="gh-note">This sandbox doesn't follow its pull requests (Settings). Check now still reads them.</p>
      )}
      {pr.checked_at && <p className="gh-note">Checked {ago(pr.checked_at)}.</p>}
    </>
  );
}

/** A run's or queued task's issue: text in the run list (each row is a button), a link in the queue. */
export function IssueRef({ item, link = false }: { item: { id: string; source?: string | null }; link?: boolean }) {
  const issue = issueOf(item.source);
  if (!issue) return null;
  if (!link) return <> · issue #{issue.number}</>;
  return (
    <a href={issue.url} target="_blank" rel="noreferrer" className="gh-link gh-queue-issue"
      aria-label={`Issue ${issue.repo}#${issue.number} on GitHub`} title={`${issue.repo}#${issue.number} on GitHub`}>
      #{issue.number}<Icon name="external" size={12} />
    </a>
  );
}
