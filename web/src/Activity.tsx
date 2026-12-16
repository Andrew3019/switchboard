import { useEffect, useState } from "react";
import { Entry, PR, RepoState, Stage, State, Task, TaskPR, ago, enc, getJSON, post, safeUrl, span, taskName } from "./api";
import { TreeList } from "./Tree";
import { MessageBox } from "./Agent";
import { LinkItem } from "./NeedsYou";

type Preview = {
  closing: string[];
  refused: [string, string][];
  questions: { id: number; asker: string; target: string; body: string }[];
  work: { worktree: string; uncommitted: number; unpushed: number }[];
  prs: { url: string; number: number; title: string | null }[];
};

const ACTIVITY = {
  "needs you": { text: "Needs you", color: "var(--amber)" },
  working: { text: "Working", color: "var(--green)" },
  stuck: { text: "Stuck", color: "var(--red)" },
  idle: { text: "Idle", color: "var(--grey)" },
  finished: { text: "Finished", color: "var(--grey)" },
};

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

function StageTag({ stage }: { stage: Stage | null | undefined }) {
  return stage ? <span className={`stage ${stage.toLowerCase().replace(" ", "-")}`}>{stage}</span> : null;
}

const setWhen = (now: number, at: number | null | undefined, assumed: boolean | undefined) =>
  assumed ? "stage assumed" : at ? `set ${ago(now, at)}` : null;

function EntryLine({ x, now, several }: { x: Entry; now: number; several: boolean }) {
  return (
    <div className="entry">
      <span className="small muted" title={new Date(x.at * 1000).toLocaleString()}>{ago(now, x.at)}</span>
      <div className="wrap">
        {x.named && <span className="mono">{x.agent}: </span>}
        {x.kind === "question" && "Asked you: "}
        {x.text || "Stage changed"} <StageTag stage={x.stage} />
        {several && x.pr && <span className="small muted"> {x.pr.title || x.pr.url}</span>}
        {x.answer && <div className="muted">You answered: {x.answer}</div>}
        {x.more && <div className="more muted">{x.more}</div>}
      </div>
    </div>
  );
}

function Timeline({ repo, task, now }: { repo: string; task: Task; now: number }) {
  const [all, setAll] = useState(false);
  const [entries, setEntries] = useState<Entry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const newest = task.timeline[0]?.id;
  useEffect(() => {
    if (!all) return;
    getJSON<{ entries: Entry[] }>(`/api/task/${enc(repo)}/${enc(task.id)}/timeline`).then(
      (r) => {
        setEntries(r.entries);
        setError(null);
      },
      (e) => setError(e.message),
    );
  }, [all, repo, task.id, task.entries, task.helper_reports, newest]);
  if (task.entries + task.helper_reports === 0) return null;
  const several = task.prs.length > 1;
  const line = (x: Entry) => <EntryLine key={`${x.id}-${x.text}`} x={x} now={now} several={several} />;
  const own = all && entries ? entries.filter((x) => !x.helper) : task.timeline;
  const helpers = all && entries ? entries.filter((x) => x.helper) : [];
  const more = task.entries > task.timeline.length || task.helper_reports > 0;
  return (
    <div className="field">
      <div className="lbl">Timeline</div>
      {own.map(line)}
      {helpers.length > 0 && (
        <details className="helpers">
          <summary>{plural(helpers.length, "helper report")}</summary>
          {helpers.map(line)}
        </details>
      )}
      {error && <div className="err-msg">{error}</div>}
      {more && (
        <div>
          <button className="btn small-btn" aria-expanded={all} onClick={() => setAll(!all)}>
            {all
              ? "Show the newest"
              : `Show all ${task.entries}${task.helper_reports ? `, with ${plural(task.helper_reports, "helper report")}` : ""}`}
          </button>
        </div>
      )}
    </div>
  );
}

function PrLine({ p, now }: { p: TaskPR; now: number }) {
  const parts =
    p.state === "open"
      ? [p.draft ? "draft" : "open", p.review, p.checks, p.waiting_merge && "waiting on your merge",
         p.no_summary && "no summary yet", p.stage && setWhen(now, p.stage_at, p.stage_assumed)]
      : [p.state === "closed" ? "Closed, not merged" : p.state, p.ended_at && ago(now, p.ended_at)];
  if (p.unchecked) parts.push("not checked: GitHub did not answer");
  return (
    <div className="pr">
      <StageTag stage={p.stage} />
      <a href={safeUrl(p.url) || "#"} target="_blank" rel="noopener noreferrer" className="strong">
        {p.title || p.url}
      </a>
      <span className="small muted">{parts.filter(Boolean).join(" · ")}</span>
    </div>
  );
}

function CloseConfirm({ repo, task, onCancel }: { repo: string; task: Task; onCancel: () => void }) {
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
            {preview.closing.length ? `: ${preview.closing.join(", ")}` : ""}. Their transcripts stay, and sb restore can bring them back.
          </li>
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
            const r = await post(`${url}/close`);
            setBusy(false);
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

function Rename({ repo, task, onDone }: { repo: string; task: Task; onDone: () => void }) {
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

function PickTask({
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

type Mode = "none" | "message" | "focus" | "rename" | "move" | "close";

function TaskCard({ repo, task, now }: { repo: RepoState; task: Task; now: number }) {
  const [mode, setMode] = useState<Mode>("none");
  const [picked, setPicked] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const toggle = (m: Mode) => {
    setPicked(null);
    setNote(null);
    setMode(mode === m ? "none" : m);
  };
  const focus = async (name: string) => {
    const r = await post(`/api/agent/${enc(repo.id)}/${enc(name)}/focus`);
    setNote(r.ok ? `Focused ${name} in herdr.` : r.error || "focus failed");
    setMode("none");
  };
  const only = task.roots.length === 1 ? task.roots[0] : null;
  const target = only || picked;
  const pill = ACTIVITY[task.activity];
  const closed = task.nodes.filter((n) => n.closed).length;
  const anchor = `t-${repo.id}-${task.id}`;
  return (
    <article className="card task" id={anchor}>
      <div className="row baseline">
        <h3 className="ttitle">{taskName(task)}</h3>
        <StageTag stage={task.stage?.stage} />
        {task.activity === "needs you" ? (
          <a href="#/needs" className="pill amber">Needs you</a>
        ) : (
          <span className="pill" style={{ color: pill.color }}>{pill.text}</span>
        )}
        <span className="small muted">
          {[
            task.stage?.stage && setWhen(now, task.stage.at, task.stage.assumed),
            ...(task.stage?.counts ?? []).map((c) => `${c.n} ${c.stage.toLowerCase()}`),
            task.finished ? `finished ${ago(now, task.finished_at)}` : `started ${span(now - task.created_at)} ago`,
          ].filter(Boolean).join(", ")}
        </span>
      </div>
      {task.questions.filter((q) => q.target === "human").map((q) => (
        <div key={q.id} className="field">
          <div className="lbl">Waiting on you</div>
          <a href={`#/needs?at=q-${enc(repo.id)}-${q.id}`}>{q.body}</a>
        </div>
      ))}
      {task.unchecked && (
        <div className="small warn-text">Not checked: GitHub has not answered, so this task stays on the list.</div>
      )}
      <div className="field">
        <div className="lbl">Pull requests</div>
        {task.prs.length === 0 ? (
          <span className="small muted">None yet</span>
        ) : (
          task.prs.map((p) => <PrLine key={p.url} p={p} now={now} />)
        )}
      </div>
      {task.issues.length > 0 && (
        <div className="field">
          <div className="lbl">Issues</div>
          <div className="links">
            {task.issues.map((x) => <LinkItem key={x.target} link={{ ...x, kind: "url" }} repo={repo.id} back={anchor} />)}
          </div>
        </div>
      )}
      {task.files.length > 0 && (
        <div className="field">
          <div className="lbl">Files</div>
          <div className="links">
            {task.files.map((x) => <LinkItem key={x.target} link={{ ...x, kind: "file" }} repo={repo.id} back={anchor} />)}
          </div>
        </div>
      )}
      <Timeline repo={repo.id} task={task} now={now} />
      <details className="agents">
        <summary>
          {plural(task.nodes.length, "agent")}{closed ? `, ${closed} closed` : ""}
        </summary>
        <TreeList nodes={task.nodes} now={now} detail={true} />
      </details>
      {(mode === "message" || mode === "focus") && !target && (
        <div className="field">
          <div className="lbl">{mode === "message" ? "Message which agent?" : "Focus which agent?"}</div>
          <div className="row">
            {task.roots.map((name) => (
              <button key={name} className="btn mono" onClick={() => (mode === "focus" ? focus(name) : setPicked(name))}>
                {name}
              </button>
            ))}
          </div>
        </div>
      )}
      {mode === "message" && target && <MessageBox repo={repo.id} name={target} onDone={() => toggle("message")} />}
      {mode === "rename" && <Rename repo={repo.id} task={task} onDone={() => setMode("none")} />}
      {mode === "move" && (
        <PickTask
          id={`move-${anchor}`}
          label="Move everything in this task into"
          action="Move"
          tasks={repo.tasks.filter((t) => t.id !== task.id)}
          onPick={async (to) => {
            const r = await post(`/api/task/${enc(repo.id)}/${enc(task.id)}/move`, { to });
            return r.ok ? null : r.error || "move failed";
          }}
          onCancel={() => setMode("none")}
        />
      )}
      {mode === "close" && <CloseConfirm repo={repo.id} task={task} onCancel={() => setMode("none")} />}
      <div className="row">
        {task.roots.length > 0 && (
          <>
            <button
              className="btn"
              title="Moves focus inside herdr. It cannot bring the terminal window to the front."
              onClick={() => (only ? focus(only) : toggle("focus"))}
            >
              Focus in herdr
            </button>
            <button className="btn" onClick={() => toggle("message")}>Message</button>
          </>
        )}
        <button className="btn" onClick={() => toggle("rename")}>Rename</button>
        <button className="btn" onClick={() => toggle("move")}>Move into another task</button>
        {mode !== "close" && !task.finished && (
          <button className="btn danger push-left" onClick={() => toggle("close")}>Close task</button>
        )}
      </div>
      {note && <div className="small muted">{note}</div>}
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
        <a href={safeUrl(p.url) || "#"} target="_blank" rel="noopener noreferrer" className="strong">{p.title}</a>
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

function RepoTasks({ repo, now, at }: { repo: RepoState; now: number; at: string | null }) {
  const finished = repo.tasks.filter((t) => t.finished);
  const [showAll, setShowAll] = useState(finished.some((t) => at === `t-${repo.id}-${t.id}`));
  const open = repo.tasks.filter((t) => !t.finished);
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
      {open.map((t) => <TaskCard key={t.id} repo={repo} task={t} now={now} />)}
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
      {showAll && finished.map((t) => <TaskCard key={t.id} repo={repo} task={t} now={now} />)}
    </section>
  );
}

export function Activity({ state, repos, at }: { state: State; repos: RepoState[]; at: string | null }) {
  const shown = repos.filter((r) => r.tasks.length || r.no_task.length || r.error || r.status_error);
  return (
    <main className="activity">
      {shown.length === 0 && (
        <div className="empty">
          <h2>No tasks yet.</h2>
        </div>
      )}
      {shown.map((r) => <RepoTasks key={r.id} repo={r} now={state.now} at={at} />)}
    </main>
  );
}
