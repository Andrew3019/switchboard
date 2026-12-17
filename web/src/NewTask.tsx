import { ReactNode, useEffect, useRef, useState } from "react";
import { Job, RepoState, Request, State, ago, enc, post, safeUrl, taskName } from "./api";
import { useDraft, useStored } from "./hooks";
import { TaskLink } from "./parts";
import { QuestionCard } from "./Question";
import { PickTask } from "./TaskForms";

type Pending = { id: string; repo: string; text: string; at: number; error?: string; back?: boolean };

const NOT_STARTED = 10;
const CALLS = { retry: "go-on", send: "go-on", worker: "worker", undo: "undo" };
const LABELS = { retry: "Try again", send: "Send again", worker: "Start a worker with this text", undo: "Undo" };

type Press = (verb: keyof typeof CALLS, job?: Job) => void;

function JobLine({ x, job, repo, now, press, busy, children }: {
  x: Request; job: Job; repo: string; now: number; press: Press; busy: (n?: number) => boolean; children: ReactNode;
}) {
  const can = job.can.filter((c) => c !== "undo" || now < (job.undo_until || 0));
  return (
    <div className="row req-job">
      <div className="wrap">
        <div className="strong">
          {job.lead}
          {job.task && <TaskLink repo={repo} task={job.task} />}
          {job.tail}
          {job.links.map((url) => (
            <span key={url}> Still on GitHub: <a href={safeUrl(url) || "#"} target="_blank" rel="noopener noreferrer">{url}</a></span>
          ))}
        </div>
        <div className="small muted">{job.detail ? `${job.detail} ` : ""}{ago(now, x.at)}</div>
      </div>
      <div className="row push">
        {can.map((c) => (
          <button key={c} className="btn small-btn" disabled={busy(job.n)} onClick={() => press(c, job)}>{LABELS[c]}</button>
        ))}
        {children}
      </div>
    </div>
  );
}

function RequestCard({ x, repo, now, draft, giveBack, onDismiss }: {
  x: Request; repo: RepoState; now: number; draft: string; giveBack: (text: string) => void; onDismiss: () => void;
}) {
  const [pressed, setPressed] = useState<Record<string, string>>({});
  const [picking, setPicking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const stateOf = (n?: number) => (n === undefined ? x.state : x.jobs.find((j) => j.n === n)?.state) || "";
  const busy = (n?: number) => pressed[String(n)] === stateOf(n);
  const call = async (verb: string, body: object, n?: number) => {
    setError(null);
    setPressed((p) => ({ ...p, [String(n)]: stateOf(n) }));
    const free = () => setPressed(({ [String(n)]: _, ...rest }) => rest);
    const r = await post(`/api/new/${enc(repo.id)}/${x.id}/${verb}`, body);
    if (r.ok) setTimeout(free, NOT_STARTED * 1000);
    else free();
    if (!r.ok) setError(r.error || "that did not work");
    return r.ok;
  };
  const press: Press = async (verb, job) => {
    if ((await call(CALLS[verb], { job: job?.n }, job?.n)) && verb === "undo") giveBack(x.text);
  };
  const q = x.question && repo.questions.find((q) => q.id === x.question!.id);
  if (q) return <QuestionCard key={q.id} q={q} repo={repo.id} now={now} page="activity" />;
  const stopped = x.state === "failed" || x.jobs.some((j) => ["failed", "undone"].includes(j.state));
  const copy = stopped && draft !== x.text && x.text && <CopyText text={x.text} />;
  const dismiss = x.state !== "starting" && <button className="btn small-btn" onClick={onDismiss}>Dismiss</button>;
  const below = !x.jobs.length || x.can.length > 0 || Boolean(copy);
  return (
    <div className="card req">
      {x.note && <div className="strong wrap">{x.note}</div>}
      {x.jobs.map((j, i) => (
        <JobLine key={j.n} x={x} job={j} repo={repo.id} now={now} press={press} busy={busy}>
          {!below && i === 0 && dismiss}
        </JobLine>
      ))}
      {(!x.jobs.length || stopped) && x.text && <div className="small muted wrap req-text">You typed: {x.text}</div>}
      {picking && (
        <PickTask
          id={`send-${x.id}`}
          label="Send this text to"
          action="Send"
          tasks={repo.tasks}
          onPick={async (task) => ((await call("to", { task })) ? (setPicking(false), null) : "it could not be sent")}
          onCancel={() => setPicking(false)}
        />
      )}
      {below && <div className="row">
        {x.can.map((c) =>
          c === "task" ? (
            <button key={c} className="btn small-btn" disabled={busy()} onClick={() => setPicking(true)}>Send to a task</button>
          ) : (
            <button key={c} className={`btn small-btn${c === "retry" ? " primary" : ""}`} disabled={busy()} onClick={() => press(c)}>{LABELS[c]}</button>
          ),
        )}
        {copy}
        <div className="push">{dismiss}</div>
      </div>}
      {error && <div className="err-msg">{error}</div>}
    </div>
  );
}

function CopyText({ text }: { text: string }) {
  const [done, setDone] = useState(false);
  return (
    <button className="btn small-btn" onClick={() => navigator.clipboard.writeText(text).then(() => setDone(true))}>
      {done ? "Copied" : "Copy text"}
    </button>
  );
}

export function NewTask({ state, filter, from, focus }: {
  state: State; filter: string | null; from: { repo: string; task: string } | null; focus: string | null;
}) {
  const now = state.now;
  const [text, setText] = useDraft("sb:new");
  const [pending, setPending] = useStored<Pending[]>("sb:new:pending", []);
  const [dismissed, setDismissed] = useStored<string[]>("sb:new:dismissed", []);
  const [picked, setPicked] = useState<string | null>(null);
  const [lastRepo, setLastRepo] = useStored<string | null>("sb:new:repo", null);
  const last = useRef(0);
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => setPicked(null), [filter, from?.repo, from?.task]);
  useEffect(() => {
    if (focus) box.current?.focus();
  }, [focus]);

  const newest = state.repos
    .flatMap((r) => r.tasks.map((t) => ({ id: r.id, at: t.created_at })))
    .sort((a, b) => b.at - a.at)[0];
  const repo = [picked, from?.repo, filter, lastRepo, newest?.id].find((id) => state.repos.some((r) => r.id === id)) || "";
  const hint = from && from.repo === repo ? state.repos.find((r) => r.id === repo)?.tasks.find((t) => t.id === from.task) : undefined;

  const saved = new Set(state.repos.flatMap((r) => r.requests.map((x) => x.id)));
  const waiting = pending.filter((p) => !saved.has(p.id));
  const failed = (p: Pending) => Boolean(p.error) || now > p.at + NOT_STARTED;
  useEffect(() => {
    const back = waiting.find((p) => failed(p) && !p.back);
    if (back && !text) setText(back.text);
    if (back || waiting.length !== pending.length) setPending(waiting.map((p) => (p === back ? { ...p, back: true } : p)));
  }, [state]);

  async function start() {
    if (!repo || Date.now() - last.current < 1000) return;
    last.current = Date.now();
    const p: Pending = { id: crypto.randomUUID(), repo, text, at: Math.floor(Date.now() / 1000) };
    setPending((all) => [p, ...all]);
    setText("");
    setLastRepo(repo);
    if (from) window.location.hash = "#/activity";
    const r = await post(`/api/new/${enc(repo)}/${p.id}/start`, { text: p.text, task: hint?.id });
    if (!r.ok) setPending((all) => all.map((x) => (x.id === p.id ? { ...x, error: r.error || "no answer" } : x)));
  }

  const shown = state.repos
    .flatMap((repo) => repo.requests.map((x) => ({ x, repo })))
    .filter(({ x }) => x.question || !dismissed.includes(x.id))
    .sort((a, b) => b.x.at - a.x.at);
  return (
    <section className="new-task" aria-label="New task">
      <div className="card new-box">
        <textarea
          ref={box}
          rows={4}
          value={text}
          aria-label="What do you want done?"
          placeholder="What do you want done?"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
              e.preventDefault();
              if (text.trim() && !e.repeat) start();
            }
          }}
        />
        <div className="row">
          <label className="small muted" htmlFor="new-repo">Repo</label>
          <select id="new-repo" className="new-repo" value={repo} onChange={(e) => setPicked(e.target.value)}>
            {!repo && <option value="">Choose a repo</option>}
            {state.repos.map((r) => <option key={r.id} value={r.id}>{r.id}</option>)}
          </select>
          {hint && <span className="small muted wrap">From the page of {taskName(hint)}</span>}
          <button className="btn primary push" disabled={!repo} onClick={(e) => (text.trim() || e.detail > 0) && start()}>{text.trim() ? "Start" : "Start empty agent"}</button>
        </div>
      </div>
      {waiting.map((p) => (
        <div key={p.id} className="card req">
          <div className="strong">
            {failed(p) ? `Did not start in ${p.repo}${p.error ? `: ${p.error}` : ""}` : `Starting in ${p.repo}`}
          </div>
          {p.text && <div className="small muted wrap req-text">You typed: {p.text}</div>}
          {failed(p) && (
            <div className="row">
              {p.text && text !== p.text && <CopyText text={p.text} />}
              <button className="btn small-btn push" onClick={() => setPending((all) => all.filter((x) => x.id !== p.id))}>Dismiss</button>
            </div>
          )}
        </div>
      ))}
      {shown.map(({ x, repo }) => (
        <RequestCard
          key={x.id}
          x={x}
          repo={repo}
          now={now}
          draft={text}
          giveBack={(t) => !localStorage.getItem("sb:new") && setText(t)}
          onDismiss={() => setDismissed((all) => [x.id, ...all].slice(0, 200))}
        />
      ))}
    </section>
  );
}
