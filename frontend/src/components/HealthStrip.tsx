import { api, type Health } from "../lib/api";
import { gib } from "../lib/format";
import { usePoll } from "../lib/usePoll";

function Bar({ label, used, of, value, warn }: { label: string; used: number; of: number; value: string; warn: boolean }) {
  const pct = of > 0 ? Math.max(2, Math.min(100, (used / of) * 100)) : 0;
  return (
    <div className="health-row">
      <span className="health-label">{label}</span>
      <span className="health-track" role="img" aria-label={`${label}: ${value}`}>
        <span className={warn ? "health-fill health-fill-warn" : "health-fill"} style={{ width: `${pct}%` }} />
      </span>
      <span className="health-value">{value}</span>
    </div>
  );
}

/**
 * The server at a glance, for the sidebar: whether it's healthy and how full it is. The detail
 * (reserve, per-sandbox budget, clean-up) lives on the Sandboxes page, which this links to.
 */
export default function HealthStrip({ health }: { health: Health | null }) {
  const system = usePoll(api.system, 10000);
  const s = system.data;
  if (!s) return null;
  const { host, caps } = s;
  const memUsed = host.mem_total - host.mem_available;
  const diskUsed = host.disk_total - host.disk_free;
  const lowDisk = host.disk_free < caps.min_free_disk;
  const busyCpu = host.load[0] > host.cpus;
  const dockerDown = health ? !health.demo && !health.docker : false;
  const problem = dockerDown ? "Docker unreachable" : !s.can_start_default ? "Can't start a sandbox" : lowDisk ? "Disk nearly full" : null;
  const running = s.sandboxes.running;
  return (
    <a className={`health${problem ? " health-problem" : ""}`} href="/sandboxes" aria-label="Server health; open sandboxes">
      <span className="health-head">
        <span className="health-dot" aria-hidden />
        <span>{problem ?? (health?.demo ? "Demo server" : "Server healthy")}</span>
        <span className="health-running">{running} running</span>
      </span>
      <Bar label="CPU" used={host.load[0]} of={host.cpus} value={`${Math.round((host.load[0] / host.cpus) * 100)}%`} warn={busyCpu} />
      <Bar label="Memory" used={memUsed} of={host.mem_total} value={`${gib(memUsed)} of ${gib(host.mem_total, 0)} GB`} warn={false} />
      <Bar label="Disk" used={diskUsed} of={host.disk_total} value={`${gib(diskUsed, 0)} of ${gib(host.disk_total, 0)} GB`} warn={lowDisk} />
    </a>
  );
}
