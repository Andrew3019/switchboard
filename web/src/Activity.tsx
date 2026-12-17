import { useState } from "react";
import { PR, RepoState, State, Task, TaskPR, ago, enc, plural, post } from "./api";
import { useTitle } from "./hooks";
import { NewTask } from "./NewTask";
import { ActivityPill, PullLink, StageTag, TaskLink, clip, entryText } from "./parts";
import { PickTask } from "./TaskForms";

const STAGES = ["clarifying", "investigating", "building", "in review", "merge ready", "done"];

function countPulls(prs: TaskPR[]): string {
  if (!prs.length) return "No pull request";
  const at = prs.map((p) => (p.stage ? p.stage.toLowerCase() : p.state === "open" ? "without a stage" : p.state));
  const kinds = [...new Set(at)].sort((a, b) => (STAGES.indexOf(a) + 1 || 9) - (STAGES.indexOf(b) + 1 || 9));
  return `${plural(prs.length, "pull request")}: ${kinds.map((k) => `${at.filter((x) => x === k).length} ${k}`).join(", ")}`;
}

function TaskRow({ repo, task, now }: { repo: string; task: Task; now: number }) {
  return (
    <article className={`card task-row${task.asking ? " asking" : ""}`}>
      <div className="row baseline">
        <h3 className="ttitle"><TaskLink repo={repo} task={task} /></h3>
        <StageTag stage={task.stage?.stage} />
        <ActivityPill activity={task.activity} asking={task.asking} />
        <span className="small muted push">{ago(now, task.newest?.at ?? task.created_at)}</span>
      </div>
      {task.newest && (
        <div className="wrap">
          {task.newest.named && <span className="mono">{task.newest.agent}: </span>}
          {clip(entryText(task.newest), 240)}
        </div>
      )}
      <div className="small muted">{countPulls(task.prs)}</div>
      {task.unchecked && (
        <div className="small warn-text">Not checked: GitHub has not answered, so this task stays on the list.</div>
      )}
    </article>
  );
}

function NoTask({ repo, p }: { repo: RepoState; p: PR }) {
  const [picking, setPicking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const url = `/api/task/${enc(repo.id)}/pr`;
  return (
    <div className="side-item">
      <div className="row baseline">
        <PullLink repo={repo.id} pr={p} />
        <span className="mono small muted">{p.branch}</span>
        <button className="btn small-btn" onClick={() => setPicking(!picking)}>Pick a task</button>
        <button
          className="btn small-btn"
          onClick={async () => {
            const r = await post(`${url}/ignore`, { url: p.url });
            setError(r.ok ? null : r.error || "ignore failed");
          }}
        >
          Ignore
        </button>
      </div>
      {picking && (
        <PickTask
          id={`pick-${repo.id}-${p.number}`}
          label="Put this pull request in"
          action="Link"
          tasks={repo.tasks}
          onPick={async (task) => {
            const r = await post(`${url}/link`, { url: p.url, task });
            return r.ok ? null : r.error || "link failed";
          }}
          onCancel={() => setPicking(false)}
        />
      )}
      {error && <div className="err-msg">{error}</div>}
    </div>
  );
}

function RepoTasks({ repo, now }: { repo: RepoState; now: number }) {
  const finished = repo.tasks.filter((t) => t.finished);
  const [showAll, setShowAll] = useState(false);
  const age = (t: Task) => t.newest?.at ?? t.created_at;
  const open = repo.tasks
    .filter((t) => !t.finished)
    .sort((a, b) => Number(b.asking > 0) - Number(a.asking > 0) || age(b) - age(a));
  return (
    <section className="repo-block">
      <div className="repo-head">
        <h2>{repo.name}</h2>
        <span className="small muted">{plural(open.length, "open task")}</span>
      </div>
      {repo.error && <div className="err-msg">Cannot read this repo's store: {repo.error}</div>}
      {repo.status_error && <div className="err-msg">sb status failed here: {repo.status_error}</div>}
      {repo.pr_error && <div className="err-msg">Pull requests were not checked: {repo.pr_error}</div>}
      {(repo.comment_errors ?? []).map((e) => <div key={e} className="err-msg">{e}</div>)}
      {open.map((t) => <TaskRow key={t.id} repo={repo.id} task={t} now={now} />)}
      {repo.no_task.length > 0 && (
        <div className="card side-card">
          <h3 className="lbl">No task yet</h3>
          <span className="small muted">Your open pull requests that belong to no task.</span>
          {repo.no_task.map((p) => <NoTask key={p.url} repo={repo} p={p} />)}
        </div>
      )}
      {finished.length > 0 && (
        <div>
          <button className="btn" onClick={() => setShowAll(!showAll)}>
            {showAll ? "Hide finished" : `Show finished (${finished.length})`}
          </button>
        </div>
      )}
      {showAll && finished.map((t) => <TaskRow key={t.id} repo={repo.id} task={t} now={now} />)}
    </section>
  );
}

export function Activity({ state, repos, filter, from, focus }: {
  state: State; repos: RepoState[]; filter: string | null; from: { repo: string; task: string } | null; focus: string | null;
}) {
  useTitle("Activity");
  const shown = repos.filter((r) => r.tasks.length || r.no_task.length || r.error || r.status_error);
  return (
    <main className="activity">
      <NewTask state={state} filter={filter} from={from} focus={focus} />
      {shown.length === 0 && (
        <div className="empty">
          <h2>No tasks yet.</h2>
        </div>
      )}
      {shown.map((r) => <RepoTasks key={r.id} repo={r} now={state.now} />)}
    </main>
  );
}
