import { MutableRefObject, ReactNode, TextareaHTMLAttributes, useEffect, useLayoutEffect, useRef, useState } from "react";
import { AgentFull, Later, RepoState, Result, ago, enc, getJSON, laterHref, post, safeUrl, span, taskHref } from "./api";
import { Conversation } from "./Conversation";
import { useEscape } from "./hooks";
import { Icon } from "./marks";
import { NotThere, agentHref } from "./parts";
import { go } from "./route";
import { Dialog } from "./Window";

const SAVE_AFTER = 600;
const TRY_AGAIN = 3000;

const laterUrl = (repo: string, id: string, verb: string) => `/api/later/${enc(repo)}/${enc(id)}/${verb}`;

export const saveTyped = (repo: string, text: string, task: string | null) => post(laterUrl(repo, "-", "typed"), { text, task });

export type Quote = { agent: string; at: number | null; quote: string; why: string; on: string; entry: string | null; session: string | null; side: boolean };

/** Save selected text for later. -> why not, or null. */
export async function saveQuote(repo: string, body: Quote): Promise<string | null> {
  const r = await post(laterUrl(repo, "-", "quote"), body);
  return r.ok ? null : r.error || "It was not saved.";
}

const fresh = (x: Later) => !x.kept && !x.suggested && !x.writing;
const titleOf = (x: { title: string; text: string }) => x.title || x.text.trim().split("\n")[0] || "Untitled";

export function LaterCount({ notes }: { notes: Later[] }) {
  const n = notes.filter(fresh).length;
  return n ? <span className="cnt" title="New notes to check">{n}</span> : <span className="n">{notes.length}</span>;
}

export function LaterList({ repo, notes, now, hash }: { repo: string; notes: Later[]; now: number; hash: string }) {
  const under = (x: Later) => x.writing ? "Being written" : x.suggested ? `Suggested by ${x.agent}` : !x.kept ? "New, check it" : x.text.trim().split("\n")[0];
  return (
    <div className="scr">
      {notes.length === 0 && <div className="lab">Nothing is saved for later. Tell an agent to save something, or select text and press Later.</div>}
      {notes.map((x) => (
        <a key={x.id} href={laterHref(repo, x.id)} className={`it${laterHref(repo, x.id) === hash ? " on" : ""}`} title={titleOf(x)}>
          <span className={`gl ${x.writing ? "working" : fresh(x) ? "you" : "idle"}`} aria-hidden="true" />
          <span className="t el">{titleOf(x)}</span>
          <span className="r">{span(now - x.at)}</span>
          <span className={`s el${x.suggested && !x.writing ? " sug" : ""}`}>{under(x)}</span>
        </a>
      ))}
    </div>
  );
}

/** A box as tall as its text. */
function Tall(props: TextareaHTMLAttributes<HTMLTextAreaElement>) {
  const box = useRef<HTMLTextAreaElement>(null);
  const fit = () => {
    const el = box.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + 2}px`;
  };
  useLayoutEffect(fit, [props.value]);
  useEffect(() => {
    let width = 0;
    const sized = new ResizeObserver(([e]) => {
      if (e.contentRect.width === width) return;
      width = e.contentRect.width;
      fit();
    });
    sized.observe(box.current!);
    document.fonts?.ready.then(fit);
    return () => sized.disconnect();
  }, []);
  return <textarea ref={box} {...props} />;
}

type Words = { title: string; text: string };

/** What is in the boxes. It is what was typed here until the page has read back that it was saved. */
function useWords(repo: string, note: Later) {
  const key = `sb:${repo}:later:${note.id}`;
  const url = laterUrl(repo, note.id, "edit");
  const [typed, setTyped] = useState<Words | null>(() => {
    const { rev, ...kept } = JSON.parse(localStorage.getItem(key) || "{}");
    return rev === note.rev ? kept : null;
  });
  const [error, setError] = useState<string | null>(null);
  const unsaved = useRef<Words | null>(typed);
  const rev = useRef<number | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const sending = useRef<Promise<boolean> | null>(null);
  const left = useRef(false);
  const store = (next: Words) => localStorage.setItem(key, JSON.stringify({ ...next, rev: Math.max(note.rev, rev.current ?? 0) }));
  const save = (): Promise<boolean> => {
    clearTimeout(timer.current);
    if (sending.current) return sending.current.then((ok) => (ok && unsaved.current ? save() : ok));
    const words = unsaved.current;
    if (!words) return Promise.resolve(true);
    sending.current = post(url, words).then((r) => {
      sending.current = null;
      setError(r.ok ? null : r.error || "no answer");
      if (!r.ok) {
        if (!left.current) timer.current = setTimeout(save, TRY_AGAIN);
        return false;
      }
      rev.current = (r.result as { rev: number }).rev;
      if (unsaved.current === words) {
        unsaved.current = null;
        localStorage.removeItem(key);
      } else store(unsaved.current!);
      return true;
    });
    return sending.current;
  };
  const latest = useRef(save);
  latest.current = save;
  useEffect(() => {
    left.current = false;
    if (unsaved.current) latest.current();
    const leave = () => {
      if (unsaved.current) post(url, unsaved.current, true);
    };
    window.addEventListener("pagehide", leave);
    return () => {
      window.removeEventListener("pagehide", leave);
      left.current = true;
      latest.current();
    };
  }, []);
  useEffect(() => {
    if (!unsaved.current && !sending.current && rev.current !== null && note.rev >= rev.current) setTyped(null);
  }, [note.rev, typed, error]);
  const words = typed ?? { title: note.title, text: note.text };
  return {
    words, save, error,
    type: (part: Partial<Words>) => {
      const next = { ...words, ...part };
      unsaved.current = next;
      store(next);
      setTyped(next);
      clearTimeout(timer.current);
      timer.current = setTimeout(save, SAVE_AFTER);
    },
  };
}

/** The text an issue starts from: the note without his words, the questions and his answers. */
const forIssue = ({ title, text }: Words) => {
  const parts = text.trim().split(/\n\s*\n/);
  const asks = parts.findIndex((p) => p.startsWith("Question for you"));
  let quoting = false;
  const his = (p: string) => {
    const said = quoting || /\byou (said|added|answered|wrote)\b/i.test(p);
    if (said && (p.match(/["\u201c\u201d]/g)?.length ?? 0) % 2) quoting = !quoting;
    return said;
  };
  return [title, ...parts.slice(0, asks < 0 ? undefined : asks).filter((p) => !his(p))].join("\n\n");
};

function IssueWindow({ words, file, onClose }: { words: Words; file: (text: string) => Promise<string | null>; onClose: () => void }) {
  const [text, setText] = useState(() => forIssue(words));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const create = async () => {
    setBusy(true);
    setError(await file(text));
    setBusy(false);
  };
  return (
    <Dialog title="Make it a GitHub issue" onClose={onClose} foot={
      <>
        <button className="b p" disabled={busy || !text.trim()} onClick={create}>Create issue</button>
        <button className="b" onClick={onClose}>Cancel</button>
      </>
    }>
      <textarea rows={12} aria-label="Issue" value={text} onChange={(e) => setText(e.target.value)} />
      <p className="q">The first line is the title. The issue is public, so what you said and the saved files are left out.</p>
      {error && <p className="bad" role="alert">{error}</p>}
    </Dialog>
  );
}

type Saved = Later["files"][number];

function SavedFile({ repo, file, onClose }: { repo: string; file: Saved; onClose: () => void }) {
  const [got, setGot] = useState<{ kind: string; text?: string; path: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    getJSON<{ kind: string; path: string }>(`/api/file?repo=${enc(repo)}&path=${enc(file.path!)}`).then(setGot, (e) => setError(e.message));
  }, []);
  return (
    <Dialog title={file.name} onClose={onClose} foot={<button className="b" onClick={onClose}>Close</button>}>
      {error ? <p className="bad">{error}</p>
        : !got ? <p className="q">Loading</p>
        : got.text !== undefined ? <pre className="raw">{got.text}</pre>
        : got.kind === "image" ? <img className="pic" alt={file.name} src={`/api/raw/${enc(repo)}${got.path.split("/").map(enc).join("/")}`} />
        : <p className="q">This file is not text, so it is not shown. It is at {got.path}.</p>}
    </Dialog>
  );
}

/** The conversation as it was saved, for when the agent's own is gone. */
function SavedConversation({ repo, note, onClose }: { repo: string; note: Later; onClose: () => void }) {
  const agent = { name: note.agent, created_at: note.agent_at, waiting: [], herdr: null, menu: false, closed: true } as unknown as AgentFull;
  return (
    <Dialog wide title="Conversation" onClose={onClose} foot={<button className="b" onClick={onClose}>Close</button>}>
      <Conversation repo={repo} agent={agent} terminal={null} side={{ url: `/api/later/${enc(repo)}/${note.id}?saved=1`, id: "" }} />
    </Dialog>
  );
}

/** One note, open on the right. `back` is where Esc and removing it go. */
export function LaterNote({ repo, id, now, back }: { repo: RepoState; id: string; now: number; back: string }) {
  useEscape(() => go(back));
  const known = useRef<Later>();
  const acting = useRef(false);
  const listed = repo.later.find((x) => x.id === id);
  if (listed) known.current = listed;
  const note = listed ?? (acting.current && known.current?.id === id ? known.current : undefined);
  if (!note) return <NotThere what="That note is not in Later." />;
  return <Note key={id} repo={repo.id} note={note} now={now} back={back} acting={acting} />;
}

/** `acting` keeps a note on the page while what was pressed takes it off the list. */
function Note({ repo, note, now, back, acting }: { repo: string; note: Later; now: number; back: string; acting: MutableRefObject<boolean> }) {
  const { words, type, save, error: unsaved } = useWords(repo, note);
  const [say, setSay] = useState("");
  const [files, setFiles] = useState(false);
  const [doing, setDoing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<Saved | "issue" | null>(null);
  const asked = useRef(note.changes);
  useEffect(() => {
    if (doing === "change" && note.changes > asked.current) setDoing(null);
  }, [note.changes, doing]);
  useEffect(() => {
    if (note.unchanged) setSay((was) => was || note.unchanged!);
  }, [note.unchanged, note.changes]);
  const writing = note.writing || doing === "change";
  const off = writing || Boolean(doing);
  const act = async (verb: string, body = {}): Promise<Result> => {
    acting.current = true;
    setDoing(verb);
    setError(null);
    const r = (await save()) ? await post(laterUrl(repo, note.id, verb), body) : { ok: false, error: "Your changes could not be saved, so nothing was done." };
    if (!r.ok || verb !== "change") setDoing(null);
    if (!r.ok) setError(r.error || "That did not work.");
    if (!r.ok || verb === "keep" || verb === "change") acting.current = false;
    return r;
  };
  const change = async () => {
    asked.current = note.changes;
    if (say.trim() && !off && (await act("change", { say: say.trim() })).ok) setSay("");
  };
  const start = async (verb: "start" | "talk") => {
    const r = await act(verb);
    const task = r.ok && (r.result as { task: string | null }).task;
    if (r.ok) go(task ? taskHref(repo, task) : back);
  };
  const remove = async () => {
    if ((await act("remove")).ok) go(back);
  };
  const from = note.agent && agentHref(repo, note.agent, note.agent_at, "conversation", note.task ?? undefined, null, note.entry ?? undefined);
  const openFile = async (f: Saved) => {
    if (f.kind !== "conversation") return setOpen(f);
    const has = await getJSON<{ file: string | null }>(`/api/agent/${enc(repo)}/${enc(note.agent!)}/conversation?at=${note.agent_at}&before=1`).then((r) => r.file, () => null);
    if (has) go(from!);
    else setOpen(f);
  };
  const buttons: [string, string, () => void][] = note.kept
    ? [["start", "Start", () => start("start")], ["talk", "Talk first", () => start("talk")], ["issue", "GitHub issue", () => setOpen("issue")], ["remove", "Remove", remove]]
    : [["keep", "Keep", () => act("keep")], ["remove", "Remove", remove]];
  const row = (f: Saved): ReactNode => <><span className="el">{f.name}</span><span className="sp" /><span className="q el">{f.line}</span></>;
  return (
    <section className="card opened" aria-label="Note">
      <div className="scr">
        <div className={`ce note${writing ? " busy" : ""}`}>
          <Tall className="txt ttl" rows={1} aria-label="Title" readOnly={off} value={words.title}
            onChange={(e) => type({ title: e.target.value.replace(/\n/g, " ") })} onKeyDown={(e) => e.key === "Enter" && e.preventDefault()} />
          <div className="of">
            <span>
              {note.suggested ? "Suggested by" : "From"} {from ? <a className="lk" href={from}>{note.agent}</a> : "you"}, {ago(now, note.at)}
            </span>
            {note.files.length > 0 && (
              <button className="lk" aria-expanded={files} onClick={() => setFiles(!files)}>{note.files.length === 1 ? "1 thing" : `${note.files.length} things`} saved with it</button>
            )}
            {unsaved && <span className="bad" role="alert">Not saved yet: {unsaved}</span>}
          </div>
          {files && (
            <div className="saved">
              {note.files.map((f, i) => f.url
                ? <a key={i} className="agr" href={safeUrl(f.url) || "#"} target="_blank" rel="noopener noreferrer">{row(f)}</a>
                : <button key={i} className="agr" onClick={() => openFile(f)}>{row(f)}</button>)}
            </div>
          )}
          <Tall className="txt" rows={3} aria-label="Note" readOnly={off} value={words.text} onChange={(e) => type({ text: e.target.value })} />
        </div>
      </div>
      <div className="ftb">
        <div className="ce note">
          <div className="say1">
            <input className="fi" aria-label="Say what to change" placeholder="Type in the note, or say what to change here" disabled={off} value={say}
              onChange={(e) => setSay(e.target.value)} onKeyDown={(e) => e.key === "Enter" && !e.nativeEvent.isComposing && change()} />
            <button className="b" disabled={off} onClick={change}>Change it</button>
          </div>
          <div className="bs">
            {buttons.map(([key, label, press], i) => <button key={key} className={`b${i ? "" : " p"}`} disabled={off} onClick={press}>{label}</button>)}
            {(doing === "start" || doing === "talk") && <span className="q" role="status">Starting</span>}
            {error && <span className="bad" role="alert">{error}</span>}
          </div>
        </div>
      </div>
      {open === "issue" && (
        <IssueWindow words={words} onClose={() => setOpen(null)} file={async (text) => {
          const r = await act("issue", { text });
          if (r.ok) go(back);
          return r.ok ? null : r.error || "It was not created.";
        }} />
      )}
      {open && open !== "issue" && (open.kind === "conversation"
        ? <SavedConversation repo={repo} note={note} onClose={() => setOpen(null)} />
        : <SavedFile repo={repo} file={open} onClose={() => setOpen(null)} />)}
    </section>
  );
}

/** What was done last in Later, above the New task box. */
export function LaterLine({ repo, line, hide, giveBack }: { repo: string; line: NonNullable<RepoState["later_line"]>; hide: () => void; giveBack: (text: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const undo = async () => {
    setBusy(true);
    const r = await post(laterUrl(repo, line.id, "undo"));
    setBusy(false);
    if (!r.ok) return setError(r.error || "It could not be undone.");
    if (line.undo === "saved") giveBack((r.result as { text: string }).text);
    if (line.undo === "removed" || line.undo === "started") go(laterHref(repo, line.id));
  };
  return (
    <div className="job">
      <span>{line.lead}{line.title && <b>{line.title}</b>}{line.tail}</span>
      {error && <span className="bad" role="alert">{error}</span>}
      <span className="jb">
        {line.undo && <button className="lk" disabled={busy} onClick={undo}>Undo</button>}
        <button className="ex" onClick={hide} aria-label="Hide this line" title="Hide"><Icon name="close" /></button>
      </span>
    </div>
  );
}
