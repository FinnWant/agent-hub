import { navigate, useTitle } from "../lib/router";
import { PageBack } from "../components/BackLink";
import { SchedulesTab } from "../components/Schedules";
import { SuggestionsTab } from "../components/Suggestions";
import { PlaybooksTab } from "../components/Playbooks";
import "../styles/automations.css";

const TABS = [
  { id: "schedules", label: "Schedules", intro: "Tasks that run on their own, on a schedule you set." },
  { id: "suggestions", label: "Suggestions", intro: "Tasks Kiln finds worth doing in a sandbox, for you to queue or dismiss." },
  { id: "playbooks", label: "Playbooks", intro: "Prompts you use again and again, with the report you want back." },
] as const;
type Tab = (typeof TABS)[number]["id"];

// Tabs replace the history entry: the page stays one pillar, so leaving it and coming Back works as
// for the other pillars instead of retracing tab switches.
export default function Automations({ tab: tabParam }: { tab: string | null }) {
  const tab: Tab = TABS.some((t) => t.id === tabParam) ? (tabParam as Tab) : "schedules";
  const info = TABS.find((t) => t.id === tab)!;
  useTitle(`Automations · ${info.label}`);
  return (
    <div className="page auto-page">
      <PageBack />
      <header className="page-head">
        <div>
          <h1>Automations</h1>
          <p>{info.intro}</p>
        </div>
      </header>
      <div className="tabs auto-tabs" role="tablist" aria-label="Automations">
        {TABS.map((t) => (
          <button key={t.id} type="button" className="tab" role="tab" id={`auto-tab-${t.id}`}
            aria-selected={tab === t.id} aria-controls="auto-panel"
            onClick={() => t.id !== tab
              && navigate(`/automations/${t.id}${t.id === "suggestions" ? location.search : ""}`, true)}>
            {t.label}
          </button>
        ))}
      </div>
      <div id="auto-panel" role="tabpanel" aria-labelledby={`auto-tab-${tab}`}>
        {tab === "schedules" && <SchedulesTab />}
        {tab === "suggestions" && <SuggestionsTab />}
        {tab === "playbooks" && <PlaybooksTab />}
      </div>
    </div>
  );
}
