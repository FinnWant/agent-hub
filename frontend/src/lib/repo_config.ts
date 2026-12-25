import { request } from "./api";

/** Where a value in force comes from: the sandbox's Settings, kiln.toml, Kiln's default, or nowhere. */
export type ConfigSource = "sandbox" | "file" | "default" | "";

export interface EffectiveValue {
  value: string;
  source: ConfigSource;
  /** What each place has, so a sandbox setting can be cleared to fall back to the file. */
  sandbox: string;
  file: string;
  /** The template's suggestion; never applied by itself. */
  hint: string;
}

export interface SetupRecord {
  state: "running" | "passed" | "failed" | "cancelled";
  run_id: string | null;
  command: string;
  reason: string | null;
  started_at: number;
  finished_at: number | null;
  exit_code: number | null;
  timed_out: boolean;
  output: string;
}

export interface RepoConfig {
  /** kiln.toml as read last; null when it has never been read. */
  file: {
    found: boolean;
    branch: string;
    commit: string;
    origin: "remote" | "sandbox";
    stale: boolean;
    read_at: number;
    error: string | null;
    warnings: string[];
    text: string | null;
  } | null;
  effective: {
    checks: EffectiveValue;
    fast: EffectiveValue;
    coverage: EffectiveValue & { report: string; floor: number | null };
    protected: { pattern: string; source: ConfigSource }[];
  };
  setup: {
    configured: boolean;
    run: string;
    watch: string[] | null;
    default_watch: string[];
    timeout: number;
    /** It has run successfully in this sandbox at some point. */
    done: boolean;
    /** It would run before a run from what /workspace has checked out; null when that can't be told. */
    due: boolean | null;
    last: SetupRecord | null;
  };
}

const base = (id: string) => `/sandboxes/${encodeURIComponent(id)}`;

export const repoConfig = {
  get: (id: string) => request<RepoConfig>("GET", `${base(id)}/repo-config`),
  reload: (id: string) => request<RepoConfig>("POST", `${base(id)}/repo-config/reload`),
  runSetup: (id: string) => request<RepoConfig>("POST", `${base(id)}/setup`),
  stopSetup: (id: string) => request<RepoConfig>("POST", `${base(id)}/setup/stop`),
  markDone: (id: string) => request<RepoConfig>("POST", `${base(id)}/setup/done`),
  forget: (id: string) => request<RepoConfig>("POST", `${base(id)}/setup/forget`),
};
