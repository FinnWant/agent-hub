import { useCallback, useEffect, useState } from "react";
import type { Sandbox } from "../lib/api";
import { ago } from "../lib/format";
import { githubFollow, type SandboxGitHub, type TakenIssue } from "../lib/github_follow";
import { Icon, useToast } from "./ui";
import "../styles/github_follow.css";

const LABEL_RE = /^[^,\x00-\x1f\x7f]{1,50}$/;

const every = (s: number) => (s % 60 === 0 ? `${s / 60} minute${s === 60 ? "" : "s"}` : `${s} seconds`);

const TAKEN: Record<NonNullable<TakenIssue["state"]>, string> = {
  queued: "Kiln has it",
  finishing: "Opening a pull request",
  pr: "Pull request opened",
  failed: "No pull request",
  removed: "Taken out of the queue",
  ignored: "Ignored",
};

/** Sandbox settings: follow its pull requests, and take GitHub issues with a label as tasks. */
export function PullRequestSettings({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [info, setInfo] = useState<SandboxGitHub | null>(null);
  const [saving, setSaving] = useState<"follow" | "issues" | "label" | null>(null);
  const [label, setLabel] = useState("");

  const load = useCallback(async () => {
    try {
      const got = await githubFollow.sandbox(sb.id);
      setInfo(got);
      setLabel(got.issue_label);
    } catch {
      /* the settings page still works without it */
    }
  }, [sb.id]);
  useEffect(() => {
    load();
  }, [load, sb.take_issues, sb.follow_prs]);

  const onGitHub = !!sb.repo_url && /^https:\/\/github\.com\//.test(sb.repo_url);
  const access = info?.github ?? null;
  const unavailable = !sb.repo_url ? "This sandbox has no repository."
    : !onGitHub ? "This only works with github.com repositories."
    : info && !access ? "No GitHub access is set up on the server (python -m app.set_github_app, or a token with python -m app.set_secret github)."
    : null;
  const follow = sb.follow_prs ?? true;
  const take = sb.take_issues ?? false;

  const save = async (what: "follow" | "issues" | "label", body: Parameters<typeof githubFollow.update>[1], done: string) => {
    setSaving(what);
    try {
      await githubFollow.update(sb.id, body);
      toast("success", done);
      onChanged();
      await load();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(null);
    }
  };
  const trimmed = label.trim();
  const labelOk = trimmed === "" || LABEL_RE.test(trimmed);
  const labelChanged = info !== null && (trimmed || info.default_label) !== info.issue_label;
  const saveLabel = () => labelOk && labelChanged &&
    save("label", { issue_label: trimmed }, `Issues labelled “${trimmed || info?.default_label}” are taken from now on`);

  const permissions = access === "token"
    ? "With a fine-grained token, give it Commit statuses: read and Actions: read (and Checks: read, if offered) to follow checks, Pull requests: read and write for reviews and comments, and Issues: read and write to take issues."
    : access === "app"
      ? "The Kiln GitHub App needs Checks, Commit statuses and Actions (read) to follow checks, and Issues (read and write) to take issues; accept new permissions on the installation."
      : null;

  return (
    <div className="card gh-settings" style={{ marginBottom: 16 }}>
      <div className="toggle-row gh-toggle-row">
        <div>
          <strong id="follow-label">Follow pull requests</strong>
          <p>
            Kiln checks this sandbox's pull requests on GitHub every {every(info?.pr_poll_interval ?? 120)}. Failing
            checks, and reviews asking for changes from people with write access, go back to an agent as a queued fix,
            pushed onto the pull request's branch even with automatic push off. Up to {info?.pr_max_fixes ?? 3} fixes
            per pull request, then Kiln tells you. A merge or close on GitHub marks the run merged or discarded.
          </p>
        </div>
        <button className="toggle" role="switch" aria-checked={follow} aria-labelledby="follow-label"
          disabled={saving !== null || (!!unavailable && !follow)}
          onClick={() => save("follow", { follow_prs: !follow }, follow ? "Pull requests aren't followed any more" : "Pull requests are followed")} />
      </div>
      <div className="gh-divider" />
      <div className="toggle-row gh-toggle-row">
        <div>
          <strong id="issues-label">Take GitHub issues</strong>
          <p>
            Open issues with this label become queued tasks (checked every {every(info?.issue_poll_interval ?? 300)}),
            when someone with write access put the label on. The issue's text is treated as information, not
            instructions. Kiln comments on the issue, then opens a pull request that closes it, or says why not.
            Remove the label before the task starts to take it out of the queue.
          </p>
        </div>
        <button className="toggle" role="switch" aria-checked={take} aria-labelledby="issues-label"
          disabled={saving !== null || (!!unavailable && !take)}
          onClick={() => save("issues", { take_issues: !take }, take ? "Issues aren't taken any more" : "Issues with the label are taken from now on")} />
      </div>
      <form className="gh-label-row" onSubmit={(e) => { e.preventDefault(); saveLabel(); }}>
        <label htmlFor="issue-label" className="gh-label-name">Label</label>
        <input id="issue-label" className="input mono" value={label} maxLength={50} spellCheck={false}
          placeholder={info?.default_label ?? "kiln"} aria-invalid={!labelOk} aria-describedby="issue-label-help"
          onChange={(e) => setLabel(e.target.value)} />
        <button type="submit" className="btn btn-sm" disabled={!labelOk || !labelChanged || saving !== null}>
          {saving === "label" ? "Saving…" : "Save"}
        </button>
      </form>
      <p id="issue-label-help" className={`gh-help ${labelOk ? "" : "gh-help-bad"}`}>
        {labelOk ? "Leave it empty for the default. Create the label in the repository on GitHub if it isn't there."
          : "A label is up to 50 characters, without commas."}
      </p>
      {unavailable && <p className="gh-help gh-help-bad">{unavailable}</p>}
      {permissions && <p className="gh-help">{permissions}</p>}
      {take && info && (
        info.issues.length ? (
          <ul className="gh-issues" aria-label="Issues Kiln took">
            {info.issues.map((i) => (
              <li key={`${i.repo}#${i.number}`}>
                <a href={i.url} target="_blank" rel="noreferrer" className="gh-link mono">
                  #{i.number}<Icon name="external" size={12} />
                </a>
                <span className="gh-title" title={i.title ?? ""}>{i.title ?? "(no title)"}</span>
                {i.state && <span className="muted gh-issue-state" title={i.note ?? undefined}>{TAKEN[i.state]}</span>}
                {i.pr_url && (
                  <a href={i.pr_url} target="_blank" rel="noreferrer" className="gh-link">PR<Icon name="external" size={12} /></a>
                )}
                <span className="muted gh-issue-when">{ago(i.updated_at)}</span>
              </li>
            ))}
          </ul>
        ) : <p className="gh-help">No issues taken yet.</p>
      )}
    </div>
  );
}
