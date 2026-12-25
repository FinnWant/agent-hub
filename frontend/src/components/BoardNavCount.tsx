import { useCallback, useEffect, useState } from "react";
import { boardApi } from "../lib/board";
import { NEEDS_YOU_EVENT } from "./Requests";
import { RUNS_CHANGED_EVENT } from "./SidebarActivity";
import "../styles/board.css";

/**
 * The Board nav item's number: runs ready for review. Open requests aren't added in: Needs you,
 * right below, already counts them with its own badge, and a sum would make the two disagree.
 */
export default function BoardNavCount() {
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
  if (ready === 0) return null;
  return (
    <span className="count count-board" aria-label={`${ready} ready for review`} title={`${ready} ready for review`}>
      {ready}
    </span>
  );
}
