// Following pull requests and taking GitHub issues: the run panel's status line and the sandbox setting.
import { request, type Sandbox } from "./api";

export type ChecksState = "passing" | "failing" | "pending" | "none";

export interface PullRequestStatus {
  url: string;
  number: number | null;
  /** The run that opened it (a fix run's panel shows its pull request too). */
  run: string;
  state: "open" | "merged" | "closed" | null;
  checked_at: number | null;
  checks: ChecksState | null;
  head_sha: string | null;
  /** Its head has commits that aren't from Kiln's runs, so Kiln doesn't push fixes to it. */
  outside: boolean;
  /** A fix waiting in the queue, or its run. */
  fix: { state: "waiting" | "queued" | "running"; run: string | null } | null;
  fixed_in: string | null;
  fixes: number;
  max_fixes: number;
  gave_up: boolean;
  error: string | null;
  /** The sandbox follows its pull requests (Settings). */
  following: boolean;
}

export interface IssueStatus {
  repo: string;
  number: number;
  url: string;
  title: string | null;
  state: "queued" | "finishing" | "pr" | "failed" | "removed" | "ignored" | null;
  pr_url: string | null;
  note: string | null;
  label: string;
}

export interface RunGitHub {
  pr: PullRequestStatus | null;
  issue: IssueStatus | null;
}

export interface TakenIssue {
  repo: string;
  number: number;
  title: string | null;
  state: IssueStatus["state"];
  pr_url: string | null;
  note: string | null;
  updated_at: number;
  url: string;
}

export interface SandboxGitHub {
  issue_label: string;
  default_label: string;
  follow_prs: boolean;
  take_issues: boolean;
  github: "app" | "token" | null;
  pr_max_fixes: number;
  /** Seconds between looks at pull requests and at issues. */
  pr_poll_interval: number;
  issue_poll_interval: number;
  issues: TakenIssue[];
}

const run = (id: string) => `/runs/${encodeURIComponent(id)}/github`;

export const githubFollow = {
  run: (id: string) => request<RunGitHub>("GET", run(id)),
  checkNow: (id: string) => request<RunGitHub>("POST", `${run(id)}/check`),
  allowFixes: (id: string) => request<RunGitHub>("POST", `${run(id)}/allow-fixes`),
  sandbox: (id: string) => request<SandboxGitHub>("GET", `/sandboxes/${encodeURIComponent(id)}/github`),
  update: (id: string, body: { follow_prs?: boolean; take_issues?: boolean; issue_label?: string }) =>
    request<Sandbox>("PATCH", `/sandboxes/${encodeURIComponent(id)}`, body),
};

/** "issue:owner/repo#12" -> the issue, for the run list and the queue. */
export function issueOf(source: string | null | undefined): { repo: string; number: number; url: string } | null {
  const m = /^issue:([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)#([0-9]{1,9})$/.exec(source ?? "");
  return m ? { repo: m[1], number: Number(m[2]), url: `https://github.com/${m[1]}/issues/${m[2]}` } : null;
}
