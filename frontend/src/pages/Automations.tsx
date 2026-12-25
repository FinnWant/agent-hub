import { useTitle } from "../lib/router";

export default function Automations({ tab }: { tab: string | null }) {
  useTitle("Automations");
  void tab;
  return (
    <div className="page">
      <header className="page-head"><div><h1>Automations</h1></div></header>
    </div>
  );
}
