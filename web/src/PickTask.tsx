import { ReactNode, useState } from "react";
import { Task, taskName } from "./api";
import { ACTIVITY, Glyph } from "./marks";
import { Dialog } from "./Window";

/** A list of tasks to pick one from, open ones first. `onPick` gives back what went wrong, if anything. */
export function TaskList({ tasks, onPick }: { tasks: Task[]; onPick: (task: string) => Promise<string | null> }) {
  const [find, setFind] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const shown = tasks
    .filter((t) => taskName(t).toLowerCase().includes(find.trim().toLowerCase()))
    .sort((a, b) => Number(a.finished) - Number(b.finished) || b.created_at - a.created_at);
  return (
    <>
      <input className="fi" aria-label="Find a task" placeholder="Find a task" value={find} onChange={(e) => setFind(e.target.value)} />
      {error && <p className="bad" role="alert">{error}</p>}
      {shown.length === 0 && <p className="q">No task is called that.</p>}
      {shown.map((t) => (
        <button
          key={t.id}
          className="agr"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            setError(await onPick(t.id));
            setBusy(false);
          }}
        >
          <Glyph mark={ACTIVITY[t.activity].mark} />
          <span className="el">{taskName(t)}</span>
          <span className="sp" />
          <span className="q">{t.finished ? "finished" : t.stage?.stage}</span>
        </button>
      ))}
    </>
  );
}

export function PickTask({ title, tasks, note, onPick, onClose }: {
  title: string; tasks: Task[]; note?: ReactNode; onPick: (task: string) => Promise<string | null>; onClose: () => void;
}) {
  return (
    <Dialog title={title} onClose={onClose}>
      <TaskList tasks={tasks} onPick={async (task) => {
        const error = await onPick(task);
        if (!error) onClose();
        return error;
      }} />
      {note && <p className="q note">{note}</p>}
    </Dialog>
  );
}
