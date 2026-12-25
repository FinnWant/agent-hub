import { useCallback, useEffect, useState } from "react";
import { boardApi } from "../lib/board";
import { NEEDS_YOU_EVENT, usePendingRequests } from "./Requests";
import { RUNS_CHANGED_EVENT } from "./SidebarActivity";
import "../styles/board.css";

/**
 * The Home nav item's number: everything that waits on the owner, open requests and runs ready
 * for review, the same total Home's "Needs you" section shows. Only Home has a badge, so no two
 * numbers in the sidebar can disagree.
 */
export default function HomeNavCount() {
  const { items } = usePendingRequests();
  const [ready, setReady] = useState(0);
  const load = useCallback(() => {
    boardApi.counts().then((c) => setReady(c.ready)).catch(() => {});
  }, []);
  useEffect(() => {
    load();
    const onVisible = () => document.visibilityState === "visible" && load();
    const t = setInterval(onVisible, 15000);
    window.addEventListener(RUNS_CHANGED_EVENT, load);
    window.addEventListener(NEEDS_YOU_EVENT, load);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      clearInterval(t);
      window.removeEventListener(RUNS_CHANGED_EVENT, load);
      window.removeEventListener(NEEDS_YOU_EVENT, load);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [load]);
  const n = items.length + ready;
  if (n === 0) return null;
  return (
    <span className="count count-attention" aria-label={`${n} need you`} title={`${n} need you`}>
      {n}
    </span>
  );
}
