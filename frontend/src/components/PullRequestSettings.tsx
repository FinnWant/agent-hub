import { useCallback, useEffect, useState } from "react";
import type { Sandbox } from "../lib/api";
import { ago } from "../lib/format";
import { githubFollow, type SandboxGitHub, type TakenIssue } from "../lib/github_follow";
import { Icon } from "./ui";
import { SaveState, Setting, useAutoSave, useInstantSave } from "./SettingParts";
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
  const [info, setInfo] = useState<SandboxGitHub | null>(null);
  const [label, setLabel] = useState("");
  const followSave = useInstantSave();
  const issuesSave = useInstantSave();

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
    : info && !access ? "No GitHub access is set up on the server."
    : null;
  const follow = sb.follow_prs ?? true;
  const take = sb.take_issues ?? false;

  const update = async (body: Parameters<typeof githubFollow.update>[1]) => {
    await githubFollow.update(sb.id, body);
    onChanged();
    await load();
  };
  const trimmed = label.trim();
  const labelOk = trimmed === "" || LABEL_RE.test(trimmed);
  const labelSave = useAutoSave(trimmed || info?.default_label || "", info?.issue_label ?? "", async () => {
    await update({ issue_label: trimmed });
  }, { valid: labelOk && info !== null });

  const permissions = access === "token"
    ? "With a fine-grained token, give it Commit statuses: read and Actions: read (and Checks: read, if offered) to follow checks, Pull requests: read and write for reviews and comments, and Issues: read and write to take issues."
    : access === "app"
      ? "The Kiln GitHub App needs Checks, Commit statuses and Actions (read) to follow checks, and Issues (read and write) to take issues; accept new permissions on the installation."
      : "Set up access with python -m app.set_github_app, or a token with python -m app.set_secret github.";

  return (
    <>
      <Setting label="Follow pull requests" htmlFor="follow-toggle"
        line={unavailable ?? "Failing checks and requested changes go back to an agent as a fix."}
        info={<>
          Kiln checks this sandbox's pull requests on GitHub every {every(info?.pr_poll_interval ?? 120)}. Failing
          checks, and reviews asking for changes from people with write access, go back to an agent as a queued fix,
          pushed onto the pull request's branch even with automatic push off. Up to {info?.pr_max_fixes ?? 3} fixes per
          pull request, then Kiln tells you. A merge or close on GitHub marks the run merged or discarded. {permissions}
        </>}
        control={
          <button id="follow-toggle" className="toggle" role="switch" aria-checked={follow} aria-label="Follow pull requests"
            disabled={followSave.busy || (!!unavailable && !follow)}
            onClick={() => followSave.run(() => update({ follow_prs: !follow }))} />
        }
        state={<SaveState status={followSave.status} error={followSave.error} />} />
      <Setting label="Take GitHub issues" htmlFor="issues-toggle"
        line={unavailable ?? "Open issues with the label become queued tasks, each ending in a pull request."}
        info={<>
          Checked every {every(info?.issue_poll_interval ?? 300)}, and only when someone with write access put the label
          on. The issue's text is treated as information, not instructions. Kiln comments on the issue, then opens a pull
          request that closes it, or says why not. Remove the label before the task starts to take it out of the queue.
          Create the label in the repository on GitHub if it isn't there.
        </>}
        control={
          <button id="issues-toggle" className="toggle" role="switch" aria-checked={take} aria-label="Take GitHub issues"
            disabled={issuesSave.busy || (!!unavailable && !take)}
            onClick={() => issuesSave.run(() => update({ take_issues: !take }))} />
        }
        state={<SaveState status={issuesSave.status} error={issuesSave.error} />}>
        <div className="setting-row">
          <label htmlFor="issue-label" className="setting-source">Label</label>
          <input id="issue-label" className="input mono" value={label} maxLength={50} spellCheck={false}
            placeholder={info?.default_label ?? "kiln"} aria-invalid={!labelOk} disabled={!!unavailable}
            onChange={(e) => setLabel(e.target.value)} onBlur={labelSave.flush}
            onKeyDown={(e) => e.key === "Enter" && labelSave.flush()} style={{ maxWidth: 220 }} />
          {labelOk ? <SaveState status={labelSave.status} error={labelSave.error} pending={labelSave.pending} />
            : <span className="save-state save-state-error">Up to 50 characters, without commas</span>}
        </div>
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
          ) : <p className="setting-line">No issues taken yet. Add the label to an issue on GitHub to hand it over.</p>
        )}
      </Setting>
    </>
  );
}
