import { useEffect, useState } from "react";
import { FullTask, Task, Term, enc, plural, post, taskName } from "./api";

type Preview = {
  closing: string[];
  terminals: Term[];
  terminals_kept: Term[];
  refused: [string, string][];
  questions: { id: number; asker: string; target: string; body: string }[];
  removed: { worktree: string; branch: string | null }[];
  work: { worktree: string; uncommitted: number; unpushed: number }[];
  prs: { url: string; number: number; title: string | null }[];
};

export function CloseConfirm({ repo, task, onCancel }: { repo: string; task: FullTask; onCancel: () => void }) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const url = `/api/task/${enc(repo)}/${enc(task.id)}`;
  useEffect(() => {
    post(`${url}/preview`).then((r) =>
      r.ok ? setPreview(r.result as Preview) : setError(r.error || "the check failed"),
    );
  }, [url]);
  return (
    <div role="region" aria-label="Confirm closing this task" className="confirm">
      <div className="strong">Close "{taskName(task)}"?</div>
      {!preview && !error && <div>Checking what closing would take with it…</div>}
      {preview && (
        <ul>
          <li>
            Closes {plural(preview.closing.length, "agent")}
            {preview.closing.length ? `: ${preview.closing.join(", ")}` : ""}. Their conversations stay. One whose worktree stays can be brought back.
          </li>
          {preview.terminals.map((t) => (
            <li key={t.id} className={t.running ? "warn-text" : ""}>
              Closes the terminal "{t.name}"{t.running || t.agent ? <>, which stops <span className="mono">{t.running || t.agent}</span></> : ", which is idle"}.
            </li>
          ))}
          {preview.terminals_kept.map((t) => <li key={t.id}>The terminal "{t.name}" stays, because another open task uses it.</li>)}
          {preview.questions.length > 0 && (
            <li>
              Withdraws {plural(preview.questions.length, "open question")}:{" "}
              {preview.questions.map((q) => `"${q.body}"`).join(", ")}
            </li>
          )}
          {preview.refused.map(([name, why]) => (
            <li key={name} className="warn-text">{name} would not close: {why}</li>
          ))}
          {preview.prs.map((p) => (
            <li key={p.url} className="warn-text">
              "{p.title || p.url}" is still open. Closing the task does not merge or close it.
            </li>
          ))}
          {preview.removed.map((w) => (
            <li key={w.worktree} className="warn-text">
              {w.worktree} goes, so its agents cannot be brought back. Commits that are not merged stay on the branch {w.branch}.
            </li>
          ))}
          {preview.work.map((w) => (
            <li key={w.worktree} className="warn-text">
              {w.worktree} stays, with {plural(w.uncommitted, "uncommitted change")} and{" "}
              {plural(w.unpushed, "commit")} not pushed.
            </li>
          ))}
        </ul>
      )}
      {error && <div className="err-msg">{error}</div>}
      {done && <div className="ok-msg">Closed.</div>}
      <div className="row">
        <button
          className="btn danger-solid"
          disabled={busy || done || !preview}
          onClick={async () => {
            setBusy(true);
            setError(null);
            const r = await post(`${url}/close`, { shown: preview });
            setBusy(false);
            if (r.changed) setPreview(r.changed as Preview);
            setDone(r.ok);
            if (!r.ok) setError(r.error || "close failed");
          }}
        >
          {busy ? "Closing… this can take a while" : "Close task"}
        </button>
        <button className="btn" onClick={onCancel}>{done ? "Done" : "Cancel"}</button>
      </div>
    </div>
  );
}

export function Rename({ repo, task, onDone }: { repo: string; task: FullTask; onDone: () => void }) {
  const [title, setTitle] = useState(task.title || "");
  const [error, setError] = useState<string | null>(null);
  return (
    <form
      className="field"
      onSubmit={async (e) => {
        e.preventDefault();
        const r = await post(`/api/task/${enc(repo)}/${enc(task.id)}/rename`, { title });
        if (r.ok) onDone();
        else setError(r.error || "rename failed");
      }}
    >
      <label className="lbl" htmlFor={`name-${repo}-${task.id}`}>Task title</label>
      <input id={`name-${repo}-${task.id}`} value={title} autoFocus onChange={(e) => setTitle(e.target.value)} />
      <div className="row">
        <button className="btn primary" disabled={!title.trim()}>Save</button>
        <button type="button" className="btn" onClick={onDone}>Cancel</button>
      </div>
      {error && <div className="err-msg">{error}</div>}
    </form>
  );
}

export function PickTask({
  id, label, action, tasks, onPick, onCancel,
}: {
  id: string;
  label: string;
  action: string;
  tasks: Task[];
  onPick: (task: string) => Promise<string | null>;
  onCancel: () => void;
}) {
  const [to, setTo] = useState("");
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="field">
      <label className="lbl" htmlFor={id}>{label}</label>
      <select id={id} value={to} onChange={(e) => setTo(e.target.value)}>
        <option value="">Choose a task</option>
        {tasks.map((t) => (
          <option key={t.id} value={t.id}>
            {taskName(t)}{t.finished ? " (finished)" : ""}
          </option>
        ))}
      </select>
      <div className="row">
        <button className="btn primary" disabled={!to} onClick={async () => setError(await onPick(to))}>{action}</button>
        <button className="btn" onClick={onCancel}>Cancel</button>
      </div>
      {error && <div className="err-msg">{error}</div>}
    </div>
  );
}
