import { useEffect, useRef, useState } from "react";
import { runEventsUrl, type RunEvent } from "./api";

const MAX_EVENTS = 5000; // cap the in-browser buffer

/** A run's live event stream (replayed from the start, then followed), reconnecting on drops.
 *  With enabled false nothing connects (a finished builder in the agent map). */
export function useRunEvents(runId: string, onDone: () => void, enabled = true) {
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [conn, setConn] = useState<"connecting" | "live" | "closed">("connecting");
  const lastSeq = useRef(-1);
  const doneRef = useRef(onDone);
  doneRef.current = onDone;

  useEffect(() => {
    if (!enabled) return;
    let ws: WebSocket | null = null;
    let stopped = false;
    let retry = 0;
    let timer = 0;
    const connect = () => {
      setConn("connecting");
      ws = new WebSocket(runEventsUrl(runId));
      ws.onopen = () => {
        retry = 0;
        setConn("live");
      };
      ws.onmessage = (e) => {
        const batch: RunEvent[] = (JSON.parse(e.data).events ?? []).filter((ev: RunEvent) => ev.seq > lastSeq.current);
        if (!batch.length) return;
        lastSeq.current = batch[batch.length - 1].seq;
        setEvents((prev) => {
          const next = prev.concat(batch);
          return next.length > MAX_EVENTS ? next.slice(next.length - MAX_EVENTS) : next;
        });
        if (batch.some((ev) => ev.type === "done" || ev.type === "status")) doneRef.current();
      };
      ws.onclose = (e) => {
        setConn("closed");
        if (stopped || e.code === 1000 || e.code === 4404) return;
        if (e.code === 4401) return; // logged out; the app shows the login screen on the next request
        timer = window.setTimeout(connect, Math.min(10000, 500 * 2 ** retry++));
      };
    };
    connect();
    return () => {
      stopped = true;
      clearTimeout(timer);
      ws?.close();
    };
  }, [runId, enabled]);

  return { events, conn };
}
