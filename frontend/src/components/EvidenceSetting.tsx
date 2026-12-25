import { useState } from "react";
import type { Sandbox } from "../lib/api";
import { evidenceApi, screenshotGate } from "../lib/evidence";
import { useToast } from "./ui";

/** The optional gate: a change that touches the UI with no screenshots is sent back once. */
export function EvidenceSetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const toast = useToast();
  const [saving, setSaving] = useState(false);
  const on = screenshotGate(sb);
  const toggle = async () => {
    setSaving(true);
    try {
      await evidenceApi.setGate(sb.id, !on);
      toast("success", !on ? "Screenshots asked for; it applies from the next run" : "Screenshots no longer asked for");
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
        <strong id="screenshots-label">Ask for screenshots when a change touches the UI</strong>
        <p id="screenshots-desc">
          Agents can take screenshots of the app they're building and look at them; you see them with the run. With
          this on, a run that changes pages or styles (such as .tsx, .vue, .html or .css files) and has no screenshots
          is sent back once to take some before it finishes.
        </p>
      </div>
      <button className="toggle" role="switch" aria-checked={on} aria-labelledby="screenshots-label"
        aria-describedby="screenshots-desc" disabled={saving} onClick={toggle} />
    </div>
  );
}
