import { useEffect, useState } from "react";
import { api, type Run, type TidyGroup, type TidyPlan } from "../lib/api";
import { Dialog, Icon, useToast } from "./ui";

/** A run's name: the owner's, else the first line of its prompt. */
export function runTitle(run: Pick<Run, "title" | "prompt">): string {
  if (run.title) return run.title;
  const first = run.prompt.split("\n").map((l) => l.replace(/^[\s#*-]+/, "").trim()).find(Boolean) ?? "";
  return first.length > 80 ? `${first.slice(0, 77)}…` : first;
}

/** The run page's title row: rename, pin, archive. */
export function RunTitle({ run, active, onUpdated }: { run: Run; active: boolean; onUpdated: (run: Run) => void }) {
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);

  const save = async (body: { title?: string; pinned?: boolean; archived?: boolean }, done?: string) => {
    setBusy(true);
    try {
      onUpdated(await api.updateRun(run.id, body));
      if (done) toast("success", done);
    } catch (e) {
      toast("error", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  if (editing) {
    return (
      <form className="run-title-row" onSubmit={(e) => { e.preventDefault(); setEditing(false); save({ title: draft }); }}>
        <label htmlFor="run-title-input" className="visually-hidden">Run name</label>
        <input id="run-title-input" className="input run-title-input" value={draft} maxLength={120} autoFocus
          placeholder={runTitle({ title: null, prompt: run.prompt })}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => e.key === "Escape" && setEditing(false)} />
        <button className="btn btn-sm btn-primary" type="submit">Save</button>
        <button className="btn btn-sm btn-ghost" type="button" onClick={() => setEditing(false)}>Cancel</button>
      </form>
    );
  }
  return (
    <div className="run-title-row">
      <h2 className="run-title" title={run.title ? "Your name for this run" : "From the first line of the prompt"}>
        {runTitle(run)}
      </h2>
      {run.archived && <span className="badge">Archived</span>}
      {run.tidied_at && <span className="badge" title="Tidy up removed its branch">Branch removed</span>}
      <span className="run-title-tools">
        <button type="button" className="btn btn-ghost btn-sm" disabled={busy}
          onClick={() => { setDraft(run.title ?? ""); setEditing(true); }}>
          Rename
        </button>
        {!run.archived && (
          <button type="button" className={`btn btn-ghost btn-sm btn-icon ${run.pinned ? "is-on" : ""}`} disabled={busy}
            aria-pressed={run.pinned} aria-label={run.pinned ? "Unpin" : "Pin"}
            title={run.pinned ? "Unpin" : "Pin: keep it at the top, and Tidy up leaves it alone"}
            onClick={() => save({ pinned: !run.pinned })}>
            <Icon name="pin" size={14} />
          </button>
        )}
        <button type="button" className="btn btn-ghost btn-sm btn-icon" disabled={busy || (active && !run.archived)}
          aria-label={run.archived ? "Unarchive" : "Archive"}
          title={run.archived ? "Unarchive: show it in the list again"
            : active ? "A run that's going can't be archived" : "Archive: hide it from the list (search still finds it)"}
          onClick={() => save({ archived: !run.archived }, run.archived ? "Back in the list" : "Archived")}>
          <Icon name="archive" size={14} />
        </button>
      </span>
    </div>
  );
}

const GROUP_INFO: Record<TidyGroup, { title: string; detail: string; risky?: boolean; defaultOn: boolean }> = {
  merged: { title: "Merged branches", defaultOn: true,
    detail: "Branches whose work is already in the base branch (or merged through their pull request), and their checkpoints. Nothing is lost." },
  leftovers: { title: "Leftovers", defaultOn: true,
    detail: "Builder worktrees and scratch directories of runs that have ended." },
  old: { title: "Old runs", defaultOn: false,
    detail: "Archive finished runs from more than a month ago. They're hidden from the list, not deleted." },
  archived: { title: "Branches of archived or discarded runs", defaultOn: false, risky: true,
    detail: "Not merged: their changes are gone after this, unless they were pushed or a pull request has them." },
};
const ORDER: TidyGroup[] = ["merged", "leftovers", "old", "archived"];

export function TidyDialog({ sandboxId, onClose, onDone }: { sandboxId: string; onClose: () => void; onDone: () => void }) {
  const toast = useToast();
  const [plan, setPlan] = useState<TidyPlan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [picked, setPicked] = useState<Set<TidyGroup>>(new Set(ORDER.filter((g) => GROUP_INFO[g].defaultOn)));
  const [open, setOpen] = useState<TidyGroup | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.tidyPlan(sandboxId).then(setPlan, (e) => setError((e as Error).message));
  }, [sandboxId]);

  const chosen = ORDER.filter((g) => picked.has(g) && (plan?.groups[g].length ?? 0) > 0);
  const run = async () => {
    setBusy(true);
    try {
      const r = await api.tidy(sandboxId, chosen);
      const parts = chosen.map((g) => `${r.done[g] ?? 0} ${GROUP_INFO[g].title.toLowerCase()}`);
      toast("success", `Tidied up: ${parts.join(", ")}`);
      onDone();
      onClose();
    } catch (e) {
      toast("error", (e as Error).message);
      setBusy(false);
    }
  };

  return (
    <Dialog title="Tidy up" onClose={onClose}
      description="Clears out what finished runs leave behind in this sandbox. Pinned runs, the run new work builds on, the newest run and anything still going are never touched."
      footer={
        <>
          <button className="btn btn-ghost" onClick={onClose}>Close</button>
          <button className="btn btn-primary" onClick={run} disabled={busy || !chosen.length}>
            {busy ? "Tidying…" : chosen.length ? "Tidy up" : "Nothing chosen"}
          </button>
        </>
      }>
      {error && <p className="composer-error">{error}</p>}
      {!plan && !error && <p className="muted">Looking…</p>}
      {plan?.note && <p className="composer-note">{plan.note}</p>}
      {plan && (
        <ul className="tidy-groups">
          {ORDER.map((g) => {
            const items = plan.groups[g];
            const info = GROUP_INFO[g];
            return (
              <li key={g} className={`tidy-group ${info.risky ? "is-risky" : ""}`}>
                <label className="tidy-head">
                  <input type="checkbox" checked={picked.has(g) && items.length > 0} disabled={!items.length}
                    onChange={(e) => setPicked((p) => {
                      const n = new Set(p);
                      if (e.target.checked) n.add(g); else n.delete(g);
                      return n;
                    })} />
                  <span className="tidy-title">{info.title}</span>
                  <span className="tidy-count">{items.length || "none"}</span>
                </label>
                <p className="tidy-detail">{info.detail}</p>
                {items.length > 0 && (
                  <>
                    <button type="button" className="link-button" onClick={() => setOpen(open === g ? null : g)}
                      aria-expanded={open === g}>
                      {open === g ? "Hide the list" : "Show what"}
                    </button>
                    {open === g && (
                      <ul className="tidy-items">
                        {items.map((i) => (
                          <li key={`${i.run}-${i.kind ?? ""}`}>
                            {i.title && <span className="tidy-item-title">{i.title}</span>}
                            <span className="muted">{i.what}</span>
                          </li>
                        ))}
                      </ul>
                    )}
                  </>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </Dialog>
  );
}
