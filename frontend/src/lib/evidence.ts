import { request, type Quality, type RunEvent, type Sandbox } from "./api";

/** A screenshot the agent took of its running app, kept with the run. */
export interface Screenshot {
  id: string;
  run_id: string;
  /** The run that took it: the run itself, or one of a mission's builders. */
  source_run: string;
  name: string;
  /** The page's title and address when it was taken, as the sandbox reported them. */
  title: string;
  url: string;
  /** "1280x800": the browser window it was taken in. */
  viewport: string;
  width: number;
  height: number;
  size: number;
  taken_at: number;
}

export interface EvidenceList {
  items: Screenshot[];
  /** How many Kiln keeps per run. */
  keep: number;
}

export const evidenceApi = {
  list: (runId: string) => request<EvidenceList>("GET", `/runs/${encodeURIComponent(runId)}/evidence`),
  setGate: (sandboxId: string, on: boolean) =>
    request<Sandbox>("PATCH", `/sandboxes/${encodeURIComponent(sandboxId)}`, { quality: { screenshots: on } }),
};

export function imageUrl(id: string, thumb = false): string {
  return `/api/evidence/${encodeURIComponent(id)}${thumb ? "?thumb=1" : ""}`;
}

export function screenshotGate(sb: Sandbox): boolean {
  return Boolean((sb.quality as Quality & { screenshots?: boolean }).screenshots);
}

export function isPhoneShot(s: Screenshot): boolean {
  const w = Number(s.viewport.split("x")[0]);
  return w > 0 && w < 600;
}

/** Changes whenever Kiln reports collecting screenshots in the run's log, so a view can reload. */
export function evidenceStamp(events: RunEvent[] | undefined): string {
  if (!events) return "";
  for (let i = events.length - 1; i >= 0; i--) {
    const e = events[i] as RunEvent & { evidence?: number };
    if (e.type === "log" && typeof e.evidence === "number") return `${e.seq}:${e.evidence}`;
  }
  return "";
}
