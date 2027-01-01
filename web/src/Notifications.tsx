import { ReactNode, useEffect, useRef, useState } from "react";
import { Job, RepoState, Request, ago, enc, post, safeUrl, taskHref, taskName } from "./api";
import { putBefore, putDraft, useStored } from "./hooks";
import { LaterLine } from "./Later";
import { Icon } from "./marks";
import { questionHref } from "./Needs";
import { NOT_STARTED, Pending, Starts, failed, newKey } from "./NewTask";
import { typed } from "./parts";
import { PickTask } from "./PickTask";
import { Popup } from "./Window";

const KEPT_FOR = 86400;
const TOAST_MS = 10000;
const SEEN_MAX = 200;
const CALLS = { retry: "go-on", send: "go-on", worker: "worker", undo: "undo" };
const LABELS = { retry: "Try again", send: "Send again", worker: "Start a worker with this text", undo: "Undo" };

function CopyText({ text }: { text: string }) {
  const [done, setDone] = useState(false);
  return (
    <button className="lk" onClick={() => navigator.clipboard.writeText(text).then(() => setDone(true))}>
      {done ? "Copied" : "Copy text"}
    </button>
  );
}

function RequestLines({ x, repo, now, draft, giveBack }: {
  x: Request; repo: RepoState; now: number; draft: string; giveBack: (text: string) => void;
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
        <span>Your request needs an answer.</span>
        <span className="jb"><a className="lk" href={questionHref(repo.id, q)}>Open</a></span>
      </div>
    );
  }
  const stopped = x.state === "failed" || x.jobs.some((j) => ["failed", "undone"].includes(j.state));
  const copy = stopped && draft !== x.text && x.text && <CopyText text={x.text} />;
  const below: ReactNode = (
    <span className="jb">
      {x.can.map((c) => (
        <button key={c} className="lk" disabled={busy()} onClick={() => (c === "task" ? setPicking(true) : press(c))}>
          {c === "task" ? "Send to a task" : LABELS[c]}
        </button>
      ))}
      {copy}
    </span>
  );
  const ownLine = !x.jobs.length || x.can.length > 0 || Boolean(copy);
  return (
    <>
      {x.jobs.map((j) => (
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

function PendingLine({ p, now, draft }: { p: Pending; now: number; draft: string }) {
  const bad = failed(p, now);
  return (
    <div className="job">
      <span className={bad ? "" : "q"}>
        {bad ? <><b className="bad">Did not start in {p.repo}.</b> {p.error}</> : `Starting in ${p.repo}`}
      </span>
      {p.text && <span className="q typed">You typed: {p.text}</span>}
      {bad && p.text && draft !== p.text && <span className="jb"><CopyText text={p.text} /></span>}
    </div>
  );
}

/** `id` changes when there is something new to say about the same `key`. */
type Notice = { key: string; id: string; at: number; body: ReactNode };

function notices(repo: RepoState, now: number, { pending, setHeld, notSaved }: Starts): Notice[] {
  const box = newKey(repo.id);
  const draft = localStorage.getItem(box) || "";
  const saved = new Set(repo.requests.map((x) => x.id));
  const line = repo.later_line;
  const all: Notice[] = [
    ...repo.requests.map((x) => ({
      key: x.id, id: [x.id, x.state, ...x.jobs.map((j) => j.state)].join(" "), at: x.at,
      body: <RequestLines x={x} repo={repo} now={now} draft={draft} giveBack={(text) => {
        if (localStorage.getItem(box)) return;
        setHeld({ repo: repo.id, task: "" });
        putDraft(box, text);
      }} />,
    })),
    ...pending.filter((p) => !saved.has(p.id) && now < p.at + KEPT_FOR).map((p) => ({
      key: p.id, id: `${p.id} ${failed(p, now) ? "failed" : "starting"}`, at: p.at, body: <PendingLine p={p} now={now} draft={draft} />,
    })),
  ];
  if (line && line.did !== "started") {
    const id = `later ${line.id} ${line.at}`;
    all.push({ key: id, id, at: line.at, body: <LaterLine repo={repo.id} line={line} giveBack={(text) => putBefore(box, text)} /> });
  }
  if (notSaved) {
    const id = `not-saved ${notSaved.at}`;
    all.push({ key: id, id, at: notSaved.at, body: <div className="job"><span><b className="bad">Not saved for later.</b> {notSaved.error}</span></div> });
  }
  return all.sort((a, b) => b.at - a.at);
}

/** Goes away after a while, but not while it is pointed at or used. */
function Toast({ onDone, children }: { onDone: () => void; children: ReactNode }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const end = () => {
      if (box.current!.matches(":hover, :has(:focus-visible), :has(dialog[open])")) timer = setTimeout(end, 1000);
      else onDone();
    };
    let timer = setTimeout(end, TOAST_MS);
    return () => clearTimeout(timer);
  }, []);
  return (
    <div ref={box} className="toast">
      <div>{children}</div>
      <button className="ex" onClick={onDone} aria-label="Close this notification" title="Close"><Icon name="close" /></button>
    </div>
  );
}

/** The bell in the top bar with the last day's notifications, and a toast for each new one. */
export function Notifications({ repo, now, starts }: { repo: RepoState; now: number; starts: Starts }) {
  const list = notices(repo, now, starts);
  const ids = list.map((n) => n.id);
  const [seen, setSeen] = useStored<string[]>(`sb:${repo.id}:notifications-seen`, ids);
  const known = useRef(new Set(ids));
  const [toasts, setToasts] = useState<string[]>([]);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const fresh = list.filter((n) => !known.current.has(n.id));
    fresh.forEach((n) => known.current.add(n.id));
    if (open) {
      setSeen((was) => [...was.filter((id) => !ids.includes(id)), ...ids].slice(-SEEN_MAX));
      setToasts([]);
    } else if (fresh.length) {
      setToasts((was) => [...new Set([...was, ...fresh.map((n) => n.key)])]);
    }
  }, [ids.join("\n"), open]);
  const unread = ids.filter((id) => !seen.includes(id)).length;
  return (
    <>
      <Popup
        label={<><Icon name="bell" />{unread > 0 && <i className="dot" />}</>}
        title={unread ? `Notifications, ${unread} new` : "Notifications"}
        className="tb bell"
        at="ntf"
        onOpen={setOpen}
      >
        {(close) => (
          <div className="scr" onClick={(e) => (e.target as Element).closest("a") && close()}>
            {list.length ? list.map((n) => <div key={n.key} className="ntf1">{n.body}</div>) : <p className="q">Nothing in the last day.</p>}
          </div>
        )}
      </Popup>
      <div className="toasts" role="status">
        {list.filter((n) => toasts.includes(n.key)).map((n) => (
          <Toast key={n.id} onDone={() => setToasts((was) => was.filter((key) => key !== n.key))}>{n.body}</Toast>
        ))}
      </div>
    </>
  );
}
