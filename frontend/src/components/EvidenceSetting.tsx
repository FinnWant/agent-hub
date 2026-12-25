import type { Sandbox } from "../lib/api";
import { evidenceApi, screenshotGate } from "../lib/evidence";
import { SaveState, Setting, useInstantSave } from "./SettingParts";

/** The optional gate: a change that touches the UI with no screenshots is sent back once. */
export function EvidenceSetting({ sb, onChanged }: { sb: Sandbox; onChanged: () => void }) {
  const save = useInstantSave();
  const on = screenshotGate(sb);
  return (
    <Setting label="Screenshots for UI changes" htmlFor="screenshots-toggle"
      line="A run that changes pages or styles must take screenshots before it finishes."
      info="Agents can take screenshots of the app they're building and look at them; you see them with the run. With this on, a run that changes pages or styles (such as .tsx, .vue, .html or .css files) and has no screenshots is sent back once to take some."
      control={
        <button id="screenshots-toggle" className="toggle" role="switch" aria-checked={on}
          aria-label="Screenshots for UI changes" disabled={save.busy}
          onClick={() => save.run(async () => { await evidenceApi.setGate(sb.id, !on); onChanged(); })} />
      }
      state={<SaveState status={save.status} error={save.error} note="from the next run" />} />
  );
}
