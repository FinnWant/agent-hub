import { Fragment, useEffect, useState } from "react";
import { api, ApiError, type Findings, type Sandbox, type SystemInfo, type Template } from "../lib/api";
import { ago, bytes, clock, repoLabel } from "../lib/format";
import { navigate, pillarPath, useQuery, useTitle } from "../lib/router";
import { BackLink } from "../components/BackLink";
import { noteSandboxOpened } from "../components/SidebarActivity";
import { usePoll } from "../lib/usePoll";
import { Dialog, Icon, StatusBadge, useToast } from "../components/ui";
import Terminal from "../components/Terminal";
import Runs from "../components/Runs";
import Files from "../components/Files";
import Changes from "../components/Changes";
import Preview from "../components/Preview";
import RepoConfigCards from "../components/RepoConfig";
import { PullRequestSettings } from "../components/PullRequestSettings";
import { EvidenceSetting } from "../components/EvidenceSetting";

type Tab = "runs" | "changes" | "files" | "terminal" | "preview" | "settings";
const TABS: { id: Tab; label: string }[] = [
  { id: "runs", label: "Runs" },
  { id: "changes", label: "Changes" },
  { id: "files", label: "Files" },
  { id: "terminal", label: "Terminal" },
  { id: "preview", label: "Preview" },
  { id: "settings", label: "Settings" },
];

const isTab = (t: string | null): t is Tab => TABS.some((x) => x.id === t);

export default function SandboxDetail({ id, tab: tabParam }: { id: string; tab: string | null }) {
  const { data: sb, error, reload } = usePoll(() => api.sandbox(id), 5000, [id]);
  const { data: system } = usePoll(api.system, 15000);
  useQuery(); // re-render on ?run= / ?file= changes (the back link reads them)
  const tab: Tab = isTab(tabParam) ? tabParam : "runs";
  // Each tab is its own URL, so Back returns to the previous tab instead of leaving the sandbox.
  const setTab = (t: Tab) => navigate(`/sandboxes/${id}/${t}`);
  const [termOpened, setTermOpened] = useState(false); // connect only once the tab is used
  useEffect(() => {
    if (tab === "terminal") setTermOpened(true);
  }, [tab]);
  const [busy, setBusy] = useState(false);
  const [destroying, setDestroying] = useState(false);
  const toast = useToast();
  useTitle(sb?.name ?? "Sandbox");
  const found = !!sb;
  useEffect(() => {
    if (found) noteSandboxOpened(id);
  }, [id, found]);

  if (!sb) {
    return (
      <div className="page">
        {error instanceof ApiError && error.status === 404 ? (
          <div className="empty card">
            <h2>Sandbox not found</h2>
            <p>It may have been destroyed.</p>
            <a className="btn" href="/">Back to sandboxes</a>
          </div>
        ) : error ? (
          <>
            <nav className="crumbs" aria-label="Breadcrumb"><BackLink /></nav>
            <div className="banner banner-danger"><strong>Couldn't load it.</strong> {error.message}</div>
          </>
        ) : null}
      </div>
    );
  }

  const act = async (what: "start" | "stop") => {
    setBusy(true);
    try {
      await api[what](sb.id);
    } catch (e) {
      const err = e as ApiError;
      toast("error", err.reasons?.length ? err.reasons.join(" ") : err.message);
    } finally {
      setBusy(false);
      reload();
    }
  };

  const repo = repoLabel(sb.repo_url, sb.base_branch);
  const running = sb.state === "running";

  return (
    <div className="page page-wide">
      <nav className="crumbs" aria-label="Breadcrumb">
        <BackLink />
        {pillarPath() && !["/", "/sandboxes"].includes(new URL(pillarPath()!, location.href).pathname) && (
          <>
            <span className="crumbs-sep" aria-hidden>·</span>
            <a href="/">Sandboxes</a>
          </>
        )}
      </nav>
      <div className="detail-head">
        <h1>{sb.name}</h1>
        <StatusBadge state={sb.state} />
        <div className="actions">
          <a className="btn btn-ghost" href={`/automations/suggestions?sandbox=${encodeURIComponent(sb.id)}`}
            title="Suggested tasks: TODO notes, failing checks, failed runs, and ideas from an agent">
            Find tasks
          </a>
          {running ? (
            <button className="btn" disabled={busy} onClick={() => act("stop")}>
              <Icon name="stop" /> Stop
            </button>
          ) : (
            <button className="btn" disabled={busy} onClick={() => act("start")}>
              <Icon name="play" /> Start
            </button>
          )}
        </div>
      </div>
      <div className="detail-meta">
        <span>{sb.template}</span>
        <span>
          {sb.memory_usage != null ? `${bytes(sb.memory_usage)} of ` : ""}{bytes(sb.memory)} · {sb.cpus} CPU
        </span>
        {sb.workspace_bytes != null && <span>workspace {bytes(sb.workspace_bytes)}</span>}
        {repo && <span>{repo}</span>}
        <span>created {ago(sb.created_at)}</span>
        <span>id {sb.id}</span>
      </div>
      {sb.state === "error" && sb.error && (
        <div className="banner banner-danger" style={{ marginTop: 16 }}>
          <div><strong>Error:</strong> {sb.error}</div>
        </div>
      )}

      <div className="tabs" role="tablist">
        {TABS.map((t) => (
          <button key={t.id} className="tab" role="tab" aria-selected={tab === t.id} onClick={() => t.id !== tab && setTab(t.id)}>
            {t.id === "terminal" && <Icon name="terminal" size={14} />} {t.label}
          </button>
        ))}
      </div>

      {tab === "runs" && <Runs sb={sb} system={system} />}
      {tab === "changes" && <Changes sb={sb} />}
      {tab === "files" && <Files sb={sb} />}
      {tab === "preview" && <Preview sb={sb} />}
      {/* Kept mounted on other tabs so the shell survives a tab switch. */}
      {termOpened && (
        <div style={{ display: tab === "terminal" ? "flex" : "none", flex: 1, minHeight: 0 }}>
          <Terminal sandboxId={sb.id} running={running} />
        </div>
      )}
      {tab === "settings" && (
        <Settings sb={sb} system={system} onChanged={reload} onDestroy={() => setDestroying(true)} />
      )}

      {destroying && (
        <DestroyDialog sb={sb} onClose={() => setDestroying(false)}
          onDone={() => {
            toast("success", `${sb.name} destroyed`);
            navigate("/", true);
          }} />
      )}
    </div>
  );
}

function Settings({ sb, system, onChanged, onDestroy }: {
  sb: Sandbox;
  system: SystemInfo | null;
  onChanged: () => void;
  onDestroy: () => void;
}) {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const hasToken = system?.agent.github_token ?? false;
  const viaApp = system?.agent.github?.mode === "app";
  const canPush = !!sb.repo_url && hasToken;
  const togglePush = async () => {
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { allow_push: !sb.allow_push });
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <div style={{ maxWidth: 720 }}>
      <div className="card toggle-row" style={{ marginBottom: 16 }}>
        <div>
          <strong id="push-label">Push agent branches to GitHub</strong>
          <p>
            After a successful run, push its <span className="mono">agent/&lt;run-id&gt;</span> branch to the
            repository. Never <span className="mono">main</span>, never forced; GitHub credentials stay on the server.
            {viaApp && " Through the Kiln GitHub App: each push gets a token for this repository only, valid for an hour."}
            {!sb.repo_url && " This sandbox has no repository."}
            {sb.repo_url && !hasToken && " No GitHub access is set up (python -m app.set_github_app, or a token with python -m app.set_secret github)."}
          </p>
        </div>
        <button className="toggle" role="switch" aria-checked={sb.allow_push} aria-labelledby="push-label"
          disabled={saving || (!canPush && !sb.allow_push)} onClick={togglePush} />
      </div>
      <PullRequestSettings sb={sb} onChanged={onChanged} />
      <AccountSetting sb={sb} system={system} onChanged={onChanged} />
      <TeamSetting sb={sb} system={system} onChanged={onChanged} />
      <BaseBranchSetting sb={sb} onChanged={onChanged} />
      <RepoConfigCards sb={sb} onChanged={onChanged} />
      <ChecksSetting sb={sb} onChanged={onChanged} />
      <QualitySetting sb={sb} onChanged={onChanged} />
      <EvidenceSetting sb={sb} onChanged={onChanged} />
      <FindingsCard sb={sb} />
      <OwnerSettings sb={sb} onChanged={onChanged} />
      <dl className="card kv">
        <dt>Template</dt><dd>{sb.template}</dd>
        <dt>Memory</dt><dd>{bytes(sb.memory)} (no swap)</dd>
        <dt>CPUs</dt><dd>{sb.cpus}</dd>
        <dt>Repository</dt><dd>{sb.repo_url ?? "none"}</dd>
        <dt>Workspace</dt><dd>/workspace (kept across stop/start)</dd>
        <dt>Runs as</dt><dd>agent (uid 1000), no capabilities</dd>
        <dt>Network</dt><dd>Internet only; LAN, Tailscale and host blocked</dd>
      </dl>
      <div className="card danger-zone">
        <div>
          <strong>Destroy sandbox</strong>
          <p>Removes the container and its workspace volume. This can't be undone.</p>
        </div>
        <button className="btn btn-danger" onClick={onDestroy}>
          <Icon name="trash" /> Destroy…
        </button>
      </div>
    </div>
  );
}

function AccountSetting({ sb, system, onChanged }: {
  sb: Sandbox;
  system: SystemInfo | null;
  onChanged: () => void;
}) {
  const toast = useToast();
  const configured = system?.agent.claude_accounts ?? [];
  const current = sb.account ?? "1";
  const [saving, setSaving] = useState(false);
  const [limits, setLimits] = useState<Record<string, number | null>>({});
  const shown = configured.length > 1 || current !== "1";
  useEffect(() => {
    if (!shown) return;
    api.accounts()
      .then((list) => setLimits(Object.fromEntries(list.map((a) => [a.id, a.limited_until]))))
      .catch(() => {});
  }, [shown, sb.account]);
  if (!shown) return null;
  const pick = async (account: string) => {
    if (account === current) return;
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { account });
      toast("success", `Runs here use account ${account} from the next run`);
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  const until = limits[current];
  return (
    <div className="card checks-setting">
      <div>
        <label htmlFor="claude-account"><strong>Claude account</strong></label>
        <p>
          The subscription this sandbox's runs use. The accounts are kept apart: a run never moves to the other
          account, even when this one reaches its usage limit. Then its runs pause and carry on by themselves at
          the reset.
        </p>
      </div>
      <div className="checks-row">
        <select id="claude-account" className="input" value={current} disabled={saving}
          onChange={(e) => pick(e.target.value)}>
          {["1", "2"].map((id) => (
            <option key={id} value={id} disabled={!configured.includes(id)}>
              Account {id}{configured.includes(id) ? "" : " (no token)"}
            </option>
          ))}
        </select>
      </div>
      {until && (
        <p className="muted" style={{ margin: 0, fontSize: 12 }}>
          Account {current} is at its usage limit until {clock(until)}.
        </p>
      )}
    </div>
  );
}

const BRANCH_RE = /^[A-Za-z0-9._][A-Za-z0-9._/-]{0,99}$/;

function BaseBranchSetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [value, setValue] = useState(sb.base_branch ?? "");
  const [saving, setSaving] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [synced, setSynced] = useState<string | null>(null);
  useEffect(() => setValue(sb.base_branch ?? ""), [sb.base_branch]);
  const sync = async () => {
    setSyncing(true);
    setSynced(null);
    try {
      setSynced((await api.syncSandbox(sb.id)).message);
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSyncing(false);
    }
  };
  const v = value.trim();
  const invalid = !!v && !BRANCH_RE.test(v);
  const changed = v !== (sb.base_branch ?? "");
  const save = async () => {
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { base_branch: v });
      toast("success", v ? `Base branch set to ${v}; it applies from the next run` : "Base branch cleared");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <form className="card checks-setting" onSubmit={(e) => { e.preventDefault(); if (!invalid) save(); }}>
      <div>
        <label htmlFor="base-branch"><strong>Base branch</strong></label>
        <p>
          The branch each new run starts from, and that its diff is compared against.
          {sb.repo_url ? " Before each run it's brought up to date with the repository (or fetched, if it was made"
            + " there since); a copy with commits of its own in the sandbox is left alone."
            : " Leave it empty to use the workspace's current branch."}
        </p>
      </div>
      <div className="checks-row">
        <input id="base-branch" className="input mono" maxLength={100} spellCheck={false} autoComplete="off"
          placeholder="the repository's default branch" value={value} aria-invalid={invalid}
          onChange={(e) => setValue(e.target.value)} />
        <button className="btn" type="submit" disabled={saving || !changed || invalid}>
          {saving ? "Saving…" : "Save"}
        </button>
        {sb.repo_url && (
          <button className="btn btn-ghost" type="button" onClick={sync}
            disabled={syncing || changed || sb.state !== "running"}
            title={sb.state !== "running" ? "Start the sandbox first" : changed ? "Save the branch first"
              : "Update it from the repository now"}>
            <Icon name="refresh" size={14} /> {syncing ? "Syncing…" : "Sync now"}
          </button>
        )}
      </div>
      {invalid && <span className="error">Not a valid branch name</span>}
      {synced && <p className="muted" style={{ margin: 0, fontSize: 12 }}>{synced}</p>}
    </form>
  );
}

function ChecksSetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [value, setValue] = useState(sb.verify_cmd ?? "");
  const [hint, setHint] = useState("");
  const [saving, setSaving] = useState(false);
  useEffect(() => setValue(sb.verify_cmd ?? ""), [sb.verify_cmd]);
  useEffect(() => {
    api.templates().then((ts) => setHint(ts.find((t) => t.name === sb.template)?.check_hint ?? "")).catch(() => {});
  }, [sb.template]);
  const changed = value.trim() !== (sb.verify_cmd ?? "");
  const save = async () => {
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { verify_cmd: value.trim() });
      toast("success", value.trim() ? "Checks saved; they apply from the next run" : "Checks removed");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <form className="card checks-setting" onSubmit={(e) => { e.preventDefault(); save(); }}>
      <div>
        <label htmlFor="verify-cmd"><strong>Checks</strong></label>
        <p>
          A command that passes when the work is done, such as your tests and linter. When the agent wants to
          finish, Kiln runs it; if it fails, the agent gets the output and keeps working (a few rounds at most).
          Kiln runs it again after the run, and never pushes a branch whose checks fail.
        </p>
      </div>
      <div className="checks-row">
        <input id="verify-cmd" className="input mono" maxLength={1000} spellCheck={false} autoComplete="off"
          placeholder={hint ? `e.g. ${hint}` : "e.g. make test"} value={value}
          onChange={(e) => setValue(e.target.value)} />
        <button className="btn" type="submit" disabled={saving || !changed}>
          {saving ? "Saving…" : "Save"}
        </button>
      </div>
    </form>
  );
}

function TeamSetting({ sb, system, onChanged }: { sb: Sandbox; system: SystemInfo | null; onChanged: () => void }) {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const t = system?.agent.team;
  const toggle = async () => {
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { team: !sb.team });
      toast("success", !sb.team ? "Team on; it applies from the next run" : "Team off; it applies from the next run");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <div className="card toggle-row" style={{ marginBottom: 16 }}>
      <div>
        <strong id="team-label">Lead with helpers</strong>
        <p>
          The agent becomes a lead{t?.lead ? ` (${t.lead})` : ""} that sends questions to read-only scouts
          {t ? ` (${t.scout})` : ""} and has a reviewer{t ? ` (${t.reviewer})` : ""} check its work before it
          finishes: Kiln won't let it stop until the reviewer approves the current diff. Uses more of your plan's
          usage than a single agent; best for changes across several files.
        </p>
      </div>
      <button className="toggle" role="switch" aria-checked={sb.team} aria-labelledby="team-label"
        disabled={saving} onClick={toggle} />
    </div>
  );
}

function QualitySetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const q = sb.quality;
  const initial = () => ({
    fast_cmd: q.fast_cmd, protected: q.protected.join("\n"), coverage_cmd: q.coverage_cmd,
    coverage_file: q.coverage_file, coverage_floor: String(q.coverage_floor),
  });
  const [form, setForm] = useState(initial);
  const [hints, setHints] = useState<Template["quality_hints"]>({});
  const [saving, setSaving] = useState(false);
  const key = JSON.stringify(q);
  useEffect(() => setForm(initial()), [key]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    api.templates().then((ts) => setHints(ts.find((t) => t.name === sb.template)?.quality_hints ?? {})).catch(() => {});
  }, [sb.template]);
  const floor = Number(form.coverage_floor);
  const valid = Number.isInteger(floor) && floor >= 0 && floor <= 100;
  const changed = JSON.stringify(form) !== JSON.stringify(initial());
  const set = (k: keyof ReturnType<typeof initial>) =>
    (e: { target: { value: string } }) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const save = async () => {
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { quality: {
        fast_cmd: form.fast_cmd.trim(), protected: form.protected, coverage_cmd: form.coverage_cmd.trim(),
        coverage_file: form.coverage_file.trim(), coverage_floor: floor,
      } });
      toast("success", "Quality gates saved; they apply from the next run");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <form className="card checks-setting" onSubmit={(e) => { e.preventDefault(); save(); }}>
      <div>
        <strong>Quality gates</strong>
        <p>
          More ways to catch a mistake before it lands. All optional; they apply from the next run.
          {hints.profile && <> A fuller checks command for this template:{" "}
            <span className="mono">{hints.profile}</span></>}
        </p>
      </div>
      <div>
        <label htmlFor="fast-cmd"><strong>After each edit</strong></label>
        <p>A quick check run on the file the agent just edited (<span className="mono">{"{file}"}</span>); a failure
          goes straight back to the agent, while the mistake is one edit old.</p>
      </div>
      <input id="fast-cmd" className="input mono" maxLength={1000} spellCheck={false} autoComplete="off"
        placeholder={hints.fast_cmd ? `e.g. ${hints.fast_cmd}` : "e.g. ruff check {file}"}
        value={form.fast_cmd} onChange={set("fast_cmd")} />
      <div>
        <label htmlFor="protected"><strong>Protected files</strong></label>
        <p>One path pattern per line (<span className="mono">**</span> spans folders). The agent can't edit them, and
          a run that changes them anyway fails its gate. Put acceptance tests here so the agent meets them instead of
          rewriting them.</p>
      </div>
      <textarea id="protected" className="input mono rules-input" rows={3} maxLength={10000} spellCheck={false}
        placeholder={hints.protected ?? "tests/acceptance/**"} value={form.protected} onChange={set("protected")} />
      <div>
        <label htmlFor="coverage-cmd"><strong>Coverage of changed lines</strong></label>
        <p>A command that writes a Cobertura XML report. When the agent finishes, the lines it added or changed must be
          covered by tests, at least to the floor.</p>
      </div>
      <input id="coverage-cmd" className="input mono" maxLength={1000} spellCheck={false} autoComplete="off"
        placeholder={hints.coverage_cmd ? `e.g. ${hints.coverage_cmd}` : "e.g. python -m pytest -q --cov=. --cov-report=xml"}
        value={form.coverage_cmd} onChange={set("coverage_cmd")} />
      <div className="checks-row">
        <label htmlFor="coverage-file" className="sr-only">Report file</label>
        <input id="coverage-file" className="input mono" maxLength={200} spellCheck={false} autoComplete="off"
          placeholder={hints.coverage_file ?? "coverage.xml"} value={form.coverage_file} onChange={set("coverage_file")} />
        <label htmlFor="coverage-floor" className="sr-only">Floor (percent)</label>
        <input id="coverage-floor" className="input mono" inputMode="numeric" value={form.coverage_floor}
          aria-invalid={!valid} onChange={set("coverage_floor")} style={{ maxWidth: 90 }} />
        <span className="muted" style={{ whiteSpace: "nowrap" }}>% floor</span>
      </div>
      <div className="checks-row" style={{ justifyContent: "flex-end" }}>
        <button className="btn" type="submit" disabled={saving || !changed || !valid}>{saving ? "Saving…" : "Save"}</button>
      </div>
    </form>
  );
}

function FindingsCard({ sb }: { sb: Sandbox }) {
  const [data, setData] = useState<Findings | null>(null);
  useEffect(() => {
    api.findings(sb.id).then(setData).catch(() => setData(null));
  }, [sb.id]);
  const total = data ? Object.values(data.by_kind).reduce((a, b) => a + b, 0) : 0;
  if (!data || total === 0) return null;
  return (
    <div className="card checks-setting">
      <div>
        <strong>What the gates caught</strong>
        <p>Problems found in this sandbox's runs, by kind. One that comes up in {data.threshold} or more runs is
          recurring: the agent is told about it in the ledger, and a check or lint rule would stop it for good.</p>
      </div>
      <dl className="kv">
        {Object.entries(data.by_kind).sort((a, b) => b[1] - a[1]).map(([kind, n]) => (
          <Fragment key={kind}><dt>{data.kinds[kind] ?? kind}</dt><dd>{n}</dd></Fragment>
        ))}
      </dl>
      {data.recurring.length > 0 && (
        <div>
          <strong>Recurring</strong>
          <ul className="findings-list">
            {data.recurring.map((r) => (
              <li key={`${r.kind}:${r.key}`}>
                <span className="mono">{r.key}</span> · {data.kinds[r.kind] ?? r.kind} · {r.runs} runs
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

const RULES_HINT = "rm -rf\nBash: git push\nEdit: .github/workflows/\nWrite: .env";

function OwnerSettings({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [budget, setBudget] = useState(sb.budget_usd != null ? String(sb.budget_usd) : "");
  const [rules, setRules] = useState(sb.approval_rules ?? "");
  const [saving, setSaving] = useState(false);
  useEffect(() => setBudget(sb.budget_usd != null ? String(sb.budget_usd) : ""), [sb.budget_usd]);
  useEffect(() => setRules(sb.approval_rules ?? ""), [sb.approval_rules]);
  const budgetNum = budget.trim() ? Number(budget) : 0;
  const valid = Number.isFinite(budgetNum) && budgetNum >= 0;
  const changed = budgetNum !== (sb.budget_usd ?? 0) || rules.trim() !== (sb.approval_rules ?? "");
  const save = async () => {
    setSaving(true);
    try {
      await api.updateSandbox(sb.id, { budget_usd: budgetNum, approval_rules: rules.trim() });
      toast("success", "Saved; applies from the next run");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  };
  return (
    <form className="card checks-setting" onSubmit={(e) => { e.preventDefault(); save(); }}>
      <div>
        <label htmlFor="budget"><strong>Budget per run</strong></label>
        <p>
          Kiln measures every Claude call at its gateway and estimates the cost at API list prices (your
          subscription isn't billed per token). At 80% you're notified; at 100% the agent is paused until you extend
          the budget or stop the run (after 30 minutes without an answer it stops). Empty: no budget.
        </p>
      </div>
      <div className="checks-row">
        <span className="input-prefix">$</span>
        <input id="budget" className="input mono" inputMode="decimal" placeholder="e.g. 5" value={budget}
          aria-invalid={!valid} onChange={(e) => setBudget(e.target.value)} style={{ maxWidth: 140 }} />
      </div>
      <div>
        <label htmlFor="rules"><strong>Ask me before</strong></label>
        <p>
          One rule per line. Shell commands containing the text, or <span className="mono">Edit:</span> /{" "}
          <span className="mono">Write:</span> and part of a file path. The agent waits for your OK (10 minutes,
          then it's denied). A guard rail for the agent's judgement, not a security boundary.
        </p>
      </div>
      <textarea id="rules" className="input mono rules-input" rows={4} maxLength={5000} spellCheck={false}
        placeholder={RULES_HINT} value={rules} onChange={(e) => setRules(e.target.value)} />
      <div className="checks-row" style={{ justifyContent: "flex-end" }}>
        <button className="btn" type="submit" disabled={saving || !changed || !valid}>{saving ? "Saving…" : "Save"}</button>
      </div>
    </form>
  );
}

function DestroyDialog({ sb, onClose, onDone }: { sb: Sandbox; onClose: () => void; onDone: () => void }) {
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ok = typed === sb.name;

  const destroy = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.destroy(sb.id);
      onDone();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  return (
    <Dialog
      title={`Destroy ${sb.name}?`}
      description="The container and everything in /workspace will be deleted permanently."
      onClose={onClose}
      footer={
        <>
          <button className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn btn-danger-solid" disabled={!ok || busy} onClick={destroy}>
            {busy ? "Destroying…" : "Destroy sandbox"}
          </button>
        </>
      }
    >
      {error && <div className="banner banner-danger" role="alert"><div>{error}</div></div>}
      <div className="field">
        <label htmlFor="confirm-name">Type <span className="mono">{sb.name}</span> to confirm</label>
        <input id="confirm-name" className="input mono" autoFocus value={typed} autoComplete="off"
          onChange={(e) => setTyped(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && ok && !busy && destroy()} />
      </div>
    </Dialog>
  );
}
