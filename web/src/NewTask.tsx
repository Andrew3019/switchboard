import { ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Job, RepoState, Request, State, ago, enc, post, safeUrl, taskHref, taskName } from "./api";
import { useDraft, useStored } from "./hooks";
import { Icon } from "./marks";
import { questionHref } from "./Needs";
import { PickTask } from "./PickTask";

type Pending = { id: string; repo: string; text: string; at: number; error?: string; back?: boolean };
export type From = { repo: string; task: string } | null;

const NOT_STARTED = 10;
const CALLS = { retry: "go-on", send: "go-on", worker: "worker", undo: "undo" };
const LABELS = { retry: "Try again", send: "Send again", worker: "Start a worker with this text", undo: "Undo" };

const Hide = ({ onClick }: { onClick: () => void }) => (
  <button className="ex" onClick={onClick} aria-label="Hide this line" title="Hide"><Icon name="close" /></button>
);

function CopyText({ text }: { text: string }) {
  const [done, setDone] = useState(false);
  return (
    <button className="lk" onClick={() => navigator.clipboard.writeText(text).then(() => setDone(true))}>
      {done ? "Copied" : "Copy text"}
    </button>
  );
}

function RequestLines({ x, repo, now, draft, giveBack, onDismiss }: {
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
    else {
      free();
      setError(r.error || "that did not work");
    }
    return r.ok;
  };
  const press = async (verb: keyof typeof CALLS, job?: Job) => {
    if ((await call(CALLS[verb], { job: job?.n }, job?.n)) && verb === "undo") giveBack(x.text);
  };
  const q = x.question && repo.questions.find((q) => q.id === x.question!.id);
  if (q) {
    return (
      <div className="job">
        <span>Your last request needs an answer.</span>
        <span className="jb"><a className="lk" href={questionHref(repo.id, q)}>Open</a></span>
      </div>
    );
  }
  const stopped = x.state === "failed" || x.jobs.some((j) => ["failed", "undone"].includes(j.state));
  const copy = stopped && draft !== x.text && x.text && <CopyText text={x.text} />;
  const hide = x.state !== "starting" && <Hide onClick={onDismiss} />;
  const below: ReactNode = (
    <span className="jb">
      {x.can.map((c) => (
        <button key={c} className="lk" disabled={busy()} onClick={() => (c === "task" ? setPicking(true) : press(c))}>
          {c === "task" ? "Send to a task" : LABELS[c]}
        </button>
      ))}
      {copy}
      {hide}
    </span>
  );
  const ownLine = !x.jobs.length || x.can.length > 0 || Boolean(copy);
  return (
    <>
      {x.jobs.map((j, i) => (
        <div key={j.n} className="job">
          <span>
            {j.lead}
            {j.task && <a className="lk" href={taskHref(repo.id, j.task.id)}>{taskName(j.task)}</a>}
            {j.tail}
            {j.links.map((url) => (
              <span key={url}> Still on GitHub: <a className="lk" href={safeUrl(url) || "#"} target="_blank" rel="noopener noreferrer">{url}</a></span>
            ))}
            <span className="q"> {j.detail ? `${j.detail} ` : ""}{ago(now, x.at)}</span>
          </span>
          <span className="jb">
            {j.can.filter((c) => c !== "undo" || now < (j.undo_until || 0)).map((c) => (
              <button key={c} className="lk" disabled={busy(j.n)} onClick={() => press(c, j)}>{LABELS[c]}</button>
            ))}
            {!ownLine && i === 0 && hide}
          </span>
        </div>
      ))}
      {ownLine && (
        <div className="job">
          {x.note && <b>{x.note}</b>}
          {x.text && <span className="q typed">You typed: {x.text}</span>}
          {below}
        </div>
      )}
      {error && <div className="job bad" role="alert">{error}</div>}
      {picking && (
        <PickTask
          title="Send your text to"
          tasks={repo.tasks}
          onPick={async (task) => ((await call("to", { task })) ? null : "It could not be sent.")}
          onClose={() => setPicking(false)}
        />
      )}
    </>
  );
}

/** Where a person says what they want. Its repo follows the selected task until the first character. */
export function NewTask({ state, from, focus }: { state: State; from: From; focus: string | null }) {
  const now = state.now;
  const [text, setText] = useDraft("sb:new");
  const [pending, setPending] = useStored<Pending[]>("sb:new:pending", []);
  const [dismissed, setDismissed] = useStored<string[]>("sb:new:dismissed", []);
  const [held, setHeld] = useStored<From>("sb:new:from", null);
  const [picked, setPicked] = useState<string | null>(null);
  const [lastRepo, setLastRepo] = useStored<string | null>("sb:new:repo", null);
  const last = useRef(0);
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => setPicked(null), [from?.repo, from?.task]);
  useEffect(() => {
    if (focus) box.current?.focus();
  }, [focus]);
  useLayoutEffect(() => {
    const el = box.current!;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + 2}px`;
  }, [text]);

  const newest = state.repos
    .flatMap((r) => r.tasks.map((t) => ({ id: r.id, at: t.created_at })))
    .sort((a, b) => b.at - a.at)[0];
  const base = text && held ? held : from;
  const repo = [text && held ? null : picked, base?.repo, lastRepo, newest?.id].find((id) => state.repos.some((r) => r.id === id)) || "";
  const hint = base && base.repo === repo ? state.repos.find((r) => r.id === repo)?.tasks.find((t) => t.id === base.task) : undefined;

  const saved = new Set(state.repos.flatMap((r) => r.requests.map((x) => x.id)));
  const waiting = pending.filter((p) => !saved.has(p.id));
  const failed = (p: Pending) => Boolean(p.error) || now > p.at + NOT_STARTED;
  useEffect(() => {
    const back = waiting.find((p) => failed(p) && !p.back);
    if (back && !text) write(back.text);
    if (back || waiting.length !== pending.length) setPending(waiting.map((p) => (p === back ? { ...p, back: true } : p)));
  }, [state]);

  function write(next: string) {
    if (!text && next) setHeld({ repo, task: hint?.id ?? "" });
    setText(next);
  }

  async function start() {
    if (!repo || Date.now() - last.current < 1000) return;
    last.current = Date.now();
    const p: Pending = { id: crypto.randomUUID(), repo, text, at: Math.floor(Date.now() / 1000) };
    setPending((all) => [p, ...all]);
    setText("");
    setHeld(null);
    setLastRepo(repo);
    const r = await post(`/api/new/${enc(repo)}/${p.id}/start`, { text: p.text, task: hint?.id });
    if (!r.ok) setPending((all) => all.map((x) => (x.id === p.id ? { ...x, error: r.error || "no answer" } : x)));
  }

  const shown = state.repos
    .flatMap((repo) => repo.requests.map((x) => ({ x, repo })))
    .filter(({ x }) => x.question || !dismissed.includes(x.id))
    .sort((a, b) => b.x.at - a.x.at);
  return (
    <section className="card nt" aria-label="New task">
      {(waiting.length > 0 || shown.length > 0) && (
        <div className="jobs scr" role="status">
          {waiting.map((p) => (
            <div key={p.id} className="job">
              <span className={failed(p) ? "" : "q"}>
                {failed(p) ? <><b className="bad">Did not start in {p.repo}.</b> {p.error}</> : `Starting in ${p.repo}`}
              </span>
              {p.text && <span className="q typed">You typed: {p.text}</span>}
              {failed(p) && (
                <span className="jb">
                  {p.text && text !== p.text && <CopyText text={p.text} />}
                  <Hide onClick={() => setPending((all) => all.filter((x) => x.id !== p.id))} />
                </span>
              )}
            </div>
          ))}
          {shown.map(({ x, repo }) => (
            <RequestLines
              key={x.id}
              x={x}
              repo={repo}
              now={now}
              draft={text}
              giveBack={(t) => !localStorage.getItem("sb:new") && write(t)}
              onDismiss={() => setDismissed((all) => [x.id, ...all].slice(0, 200))}
            />
          ))}
        </div>
      )}
      <textarea
        ref={box}
        rows={2}
        value={text}
        aria-label="What do you want done?"
        placeholder="What do you want done?"
        title={hint ? `sb is told you came from ${taskName(hint)}` : undefined}
        onChange={(e) => write(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            if (text.trim() && !e.repeat) start();
          }
        }}
      />
      <div className="bs">
        <button className={`b${text.trim() ? " p" : ""}`} disabled={!repo} onClick={(e) => (text.trim() || e.detail > 0) && start()}>
          {text.trim() ? "Start" : "Start empty agent"}
        </button>
        <span className="sp" />
        <select
          className="repo"
          aria-label="Repo for the new task"
          value={repo}
          onChange={(e) => (text ? setHeld({ repo: e.target.value, task: e.target.value === from?.repo ? from.task : "" }) : setPicked(e.target.value))}
        >
          {!repo && <option value="">Choose a repo</option>}
          {state.repos.map((r) => <option key={r.id} value={r.id}>{r.id}</option>)}
        </select>
      </div>
    </section>
  );
}
