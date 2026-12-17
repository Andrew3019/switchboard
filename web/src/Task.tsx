import { useEffect, useRef, useState } from "react";
import { FullTask, RepoState, State, TaskPR, ago, enc, post, span, taskHref, taskName } from "./api";
import { isCommand, leaveTyped, useDraft, usePoll, useTitle } from "./hooks";
import { ActivityPill, AgentLink, LinkItem, NotThere, PullLink, StageTag, agentHref, setWhen } from "./parts";
import { QuestionCard } from "./Question";
import { CloseConfirm, PickTask, Rename } from "./TaskForms";
import { TaskTerminals } from "./Terminals";
import { Timeline } from "./Timeline";
import { TreeList } from "./Tree";

const PAGE = 50;
const ORDER = ["Clarifying", "Investigating", "Building", "In review", "Merge ready", "Done"];

/** Furthest behind first, then merged and closed ones. */
export function inOrder(prs: TaskPR[]): TaskPR[] {
  const rank = (p: TaskPR) => (p.state !== "open" ? 10 : p.stage ? ORDER.indexOf(p.stage) : 9);
  return [...prs].sort((a, b) => rank(a) - rank(b) || (b.ended_at ?? 0) - (a.ended_at ?? 0));
}

export function PullRow({ repo, p, now }: { repo: string; p: TaskPR; now: number }) {
  const said =
    p.state === "open"
      ? [p.draft && "draft", p.checks || "no checks", p.no_summary && "no summary yet",
         p.stage ? setWhen(now, p.stage_at, p.stage_assumed) : "somebody else's",
         p.approved_at && `you approved it ${ago(now, p.approved_at)}`]
      : [p.state === "closed" ? "closed, not merged" : "merged", p.state === "merged" && !p.stage && "somebody else's", p.ended_at && ago(now, p.ended_at)];
  if (p.unchecked) said.push("not checked: GitHub did not answer");
  return (
    <div className="pr">
      <StageTag stage={p.stage} />
      <PullLink repo={repo} pr={p} />
      <span className="small muted">{said.filter(Boolean).join(" · ")}</span>
    </div>
  );
}

function Message({ repo, task }: { repo: string; task: FullTask }) {
  const [text, setText] = useDraft(`sb:message:${repo}:${task.id}`);
  const [held, setHeld] = useDraft(`sb:message-to:${repo}:${task.id}`);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  if (!task.mains.length) {
    return <span className="small muted">No main agent of this task is running, so there is nobody to message.</span>;
  }
  const to = held || task.mains[0];
  const there = task.mains.includes(to);
  const id = `message-${repo}-${task.id}`;
  return (
    <div className="field">
      {task.mains.length > 1 || !there ? (
        <label className="field small">
          To
          <select value={there ? to : ""} onChange={(e) => setHeld(e.target.value)}>
            {!there && <option value="">Choose an agent</option>}
            {task.mains.map((n) => <option key={n} value={n}>{n}</option>)}
          </select>
        </label>
      ) : (
        <span className="small">To <AgentLink repo={repo} name={to} /></span>
      )}
      {!there && <span className="small warn-text">{to} is no longer running. Choose who gets this.</span>}
      <label className="lbl" htmlFor={id}>Your message</label>
      <textarea
        id={id}
        rows={3}
        value={text}
        onChange={(e) => {
          if (!held) setHeld(to);
          setText(e.target.value);
        }}
      />
      <div className="row">
        <button
          className="btn primary"
          disabled={busy || !there || !text.trim()}
          onClick={async () => {
            if (isCommand(text)) {
              leaveTyped(repo, to, text.trim());
              setText("");
              setHeld("");
              window.location.hash = agentHref(repo, to, null, "terminal");
              return;
            }
            setBusy(true);
            const r = await post(`/api/agent/${enc(repo)}/${enc(to)}/tell`, { text });
            setBusy(false);
            setMsg(r.ok ? { ok: true, text: `Sent to ${to}.` } : { ok: false, text: r.error || "failed" });
            if (r.ok) {
              setText("");
              setHeld("");
            }
          }}
        >
          {isCommand(text) ? "Type it in the terminal" : "Send"}
        </button>
      </div>
      {task.nodes.some((n) => n.name === to && n.menu) && (
        <span className="small">
          {to} is waiting at a menu, so it reads this once you <a href={agentHref(repo, to, null, "terminal")}>answer that</a>.
        </span>
      )}
      {msg && <div className={msg.ok ? "ok-msg" : "err-msg"}>{msg.text}</div>}
    </div>
  );
}

function ThisTask({ repo, task, now }: { repo: RepoState; task: FullTask; now: number }) {
  const [mode, setMode] = useState<"none" | "rename" | "move" | "close">("none");
  return (
    <section className="card side-card">
      <h2 className="lbl">This task</h2>
      <span className="small muted">
        {task.finished ? `Finished ${ago(now, task.finished_at)}` : `Started ${span(now - task.created_at)} ago`} in {repo.name}
      </span>
      <div className="row">
        <button className="btn small-btn" onClick={() => setMode("rename")}>Rename</button>
        <button className="btn small-btn" onClick={() => setMode("move")}>Move into another task</button>
        {!task.finished && <button className="btn small-btn danger" onClick={() => setMode("close")}>Close task</button>}
      </div>
      {mode === "rename" && <Rename repo={repo.id} task={task} onDone={() => setMode("none")} />}
      {mode === "move" && (
        <PickTask
          id={`move-${repo.id}-${task.id}`}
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
    </section>
  );
}

/** When this task was last looked at, which changes as the page is left and not before. */
function useSeen(key: string, now: number): number | null {
  const [seen] = useState(() => Number(localStorage.getItem(key)) || null);
  const latest = useRef(now);
  latest.current = now;
  useEffect(() => {
    const leave = () => localStorage.setItem(key, String(latest.current));
    window.addEventListener("pagehide", leave);
    return () => {
      window.removeEventListener("pagehide", leave);
      leave();
    };
  }, [key]);
  return seen;
}

function TaskBody({
  repo, task, now, at, more,
}: {
  repo: RepoState;
  task: FullTask;
  now: number;
  at: string | null;
  more: () => void;
}) {
  useTitle(taskName(task));
  const seen = useSeen(`sb:seen:${repo.id}:${task.id}`, now);
  useEffect(() => {
    if (at) document.getElementById(at)?.scrollIntoView({ block: "start" });
  }, [at]);
  const page = `task?repo=${enc(repo.id)}&id=${enc(task.id)}`;
  return (
    <main className="one">
      <div className="small muted"><a href="#/activity">Activity</a> / {repo.name}</div>
      <div className="row baseline">
        <h1 className="ptitle">{taskName(task)}</h1>
        <StageTag stage={task.stage?.stage} />
        <ActivityPill activity={task.activity} asking={task.questions.length} />
        <span className="small muted">
          {[task.stage?.stage && setWhen(now, task.stage.at, task.stage.assumed),
            ...(task.stage?.counts ?? []).map((c) => `${c.n} ${c.stage.toLowerCase()}`),
          ].filter(Boolean).join(", ")}
        </span>
      </div>
      {task.unchecked && (
        <div className="small warn-text">Not checked: GitHub has not answered, so this task stays on the list.</div>
      )}
      <div className="cols">
        <div className="col-main">
          {task.questions.map((q) => <QuestionCard key={q.id} q={q} repo={repo.id} now={now} page={page} />)}
          <section className="card side-card">
            <h2 className="lbl">Pull requests</h2>
            {task.prs.length === 0 && <span className="small muted">None yet</span>}
            {inOrder(task.prs).map((p) => <PullRow key={p.url} repo={repo.id} p={p} now={now} />)}
          </section>
          <section className="card side-card">
            <h2 className="lbl">Timeline</h2>
            <Timeline entries={task.timeline} repo={repo.id} now={now} seen={seen} whole={task.older === 0} />
            {task.older > 0 && (
              <div className="row">
                <button className="btn" onClick={more}>Show older</button>
                <span className="small muted">{task.older} more</span>
              </div>
            )}
          </section>
        </div>
        <div className="col-side">
          <section className="card side-card">
            <h2 className="lbl">Message</h2>
            <Message repo={repo.id} task={task} />
          </section>
          <section className="card side-card">
            <h2 className="lbl">Agents</h2>
            {task.nodes.length === 0 && <span className="small muted">None</span>}
            {task.nodes.length > 0 && <TreeList nodes={task.nodes} now={now} detail={true} repo={repo.id} />}
          </section>
          <section className="card side-card">
            <h2 className="lbl">Terminals</h2>
            <TaskTerminals repo={repo.id} task={task.id} nodes={task.nodes} />
          </section>
          {task.issues.length > 0 && (
            <section className="card side-card">
              <h2 className="lbl">Issues</h2>
              {task.issues.map((x) => <LinkItem key={x.target} link={{ ...x, kind: "url" }} repo={repo.id} back={page} />)}
            </section>
          )}
          {task.files.length > 0 && (
            <section className="card side-card">
              <h2 className="lbl">Files</h2>
              {task.files.map((x) => <LinkItem key={x.target} link={{ ...x, kind: "file" }} repo={repo.id} back={page} />)}
            </section>
          )}
          <ThisTask repo={repo} task={task} now={now} />
        </div>
      </div>
    </main>
  );
}

export function TaskPage({ repo, id, state, at }: { repo: string; id: string; state: State; at: string | null }) {
  const [entries, setEntries] = useState(PAGE);
  const { data, error, missing } = usePoll<{ now: number; task: FullTask }>(
    `/api/task/${enc(repo)}/${enc(id)}?entries=${entries}`, 2000,
  );
  const moved = data && data.task.id !== id ? data.task.id : null;
  useEffect(() => {
    if (moved) window.location.replace(taskHref(repo, moved));
  }, [moved, repo]);
  const inRepo = state.repos.find((r) => r.id === repo);
  if (missing || !inRepo) return <NotThere what="There is no such task." />;
  if (!data || moved) return <main className="empty">{error ? `Cannot read this task: ${error.message}` : "Loading…"}</main>;
  return <TaskBody repo={inRepo} task={data.task} now={data.now} at={at} more={() => setEntries(entries + PAGE)} />;
}
