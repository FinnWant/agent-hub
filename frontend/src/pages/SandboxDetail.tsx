import { Fragment, useEffect, useRef, useState } from "react";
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
import { Info, SaveState, Setting, SettingsGroup, useAutoSave, useInstantSave } from "../components/SettingParts";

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
  // A tab opened from a link can be past the edge of a phone's tab row: keep it in view.
  const tabsRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = tabsRef.current?.querySelector<HTMLElement>('[aria-selected="true"]');
    if (el && tabsRef.current) tabsRef.current.scrollLeft = el.offsetLeft - tabsRef.current.offsetLeft - 16;
  }, [tab, sb?.id]);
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
            <a className="btn" href="/sandboxes">Back to sandboxes</a>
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
            <a href="/sandboxes">Sandboxes</a>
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

      <div className="tabs" role="tablist" ref={tabsRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          el.classList.toggle("is-scrolled-end", el.scrollLeft + el.clientWidth >= el.scrollWidth - 4);
        }}>
        {TABS.map((t) => (
          <button key={t.id} className="tab" role="tab" aria-selected={tab === t.id}
            onClick={(e) => {
              e.currentTarget.scrollIntoView({ inline: "nearest", block: "nearest" });
              if (t.id !== tab) setTab(t.id);
            }}>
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
            navigate("/sandboxes", true);
          }} />
      )}
    </div>
  );
}

const SECTIONS = [
  { id: "set-github", label: "GitHub" },
  { id: "set-agent", label: "Agent" },
  { id: "set-repo", label: "Repository config" },
  { id: "set-checks", label: "Checks and gates" },
  { id: "set-limits", label: "Limits" },
  { id: "set-about", label: "About" },
];

function Settings({ sb, system, onChanged, onDestroy }: {
  sb: Sandbox;
  system: SystemInfo | null;
  onChanged: () => void;
  onDestroy: () => void;
}) {
  const push = useInstantSave();
  const hasToken = system?.agent.github_token ?? false;
  const viaApp = system?.agent.github?.mode === "app";
  const canPush = !!sb.repo_url && hasToken;
  const pushOff = !sb.repo_url ? "This sandbox has no repository."
    : !hasToken ? "No GitHub access is set up on the server." : null;
  return (
    <div className="settings-page">
      <nav className="settings-nav" aria-label="Settings sections">
        {SECTIONS.map((s) => (
          <a key={s.id} href={`#${s.id}`} onClick={(e) => {
            e.preventDefault();
            document.getElementById(s.id)?.scrollIntoView({ behavior: "smooth", block: "start" });
          }}>{s.label}</a>
        ))}
      </nav>
      <div>
        <SettingsGroup id="set-github" title="GitHub" line="Pushing branches, following pull requests and taking issues.">
          <Setting label="Push agent branches" htmlFor="push-toggle"
            line={pushOff ?? <>Push each successful run's <span className="mono">agent/…</span> branch to the repository.</>}
            info={<>
              Never <span className="mono">main</span>, never forced; GitHub credentials stay on the server.
              {viaApp && " Through the Kiln GitHub App: each push gets a token for this repository only, valid for an hour."}
              {sb.repo_url && !hasToken && " Set up access with python -m app.set_github_app, or a token with python -m app.set_secret github."}
            </>}
            control={
              <button id="push-toggle" className="toggle" role="switch" aria-checked={sb.allow_push}
                aria-label="Push agent branches" disabled={push.busy || (!canPush && !sb.allow_push)}
                onClick={() => push.run(async () => {
                  await api.updateSandbox(sb.id, { allow_push: !sb.allow_push });
                  onChanged();
                })} />
            }
            state={<SaveState status={push.status} error={push.error} note="from the next run" />} />
          <PullRequestSettings sb={sb} onChanged={onChanged} />
        </SettingsGroup>
        <SettingsGroup id="set-agent" title="Agent" line="Which account it uses, how it works, and where it starts.">
          <AccountSetting sb={sb} system={system} onChanged={onChanged} />
          <TeamSetting sb={sb} system={system} onChanged={onChanged} />
          <BaseBranchSetting sb={sb} onChanged={onChanged} />
        </SettingsGroup>
        <div id="set-repo" className="settings-anchor">
          <RepoConfigCards sb={sb} onChanged={onChanged} />
        </div>
        <SettingsGroup id="set-checks" title="Checks and gates"
          line="What must pass before a run can finish. A value set here beats kiln.toml.">
          <ChecksSetting sb={sb} onChanged={onChanged} />
          <QualitySetting sb={sb} onChanged={onChanged} />
          <EvidenceSetting sb={sb} onChanged={onChanged} />
        </SettingsGroup>
        <FindingsCard sb={sb} />
        <SettingsGroup id="set-limits" title="Limits" line="Spending, and what the agent must ask you about first.">
          <OwnerSettings sb={sb} onChanged={onChanged} />
        </SettingsGroup>
        <SettingsGroup id="set-about" title="About this sandbox">
          <dl className="kv settings-kv">
            <dt>Template</dt><dd>{sb.template}</dd>
            <dt>Memory</dt><dd>{bytes(sb.memory)} (no swap)</dd>
            <dt>CPUs</dt><dd>{sb.cpus}</dd>
            <dt>Repository</dt><dd>{sb.repo_url ?? "none"}</dd>
            <dt>Workspace</dt><dd>/workspace (kept across stop/start)</dd>
            <dt>Runs as</dt><dd>agent (uid 1000), no capabilities</dd>
            <dt>Network</dt><dd>Internet only; LAN, Tailscale and host blocked</dd>
          </dl>
        </SettingsGroup>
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
    </div>
  );
}

function AccountSetting({ sb, system, onChanged }: {
  sb: Sandbox;
  system: SystemInfo | null;
  onChanged: () => void;
}) {
  const configured = system?.agent.claude_accounts ?? [];
  const current = sb.account ?? "1";
  const save = useInstantSave();
  const [limits, setLimits] = useState<Record<string, number | null>>({});
  const shown = configured.length > 1 || current !== "1";
  useEffect(() => {
    if (!shown) return;
    api.accounts()
      .then((list) => setLimits(Object.fromEntries(list.map((a) => [a.id, a.limited_until]))))
      .catch(() => {});
  }, [shown, sb.account]);
  if (!shown) return null;
  const until = limits[current];
  return (
    <Setting label="Claude account" htmlFor="claude-account"
      line={until ? `Account ${current} is at its usage limit until ${clock(until)}.` : "The subscription this sandbox's runs use."}
      info="The accounts are kept apart: a run never moves to the other account, even when this one reaches its usage limit. Then its runs pause and carry on by themselves at the reset."
      control={
        <select id="claude-account" className="input" value={current} disabled={save.busy}
          onChange={(e) => {
            const account = e.target.value;
            if (account !== current) save.run(async () => { await api.updateSandbox(sb.id, { account }); onChanged(); });
          }}>
          {["1", "2"].map((id) => (
            <option key={id} value={id} disabled={!configured.includes(id)}>
              Account {id}{configured.includes(id) ? "" : " (no token)"}
            </option>
          ))}
        </select>
      }
      state={<SaveState status={save.status} error={save.error} note="from the next run" />} />
  );
}

const BRANCH_RE = /^[A-Za-z0-9._][A-Za-z0-9._/-]{0,99}$/;

function BaseBranchSetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [value, setValue] = useState(sb.base_branch ?? "");
  const [syncing, setSyncing] = useState(false);
  const [synced, setSynced] = useState<string | null>(null);
  useEffect(() => setValue(sb.base_branch ?? ""), [sb.base_branch]);
  const v = value.trim();
  const invalid = !!v && !BRANCH_RE.test(v);
  const auto = useAutoSave(v, sb.base_branch ?? "", async (next) => {
    await api.updateSandbox(sb.id, { base_branch: next });
    onChanged();
  }, { valid: !invalid });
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
  return (
    <Setting label="Base branch" htmlFor="base-branch"
      line="The branch each new run starts from, and its diff is compared against."
      info={sb.repo_url
        ? "Before each run it's brought up to date with the repository (or fetched, if it was made there since); a copy with commits of its own in the sandbox is left alone. Empty: the repository's default branch."
        : "Leave it empty to use the workspace's current branch."}
      state={<>
        {invalid ? <span className="save-state save-state-error">Not a valid branch name</span>
          : <SaveState status={auto.status} error={auto.error} pending={auto.pending} note="from the next run" />}
        {synced && <span className="save-state"> {synced}</span>}
      </>}>
      <div className="setting-row">
        <input id="base-branch" className="input mono" maxLength={100} spellCheck={false} autoComplete="off"
          placeholder="the repository's default branch" value={value} aria-invalid={invalid}
          onChange={(e) => setValue(e.target.value)} onBlur={auto.flush}
          onKeyDown={(e) => e.key === "Enter" && auto.flush()} />
        {sb.repo_url && (
          <button className="btn btn-ghost" type="button" onClick={sync}
            disabled={syncing || auto.pending || sb.state !== "running"}
            title={sb.state !== "running" ? "Start the sandbox first" : "Update it from the repository now"}>
            <Icon name="refresh" size={14} /> {syncing ? "Syncing…" : "Sync now"}
          </button>
        )}
      </div>
    </Setting>
  );
}

function ChecksSetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const [value, setValue] = useState(sb.verify_cmd ?? "");
  const [hint, setHint] = useState("");
  useEffect(() => setValue(sb.verify_cmd ?? ""), [sb.verify_cmd]);
  useEffect(() => {
    api.templates().then((ts) => setHint(ts.find((t) => t.name === sb.template)?.check_hint ?? "")).catch(() => {});
  }, [sb.template]);
  const auto = useAutoSave(value.trim(), sb.verify_cmd ?? "", async (next) => {
    await api.updateSandbox(sb.id, { verify_cmd: next });
    onChanged();
  });
  return (
    <Setting label="Checks" htmlFor="verify-cmd"
      line="A command that passes when the work is done, such as your tests and linter."
      info="When the agent wants to finish, Kiln runs it; if it fails, the agent gets the output and keeps working (a few rounds at most). Kiln runs it again after the run, and never pushes a branch whose checks fail. Empty: kiln.toml's, if it has one."
      state={<SaveState status={auto.status} error={auto.error} pending={auto.pending} note="from the next run" />}>
      <input id="verify-cmd" className="input mono" maxLength={1000} spellCheck={false} autoComplete="off"
        placeholder={hint ? `e.g. ${hint}` : "e.g. make test"} value={value}
        onChange={(e) => setValue(e.target.value)} onBlur={auto.flush}
        onKeyDown={(e) => e.key === "Enter" && auto.flush()} />
    </Setting>
  );
}

function TeamSetting({ sb, system, onChanged }: { sb: Sandbox; system: SystemInfo | null; onChanged: () => void }) {
  const save = useInstantSave();
  const t = system?.agent.team;
  return (
    <Setting label="Lead with helpers" htmlFor="team-toggle"
      line="The agent leads read-only scouts, and a reviewer must approve its work."
      info={<>
        The lead{t?.lead ? ` (${t.lead})` : ""} sends questions to scouts{t ? ` (${t.scout})` : ""} and has a
        reviewer{t ? ` (${t.reviewer})` : ""} check its work before it finishes: Kiln won't let it stop until the
        reviewer approves the current diff. Uses more of your plan's usage than a single agent; best for changes across
        several files.
      </>}
      control={
        <button id="team-toggle" className="toggle" role="switch" aria-checked={sb.team} aria-label="Lead with helpers"
          disabled={save.busy}
          onClick={() => save.run(async () => { await api.updateSandbox(sb.id, { team: !sb.team }); onChanged(); })} />
      }
      state={<SaveState status={save.status} error={save.error} note="from the next run" />} />
  );
}

function QualitySetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const q = sb.quality;
  const initial = () => ({
    fast_cmd: q.fast_cmd, protected: q.protected.join("\n"), coverage_cmd: q.coverage_cmd,
    coverage_file: q.coverage_file, coverage_floor: String(q.coverage_floor),
  });
  const [form, setForm] = useState(initial);
  const [hints, setHints] = useState<Template["quality_hints"]>({});
  const key = JSON.stringify(q);
  useEffect(() => setForm(initial()), [key]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    api.templates().then((ts) => setHints(ts.find((t) => t.name === sb.template)?.quality_hints ?? {})).catch(() => {});
  }, [sb.template]);
  const floor = Number(form.coverage_floor);
  const valid = Number.isInteger(floor) && floor >= 0 && floor <= 100;
  const auto = useAutoSave(form, initial(), async (f) => {
    await api.updateSandbox(sb.id, { quality: {
      fast_cmd: f.fast_cmd.trim(), protected: f.protected, coverage_cmd: f.coverage_cmd.trim(),
      coverage_file: f.coverage_file.trim(), coverage_floor: Number(f.coverage_floor),
    } });
    onChanged();
  }, { valid, delay: 1200 });
  const set = (k: keyof ReturnType<typeof initial>) =>
    (e: { target: { value: string } }) => setForm((f) => ({ ...f, [k]: e.target.value }));
  const state = <SaveState status={auto.status} error={auto.error} pending={auto.pending} note="from the next run" />;
  return (
    <>
      <Setting label="After each edit" htmlFor="fast-cmd"
        line={<>A quick check on the file the agent just edited (<span className="mono">{"{file}"}</span>).</>}
        info="A failure goes straight back to the agent, while the mistake is one edit old."
        state={state}>
        <input id="fast-cmd" className="input mono" maxLength={1000} spellCheck={false} autoComplete="off"
          placeholder={hints.fast_cmd ? `e.g. ${hints.fast_cmd}` : "e.g. ruff check {file}"}
          value={form.fast_cmd} onChange={set("fast_cmd")} onBlur={auto.flush} />
      </Setting>
      <Setting label="Protected files" htmlFor="protected"
        line="Path patterns the agent can't edit, one per line."
        info={<><span className="mono">**</span> spans folders. A run that changes them anyway fails its gate. Put
          acceptance tests here so the agent meets them instead of rewriting them.</>}>
        <textarea id="protected" className="input mono rules-input" rows={3} maxLength={10000} spellCheck={false}
          placeholder={hints.protected ?? "tests/acceptance/**"} value={form.protected} onChange={set("protected")}
          onBlur={auto.flush} />
      </Setting>
      <Setting label="Coverage of changed lines" htmlFor="coverage-cmd"
        line="Lines the agent added or changed must be covered by tests, at least to the floor."
        info={<>A command that writes a Cobertura XML report; Kiln reads the report file after it runs.
          {hints.profile && <> A fuller checks command for this template: <span className="mono">{hints.profile}</span></>}</>}
        state={!valid ? <span className="save-state save-state-error">The floor is a whole number from 0 to 100</span> : undefined}>
        <input id="coverage-cmd" className="input mono" maxLength={1000} spellCheck={false} autoComplete="off"
          placeholder={hints.coverage_cmd ? `e.g. ${hints.coverage_cmd}` : "e.g. python -m pytest -q --cov=. --cov-report=xml"}
          value={form.coverage_cmd} onChange={set("coverage_cmd")} onBlur={auto.flush} />
        <div className="setting-row">
          <label htmlFor="coverage-file" className="setting-source">Report</label>
          <input id="coverage-file" className="input mono" maxLength={200} spellCheck={false} autoComplete="off"
            placeholder={hints.coverage_file ?? "coverage.xml"} value={form.coverage_file} onChange={set("coverage_file")}
            onBlur={auto.flush} />
          <label htmlFor="coverage-floor" className="setting-source">Floor</label>
          <input id="coverage-floor" className="input num" inputMode="numeric" value={form.coverage_floor}
            aria-invalid={!valid} onChange={set("coverage_floor")} onBlur={auto.flush} style={{ maxWidth: 80, flex: "none" }} />
          <span className="setting-source">%</span>
        </div>
      </Setting>
    </>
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
    <SettingsGroup title="What the gates caught"
      line={`Problems found in this sandbox's runs. One in ${data.threshold} or more runs is recurring.`}
      aside={<Info label="What the gates caught">A recurring problem is put in the agent's ledger; a check or lint
        rule would stop it for good.</Info>}>
      <dl className="kv settings-kv">
        {Object.entries(data.by_kind).sort((a, b) => b[1] - a[1]).map(([kind, n]) => (
          <Fragment key={kind}><dt>{data.kinds[kind] ?? kind}</dt><dd className="num">{n}</dd></Fragment>
        ))}
      </dl>
      {data.recurring.length > 0 && (
        <div className="settings-kv">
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
    </SettingsGroup>
  );
}

const RULES_HINT = "rm -rf\nBash: git push\nEdit: .github/workflows/\nWrite: .env";

function OwnerSettings({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const [budget, setBudget] = useState(sb.budget_usd != null ? String(sb.budget_usd) : "");
  const [rules, setRules] = useState(sb.approval_rules ?? "");
  useEffect(() => setBudget(sb.budget_usd != null ? String(sb.budget_usd) : ""), [sb.budget_usd]);
  useEffect(() => setRules(sb.approval_rules ?? ""), [sb.approval_rules]);
  const budgetNum = budget.trim() ? Number(budget) : 0;
  const valid = Number.isFinite(budgetNum) && budgetNum >= 0;
  const budgetSave = useAutoSave(budgetNum, sb.budget_usd ?? 0, async (n) => {
    await api.updateSandbox(sb.id, { budget_usd: n });
    onChanged();
  }, { valid });
  const rulesSave = useAutoSave(rules.trim(), sb.approval_rules ?? "", async (r) => {
    await api.updateSandbox(sb.id, { approval_rules: r });
    onChanged();
  }, { delay: 1200 });
  return (
    <>
      <Setting label="Budget per run" htmlFor="budget"
        line="Estimated cost at which the agent pauses for you. Empty: no budget."
        info="Kiln measures every Claude call at its gateway and estimates the cost at API list prices (your subscription isn't billed per token). At 80% you're notified; at 100% the agent is paused until you extend the budget or stop the run (after 30 minutes without an answer it stops)."
        control={
          <span className="setting-row">
            <span className="input-prefix">$</span>
            <input id="budget" className="input num" inputMode="decimal" placeholder="e.g. 5" value={budget}
              aria-invalid={!valid} onChange={(e) => setBudget(e.target.value)} onBlur={budgetSave.flush}
              onKeyDown={(e) => e.key === "Enter" && budgetSave.flush()} style={{ width: 110 }} />
          </span>
        }
        state={!valid ? <span className="save-state save-state-error">Enter an amount in dollars</span>
          : <SaveState status={budgetSave.status} error={budgetSave.error} pending={budgetSave.pending} note="from the next run" />} />
      <Setting label="Ask me before" htmlFor="rules"
        line="Actions the agent waits for your OK on, one rule per line."
        info={<>Shell commands containing the text, or <span className="mono">Edit:</span> /{" "}
          <span className="mono">Write:</span> and part of a file path. The agent waits 10 minutes, then it's denied.
          A guard rail for the agent's judgement, not a security boundary.</>}
        state={<SaveState status={rulesSave.status} error={rulesSave.error} pending={rulesSave.pending} note="from the next run" />}>
        <textarea id="rules" className="input mono rules-input" rows={4} maxLength={5000} spellCheck={false}
          placeholder={RULES_HINT} value={rules} onChange={(e) => setRules(e.target.value)} onBlur={rulesSave.flush} />
      </Setting>
    </>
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
