import { useCallback, useEffect, useState } from "react";
import { api, type Sandbox } from "../lib/api";
import { ago, clock } from "../lib/format";
import { repoConfig, type ConfigSource, type EffectiveValue, type RepoConfig, type SetupRecord } from "../lib/repo_config";
import { Icon, useToast } from "./ui";
import { Info } from "./SettingParts";
import "../styles/repo_config.css";

const SOURCE: Record<ConfigSource, string> = {
  sandbox: "set here",
  file: "from kiln.toml",
  default: "Kiln default",
  "": "not set",
};

function Source({ source }: { source: ConfigSource }) {
  return <span className={`rc-source rc-source-${source || "none"}`}>{SOURCE[source]}</span>;
}

/** kiln.toml as read from the base branch, the settings runs use and where each comes from, and setup. */
export default function RepoConfigCards({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [data, setData] = useState<RepoConfig | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const fetchIt = useCallback(() => {
    repoConfig.get(sb.id).then((d) => { setData(d); setLoadError(null); })
      .catch((e) => setLoadError((e as Error).message));
  }, [sb.id]);
  // Settings saved below and finished runs (which read kiln.toml again) change what's shown.
  const key = `${sb.verify_cmd}|${JSON.stringify(sb.quality)}|${sb.last_run?.id}|${sb.last_run?.state}|${sb.base_branch}`;
  useEffect(fetchIt, [fetchIt, key]);
  const running = data?.setup.last?.state === "running";
  useEffect(() => {
    if (!running) return;
    const t = setInterval(fetchIt, 1000);
    return () => clearInterval(t);
  }, [running, fetchIt]);

  const act = async (name: string, fn: () => Promise<RepoConfig>, done?: (d: RepoConfig) => string | null) => {
    setBusy(name);
    try {
      const d = await fn();
      setData(d);
      const msg = done?.(d);
      if (msg) toast("success", msg);
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setBusy(null);
    }
  };
  const clear = async (what: "checks" | "fast" | "coverage") => {
    setBusy(`clear-${what}`);
    try {
      await api.updateSandbox(sb.id, what === "checks" ? { verify_cmd: "" }
        : { quality: what === "fast" ? { fast_cmd: "" } : { coverage_cmd: "" } });
      toast("success", "Cleared here; runs use kiln.toml's from the next run");
      onChanged();
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  if (!data) {
    return (
      <div className="card checks-setting rc-card">
        <strong>kiln.toml</strong>
        {loadError ? <span className="error">Couldn't load it: {loadError}</span> : <p>Loading…</p>}
      </div>
    );
  }
  const f = data.file;
  const e = data.effective;
  return (
    <>
      <section className="card checks-setting rc-card" aria-labelledby="rc-title">
        <div className="rc-head">
          <div>
            <h2 id="rc-title" className="rc-title">
              Repository config <span className="mono rc-filename">kiln.toml</span>
              <Info label="kiln.toml">
                The repository can describe its setup and checks in kiln.toml on the base branch, so every sandbox of
                it gets them. Kiln reads it when a run starts, never from an agent's branch. A setting made here beats
                the file.
              </Info>
            </h2>
            <p>Setup and checks the repository brings with it, and what runs use.</p>
          </div>
          <button className="btn btn-ghost rc-btn" type="button" disabled={busy !== null}
            onClick={() => act("reload", () => repoConfig.reload(sb.id),
              (d) => d.file?.found ? "kiln.toml read again" : `${d.file?.branch ?? "The base branch"} has no kiln.toml`)}>
            <Icon name="refresh" size={14} /> {busy === "reload" ? "Reading…" : "Reload"}
          </button>
        </div>
        <FileStatus file={f} />
        {f?.found && f.error && (
          <div className="banner banner-danger" role="alert">
            <div><strong>kiln.toml has an error, so Kiln ignores it.</strong> {f.error}</div>
          </div>
        )}
        {f?.found && !f.error && f.warnings.length > 0 && (
          <div className="banner banner-warning">
            <div>
              <strong>{f.warnings.length === 1 ? "One thing in kiln.toml is ignored" : `${f.warnings.length} things in kiln.toml are ignored`}</strong>
              <ul className="rc-warnings">{f.warnings.map((w) => <li key={w}>{w}</li>)}</ul>
            </div>
          </div>
        )}

        <div>
          <strong className="rc-subhead">What runs use</strong>
          <dl className="rc-values">
            <ValueRow label="Checks" v={e.checks} busy={busy} onClear={() => clear("checks")} />
            <ValueRow label="After each edit" v={e.fast} busy={busy} onClear={() => clear("fast")} />
            <ValueRow label="Coverage" v={e.coverage} busy={busy} onClear={() => clear("coverage")}
              extra={e.coverage.value ? `report ${e.coverage.report}, floor ${e.coverage.floor}%` : ""} />
            <div className="rc-row">
              <dt>Protected files</dt>
              <dd>
                {e.protected.length === 0 ? <span className="muted">None</span> : (
                  <ul className="rc-patterns">
                    {e.protected.map((p) => (
                      <li key={p.pattern}><span className="mono">{p.pattern}</span> <Source source={p.source} /></li>
                    ))}
                  </ul>
                )}
              </dd>
            </div>
            <div className="rc-row">
              <dt>Setup</dt>
              <dd>
                {data.setup.configured
                  ? <><code className="rc-cmd">{data.setup.run}</code> <Source source="file" /></>
                  : <><span className="muted">None</span> <Source source="" /></>}
              </dd>
            </div>
          </dl>
        </div>
        {f?.text && (
          <details className="rc-file">
            <summary>Show kiln.toml</summary>
            <pre className="mono">{f.text}</pre>
          </details>
        )}
      </section>
      {(data.setup.configured || data.setup.last) && (
        <SetupCard sb={sb} data={data} busy={busy} act={act} />
      )}
    </>
  );
}

function FileStatus({ file }: { file: RepoConfig["file"] }) {
  if (!file) {
    return <p className="rc-status muted">Not read yet: Kiln reads it from the base branch at the next run, or now with Reload.</p>;
  }
  const where = file.origin === "remote" ? `${file.branch} on the remote` : `${file.branch} in the sandbox`;
  if (!file.found) {
    return (
      <p className="rc-status muted">
        {where} has no kiln.toml (checked {ago(file.read_at)}). The settings below are this sandbox's own.
      </p>
    );
  }
  return (
    <p className="rc-status">
      <Icon name="file" size={14} /> Read from {where} at <span className="mono">{file.commit.slice(0, 10)}</span>
      <span title={clock(file.read_at)}>· {ago(file.read_at)}</span>
      {file.stale && <span className="rc-stale"> · the remote couldn't be reached, so this is the copy fetched before</span>}
    </p>
  );
}

function ValueRow({ label, v, extra, busy, onClear }: {
  label: string;
  v: EffectiveValue;
  extra?: string;
  busy: string | null;
  onClear: () => void;
}) {
  const overridden = v.source === "sandbox" && !!v.file;
  return (
    <div className="rc-row">
      <dt>{label}</dt>
      <dd>
        {v.value ? <code className="rc-cmd">{v.value}</code> : <span className="muted">None</span>}{" "}
        <Source source={v.source} />
        {extra && <div className="rc-extra muted">{extra}</div>}
        {overridden && (
          <div className="rc-override">
            <span className="muted">kiln.toml has <code className="rc-cmd">{v.file}</code></span>
            <button type="button" className="btn btn-sm rc-btn" disabled={busy !== null} onClick={onClear}>
              Use kiln.toml's
            </button>
          </div>
        )}
        {!v.value && v.hint && <div className="rc-extra muted">The template suggests <span className="mono">{v.hint}</span></div>}
      </dd>
    </div>
  );
}

function setupLine(last: SetupRecord): string {
  const when = last.finished_at ?? last.started_at;
  const by = last.run_id ? `before run ${last.run_id}` : "from Settings";
  if (last.state === "running") return `Running ${by}, started ${ago(last.started_at)}`;
  const took = last.finished_at ? ` in ${Math.max(1, Math.round(last.finished_at - last.started_at))} s` : "";
  if (last.state === "passed") return `Last run ${by} passed${took}, ${ago(when)}`;
  if (last.state === "cancelled") return `Last run ${by} was stopped, ${ago(when)}`;
  if (last.timed_out) return `Last run ${by} took too long and was stopped, ${ago(when)}`;
  return `Last run ${by} failed${last.exit_code != null ? ` (exit ${last.exit_code})` : ""}, ${ago(when)}`;
}

function SetupCard({ sb, data, busy, act }: {
  sb: Sandbox;
  data: RepoConfig;
  busy: string | null;
  act: (name: string, fn: () => Promise<RepoConfig>, done?: (d: RepoConfig) => string | null) => Promise<void>;
}) {
  const s = data.setup;
  const last = s.last;
  const running = last?.state === "running";
  const stopped = sb.state !== "running";
  const activeRun = sb.last_run && ["queued", "running"].includes(sb.last_run.state);
  const blocked = stopped ? "Start the sandbox first" : activeRun ? "Wait for the run to finish" : null;
  const [showOutput, setShowOutput] = useState(false);
  const open = showOutput || running || last?.state === "failed";
  return (
    <section className="card checks-setting rc-card" aria-labelledby="rc-setup-title">
      <div>
        <strong id="rc-setup-title">Setup</strong>
        <p>
          Runs in <span className="mono">/workspace</span> before the agent starts, inside the sandbox with its network
          (the internet, not your LAN), the first time and whenever the command or a watched file changes. If it fails,
          the run stops before the agent starts.
        </p>
      </div>
      {s.configured ? (
        <dl className="rc-values">
          <div className="rc-row"><dt>Command</dt><dd><code className="rc-cmd rc-block">{s.run}</code></dd></div>
          <div className="rc-row">
            <dt>Watches</dt>
            <dd>
              {s.watch ? s.watch.map((w) => <span key={w} className="tag rc-tag">{w}</span>)
                : <span className="muted" title={s.default_watch.join(", ")}>
                  Whichever of the usual lockfiles exist ({s.default_watch.slice(0, 3).join(", ")}, …)
                </span>}
            </dd>
          </div>
          <div className="rc-row"><dt>Time limit</dt><dd>{Math.round(s.timeout / 60)} min</dd></div>
        </dl>
      ) : (
        <p className="muted rc-status">kiln.toml no longer has a [setup]; this is the last one that ran.</p>
      )}
      <p className={`rc-status rc-setup-state ${running ? "is-running" : last?.state === "failed" ? "is-failed" : ""}`}
        role="status" aria-live="polite">
        {running && <span className="rc-spinner" aria-hidden />}
        {last ? setupLine(last) : "It hasn't run in this sandbox yet."}
        {!running && s.configured && (s.due === false ? " · done for the files checked out now"
          : s.due ? " · due before the next run" : "")}
      </p>
      {last && (last.output || running) && (
        <div className="rc-output">
          {!running && last.state !== "failed" && (
            <button type="button" className="link-button" aria-expanded={open} onClick={() => setShowOutput((o) => !o)}>
              {open ? "Hide the output" : "Show the output"}
            </button>
          )}
          {open && <pre className="mono" tabIndex={0} aria-label="Setup output">{last.output || "(no output yet)"}</pre>}
        </div>
      )}
      <div className="checks-row rc-actions">
        {running ? (
          <button type="button" className="btn rc-btn" disabled={busy !== null}
            onClick={() => act("stop", () => repoConfig.stopSetup(sb.id),
              () => last?.run_id ? "Setup stopped; the run is cancelled" : "Setup stopped")}>
            <Icon name="stop" size={14} /> Stop
          </button>
        ) : (
          <button type="button" className="btn rc-btn" disabled={busy !== null || !s.configured || !!blocked}
            title={blocked ?? "Run it now, on what /workspace has checked out"}
            onClick={() => act("run", () => repoConfig.runSetup(sb.id))}>
            <Icon name="play" size={14} /> {busy === "run" ? "Starting…" : "Run setup now"}
          </button>
        )}
        {s.configured && !running && (
          <>
            <button type="button" className="btn btn-ghost rc-btn" disabled={busy !== null || !!blocked || s.due === false}
              title={blocked ?? (s.due === false ? "It's done for the files checked out now" : "You ran it yourself, e.g. in the terminal")}
              onClick={() => act("done", () => repoConfig.markDone(sb.id), () => "Setup counted as done for the current files")}>
              <Icon name="check" size={14} /> Mark as done
            </button>
            <button type="button" className="btn btn-ghost rc-btn" disabled={busy !== null || !s.done}
              title={s.done ? "Run it before the next run, even if nothing changed" : "It runs before the next run already"}
              onClick={() => act("forget", () => repoConfig.forget(sb.id), () => "Setup runs again before the next run")}>
              <Icon name="refresh" size={14} /> Run again next time
            </button>
          </>
        )}
      </div>
      {blocked && !running && <p className="muted rc-note">{blocked} to run setup from here.</p>}
    </section>
  );
}
