import { ReactNode, useEffect, useRef, useState } from "react";
import { Job, RepoState, Request, State, ago, enc, post, safeUrl, taskHref, taskName } from "./api";
import { useDraft, useStored } from "./hooks";
import { LaterLine, saveTyped } from "./Later";
import { Icon } from "./marks";
import { questionHref } from "./Needs";
import { GrowWithPictures, typed } from "./parts";
import { PickTask } from "./PickTask";

type Pending = { id: string; repo: string; task: string; text: string; at: number; error?: string; back?: boolean };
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
            {j.destination && <a className="lk" href={`/${j.destination}`}>Open it</a>}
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
          {x.text && <span className="q typed">{typed(x)}: {x.text}</span>}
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

export function NewTask({ state, from, focus }: { state: State; from: From; focus: string | null }) {
  const now = state.now;
  const repo = state.repos[0].id;
  const key = `sb:${repo}:new`;
  const [text, setText] = useDraft(key);
  const [pending, setPending] = useStored<Pending[]>(`${key}:pending`, []);
  const [hidden, setHidden] = useStored(`${key}:hidden`, 0);
  const [hiddenLine, setHiddenLine] = useStored(`${key}:hidden-later`, 0);
  const [failedLater, setFailedLater] = useState<string | null>(null);
  const [held, setHeld] = useStored<From>(`${key}:from`, null);
  const last = useRef(0);
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (focus) box.current?.focus();
  }, [focus]);

  const base = text && held ? held : from;
  const hint = state.repos[0].tasks.find(t => t.id === base?.task);

  const saved = new Set(state.repos.flatMap((r) => r.requests.map((x) => x.id)));
  const waiting = pending.filter((p) => !saved.has(p.id));
  const failed = (p: Pending) => Boolean(p.error) || now > p.at + NOT_STARTED;
  useEffect(() => {
    const back = !text && waiting.find((p) => failed(p) && !p.back);
    if (back) write(back.text, { repo: back.repo, task: back.task });
    if (back || waiting.length !== pending.length) setPending(waiting.map((p) => (p === back ? { ...p, back: true } : p)));
  }, [state]);

  function write(next: string, startedFrom?: From) {
    if (!text && next) setHeld(startedFrom ?? { repo, task: hint?.id ?? "" });
    setText(next);
  }

  async function start() {
    if (!repo || Date.now() - last.current < 1000) return;
    last.current = Date.now();
    const p: Pending = { id: crypto.randomUUID(), repo, task: hint?.id ?? "", text, at: Math.floor(Date.now() / 1000) };
    setPending((all) => [p, ...all.filter((x) => !x.back)]);
    setText("");
    setHeld(null);
    const r = await post(`/api/new/${enc(repo)}/${p.id}/start`, { text: p.text, task: hint?.id });
    if (!r.ok) setPending((all) => all.map((x) => (x.id === p.id ? { ...x, error: r.error || "no answer" } : x)));
  }

  const withBox = (words: string) => [words, localStorage.getItem(key)].filter(Boolean).join("\n\n");

  async function later() {
    if (Date.now() - last.current < 1000) return;
    last.current = Date.now();
    const words = text;
    setText("");
    const r = await saveTyped(repo, words, hint?.id ?? null);
    setFailedLater(r.ok ? null : r.error || "no answer");
    if (r.ok) setHeld(null);
    else setText(withBox(words));
  }

  const requests = state.repos.flatMap((repo) => repo.requests.map((x) => ({ x, repo }))).sort((a, b) => a.x.at - b.x.at);
  const asked = new Map<string, typeof requests>();
  for (const r of requests) {
    const id = r.x.id.split(".")[0];
    asked.set(id, [...(asked.get(id) ?? []), r]);
  }
  const latest = [...asked.values()].pop() ?? [];
  const at = latest[0]?.x.at ?? 0;
  const unsaved = waiting.find(failed) ?? waiting.find((p) => p.at >= at);
  const line = state.repos[0].later_line;
  const lately = !unsaved && line && line.at > hiddenLine && line.at > at ? line : null;
  const shown = !unsaved && !lately && (at > hidden || latest.some(({ x }) => x.question)) ? latest : [];
  return (
    <section className="card nt" aria-label="New task">
      {(unsaved || lately || failedLater || shown.length > 0) && (
        <div className="jobs scr" role="status">
          {failedLater && <div className="job"><span><b className="bad">Not saved for later.</b> {failedLater}</span><span className="jb"><Hide onClick={() => setFailedLater(null)} /></span></div>}
          {lately && (
            <LaterLine
              key={`${lately.id} ${lately.at}`}
              repo={repo}
              line={lately}
              hide={() => setHiddenLine(lately.at)}
              giveBack={(t) => write(withBox(t))}
            />
          )}
          {unsaved && (
            <div className="job">
              <span className={failed(unsaved) ? "" : "q"}>
                {failed(unsaved) ? <><b className="bad">Did not start in {unsaved.repo}.</b> {unsaved.error}</> : `Starting in ${unsaved.repo}`}
              </span>
              {unsaved.text && <span className="q typed">You typed: {unsaved.text}</span>}
              {failed(unsaved) && (
                <span className="jb">
                  {unsaved.text && text !== unsaved.text && <CopyText text={unsaved.text} />}
                  <Hide
                    onClick={() => {
                      setPending((all) => all.filter((x) => x.id !== unsaved.id && !x.back));
                      if (at <= unsaved.at) setHidden((was) => Math.max(was, at));
                    }}
                  />
                </span>
              )}
            </div>
          )}
          {shown.map(({ x, repo }) => (
            <RequestLines
              key={x.id}
              x={x}
              repo={repo}
              now={now}
              draft={text}
              giveBack={(t) => !localStorage.getItem(key) && write(t, { repo: repo.id, task: "" })}
              onDismiss={() => setHidden(at)}
            />
          ))}
        </div>
      )}
      <GrowWithPictures
        id="new-task"
        box={box}
        value={text}
        aria-label="What do you want done?"
        placeholder="What do you want done?"
        title={hint ? `sb is told you came from ${taskName(hint)}` : undefined}
        onChange={(e) => write(e.target.value)}
        send={() => text.trim() && start()}
      />
      <div className="bs">
        <button className={`b${text.trim() ? " p" : ""}`} disabled={!repo} onClick={(e) => (text.trim() || e.detail > 0) && start()}>
          {text.trim() ? "Start" : "Start empty agent"}
        </button>
        {text.trim() && <button className="b" disabled={!repo} onClick={later}>Save for later</button>}
      </div>
    </section>
  );
}
