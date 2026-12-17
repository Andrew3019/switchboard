import { useEffect, useState } from "react";
import { FullTask, RepoState, Term, enc, plural, post, taskName } from "./api";
import { PickTask } from "./PickTask";
import { Dialog } from "./Window";

/** Change the name of a task or a terminal. `save` gives back what went wrong, if anything. */
export function Rename({ what, name, save, onClose }: {
  what: string; name: string; save: (name: string) => Promise<string | null>; onClose: () => void;
}) {
  const [text, setText] = useState(name);
  const [error, setError] = useState<string | null>(null);
  const go = async () => {
    const failed = await save(text);
    setError(failed);
    if (!failed) onClose();
  };
  return (
    <Dialog
      title={`Rename ${what}`}
      onClose={onClose}
      foot={
        <>
          <button className="b p" disabled={!text.trim()} onClick={go}>Rename</button>
          <button className="b" onClick={onClose}>Cancel</button>
          {error && <span className="bad" role="alert">{error}</span>}
        </>
      }
    >
      <input className="fi" aria-label="Name" value={text} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => e.key === "Enter" && text.trim() && go()} />
    </Dialog>
  );
}

export function MoveTask({ repo, task, onClose }: { repo: RepoState; task: FullTask; onClose: () => void }) {
  return (
    <PickTask
      title={`Move ${taskName(task)} into`}
      tasks={repo.tasks.filter((t) => t.id !== task.id)}
      note="Its agents, pull requests and timeline move with it. Its old address opens the other task."
      onPick={async (to) => {
        const r = await post(`/api/task/${enc(repo.id)}/${enc(task.id)}/move`, { to });
        return r.ok ? null : r.error || "It could not be moved.";
      }}
      onClose={onClose}
    />
  );
}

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

export function CloseTask({ repo, task, onClose }: { repo: string; task: FullTask; onClose: () => void }) {
  const [p, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const url = `/api/task/${enc(repo)}/${enc(task.id)}`;
  useEffect(() => {
    post(`${url}/preview`).then((r) =>
      r.ok ? setPreview(r.result as Preview) : setError(r.error || "The check failed."),
    );
  }, [url]);
  async function close() {
    setBusy(true);
    setError(null);
    const r = await post(`${url}/close`, { shown: p });
    setBusy(false);
    if (r.changed) setPreview(r.changed as Preview);
    if (r.ok) onClose();
    else setError(r.error || "It could not be closed.");
  }
  return (
    <Dialog
      title={`Close ${taskName(task)}?`}
      onClose={onClose}
      foot={
        <>
          <button className="b del" disabled={busy || !p} onClick={close}>{busy ? "Closing, this can take a while" : "Close task"}</button>
          <button className="b" onClick={onClose}>Cancel</button>
        </>
      }
    >
      {!p && !error && <p>Checking what closing would take with it.</p>}
      {p && (
        <ul className="what">
          <li>{plural(p.closing.length, "agent")} will close{p.closing.length > 0 && <>: <span className="m">{p.closing.join(", ")}</span></>}. Their conversations stay. One whose worktree stays can be brought back.</li>
          {p.questions.length > 0 && <li>{plural(p.questions.length, "open question")} will be withdrawn: {p.questions.map((q) => `"${q.body}"`).join(", ")}</li>}
          {p.terminals.map((t) => (
            <li key={t.id}>The terminal "{t.name}" will close. {t.running || t.agent ? <><b>{t.running || t.agent}</b> is running in it and will stop.</> : "Nothing is running in it."}</li>
          ))}
          {p.terminals_kept.map((t) => <li key={t.id}>The terminal "{t.name}" stays, because another open task uses it.</li>)}
          {p.refused.map(([name, why]) => <li key={name} className="bad">{name} would not close: {why}</li>)}
          {p.prs.map((x) => <li key={x.url}>"{x.title || x.url}" stays open on GitHub. Closing the task does not merge or close it.</li>)}
          {p.removed.map((w) => <li key={w.worktree} className="bad">{w.worktree} goes, so its agents cannot be brought back. Commits that are not merged stay on the branch {w.branch}.</li>)}
          {p.work.map((w) => <li key={w.worktree}>{w.worktree} stays, with {plural(w.uncommitted, "uncommitted change")} and {plural(w.unpushed, "commit")} not pushed.</li>)}
        </ul>
      )}
      {error && <p className="bad" role="alert">{error}</p>}
    </Dialog>
  );
}
