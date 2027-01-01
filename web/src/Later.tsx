import { MutableRefObject, TextareaHTMLAttributes, useEffect, useLayoutEffect, useRef, useState } from "react";
import { AgentFull, Later, RepoState, Result, ago, enc, getJSON, laterHref, post, safeUrl, span, taskHref } from "./api";
import { Conversation } from "./Conversation";
import { useEscape } from "./hooks";
import { Icon } from "./marks";
import { NotThere, agentHref } from "./parts";
import { go } from "./route";
import { Dialog } from "./Window";

const SAVE_AFTER = 600;
const TRY_AGAIN = 3000;
const MAIN = 3;

const laterUrl = (repo: string, id: string, verb: string) => `/api/later/${enc(repo)}/${enc(id)}/${verb}`;

export const saveTyped = (repo: string, text: string, task: string | null) => post(laterUrl(repo, "-", "typed"), { text, task });

export type Quote = { agent: string; at: number | null; quote: string; why: string; on: string; entry: string | null; session: string | null; side: boolean };

/** Save selected text for later. -> why not, or null. */
export async function saveQuote(repo: string, body: Quote): Promise<string | null> {
  const r = await post(laterUrl(repo, "-", "quote"), body);
  return r.ok ? null : r.error || "It was not saved.";
}

const fresh = (x: Later) => !x.kept && !x.suggested && !x.writing;
const PARTS: [keyof Later["parts"], string][] = [
  ["what", "What this is"], ["asked", "You asked for"], ["known", "What we know"],
  ["list", "The list"], ["decided", "You decided"], ["stands", "Where it stands"],
];
const firstLine = (parts: Later["parts"]) => PARTS.map(([k]) => parts[k]?.trim()).find(Boolean)?.split("\n")[0] ?? "";
const titleOf = (x: Later) => x.writing ? "Writing a note" : x.title || firstLine(x.parts) || "Untitled";

export function LaterCount({ notes }: { notes: Later[] }) {
  const n = notes.filter(fresh).length;
  return n ? <span className="cnt" title="New notes to check">{n}</span> : <span className="n">{notes.length}</span>;
}

export function LaterList({ repo, notes, now, hash }: { repo: string; notes: Later[]; now: number; hash: string }) {
  const under = (x: Later) => x.writing ? `From ${x.agent ?? "you"}` : x.suggested ? `Suggested by ${x.agent}` : !x.kept ? "New, check it" : firstLine(x.parts);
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

type Words = { title: string; parts: Later["parts"]; questions: Later["questions"] };
/** What was typed and is not saved. `text` is a whole note typed before notes had parts. */
type Typed = { title?: string; parts: Later["parts"]; answers: Record<string, string>; text?: string };

/** What is in the boxes. It is what was typed here until the page has read back that it was saved. */
function useWords(repo: string, note: Later) {
  const key = `sb:${repo}:later:${note.id}`;
  const url = laterUrl(repo, note.id, "edit");
  const [typed, setTyped] = useState<Typed | null>(() => {
    const { rev, ...kept } = JSON.parse(localStorage.getItem(key) || "{}");
    return rev === note.rev ? { parts: {}, answers: {}, ...kept } : null;
  });
  const [error, setError] = useState<string | null>(null);
  const unsaved = useRef<Typed | null>(typed);
  const rev = useRef<number | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const sending = useRef<Promise<boolean> | null>(null);
  const left = useRef(false);
  const store = (next: Typed) => localStorage.setItem(key, JSON.stringify({ ...next, rev: Math.max(note.rev, rev.current ?? 0) }));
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
  const words: Words = {
    title: typed?.title ?? note.title,
    parts: { ...note.parts, ...typed?.parts },
    questions: note.questions.map((q) => ({ ...q, answer: typed?.answers[q.ask] ?? q.answer })),
  };
  return {
    words, save, error,
    type: (part: Partial<Typed>) => {
      const next = {
        ...typed, ...part,
        parts: { ...typed?.parts, ...part.parts }, answers: { ...typed?.answers, ...part.answers },
      };
      unsaved.current = next;
      store(next);
      setTyped(next);
      clearTimeout(timer.current);
      timer.current = setTimeout(save, SAVE_AFTER);
    },
  };
}

/** The text an issue starts from: the note without his words, his decisions, the questions and his answers. */
const forIssue = ({ title, parts }: Words) =>
  [title, ...PARTS.filter(([k]) => k !== "asked" && k !== "decided" && parts[k]?.trim()).map(([k, head]) => `## ${head}\n${parts[k]}`)].join("\n\n");

/** A part as it reads: lines that all start alike are a list, and any others are paragraphs. */
function Shape({ text }: { text: string }) {
  const lines = text.split("\n").filter((x) => x.trim());
  if (!lines.length) return <p>&nbsp;</p>;
  const all = (mark: RegExp) => lines.every((x) => mark.test(x));
  if (all(/^\[[ x]\] /)) {
    return (
      <ul>
        {lines.map((x, i) => (
          <li key={i} className={`k${x[1] === "x" ? "" : " no"}`}>
            <svg className="i" viewBox="0 0 16 16" role="img" aria-label={x[1] === "x" ? "Done" : "Not done"}>
              {x[1] === "x" ? <path d="m3.5 8.5 3 3 6-7" /> : <circle cx="8" cy="8" r="4.6" />}
            </svg>
            <span>{x.slice(4)}</span>
          </li>
        ))}
      </ul>
    );
  }
  if (all(/^- /)) return <ul>{lines.map((x, i) => <li key={i}>{x.slice(2)}</li>)}</ul>;
  if (all(/^\d+\. /)) return <ol>{lines.map((x, i) => <li key={i} value={parseInt(x)}>{x.replace(/^\d+\. /, "")}</li>)}</ol>;
  return <>{lines.map((x, i) => <p key={i}>{x}</p>)}</>;
}

/** Words that turn into a box where they are clicked. */
function Editable({ name, title, className, value, off, onType }: {
  name: string; title?: boolean; className: string; value: string; off: boolean; onType: (text: string) => void;
}) {
  const [editing, setEditing] = useState(false);
  const shut = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(shut.current), []);
  if (editing && !off) {
    return (
      <Tall className={`txt${title ? " ttl" : ""}`} rows={1} aria-label={name} autoFocus value={value}
        onFocus={(e) => {
          clearTimeout(shut.current);
          e.target.setSelectionRange(e.target.value.length, e.target.value.length);
        }}
        onBlur={({ target }) => { shut.current = setTimeout(() => document.activeElement !== target && setEditing(false), 120); }}
        onChange={(e) => onType(title ? e.target.value.replace(/\n/g, " ") : e.target.value)}
        onKeyDown={(e) => title && e.key === "Enter" && e.preventDefault()} />
    );
  }
  const open = () => {
    if (!off && getSelection()?.isCollapsed !== false) setEditing(true);
  };
  return (
    <div className={className} tabIndex={0} role="button" aria-label={`Edit: ${name}`} onClick={open}
      onKeyDown={(e) => {
        if (e.key !== "Enter") return;
        e.preventDefault();
        setEditing(true);
      }}>
      {title ? value || "Untitled" : <Shape text={value} />}
    </div>
  );
}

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
/** What is one row under Everything: one thing, or several alike. */
type Row = { name: string; line: string; main: boolean; files: Saved[] };

function rowsOf(files: Saved[]): Row[] {
  const rows = new Map<string, Saved[]>();
  const links = files.filter((f) => f.kind === "link").length;
  files.forEach((f, i) => {
    const key = f.kind === "link" && links > 1 ? "links" : f.shown ? `shown ${f.shown}` : `${i}`;
    rows.set(key, [...(rows.get(key) ?? []), f]);
  });
  return [...rows.values()].map((of) => {
    const [f] = of;
    const many = of.length > 1;
    if (many && f.kind === "link") return { name: "Links", line: `${of.length} links. ${of.map((x) => x.name).join(", ")}`, main: false, files: of };
    return { name: f.shown || f.name, line: many ? `${of.length} files. ${f.line}` : f.line, main: Boolean(f.main), files: of };
  });
}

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

function SavedRow({ row, onOpen, onClose }: { row: Row; onOpen: (f: Saved) => void; onClose: () => void }) {
  return (
    <Dialog title={row.name} onClose={onClose} foot={<button className="b" onClick={onClose}>Close</button>}>
      {row.files.map((f, i) => <FileRow key={i} name={f.name} line={f.url ?? ""} url={f.url} onClick={() => onOpen(f)} />)}
    </Dialog>
  );
}

function FileRow({ name, line, url, onClick }: { name: string; line: string; url?: string; onClick: () => void }) {
  const inside = <><span className="el">{name}</span><span className="sp" /><span className="q el">{line}</span></>;
  return url
    ? <a className="agr" href={safeUrl(url) || "#"} target="_blank" rel="noopener noreferrer">{inside}</a>
    : <button className="agr" onClick={onClick}>{inside}</button>;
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
  const [open, setOpen] = useState<Saved | Row | "issue" | null>(null);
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
  const rows = rowsOf(note.files);
  const main = rows.filter((x) => x.main).slice(0, MAIN);
  const openRow = (x: Row) => (x.files.length > 1 ? setOpen(x) : openFile(x.files[0]));
  const filled = PARTS.filter(([k]) => words.parts[k]?.trim());
  const [held, setHeld] = useState<string | null>(null);
  const shown = PARTS.filter(([k]) => words.parts[k]?.trim() || held === k || (!filled.length && k === "what"));
  return (
    <section className="card opened" aria-label="Note">
      <div className="scr">
        <div className={`ce sheet${writing ? " busy" : ""}`}>
          {writing ? <div className="ttl still" role="status">Writing this from the conversation</div>
            : <Editable title name="Title" className="ttl" value={words.title} off={off} onType={(title) => type({ title })} />}
          <div className="of">
            <span>
              {note.suggested ? "Suggested by" : "From"} {from ? <a className="lk" href={from}>{note.agent}</a> : "you"}, {ago(now, note.at)}
            </span>
            {unsaved && <span className="bad" role="alert">Not saved yet: {unsaved}</span>}
          </div>
          {writing ? <div className="sk1" aria-hidden="true"><i style={{ width: "80%" }} /><i style={{ width: "92%" }} /><i style={{ width: "55%" }} /></div> : (
            <>
              {shown.map(([k, head]) => (
                <section key={k} className="sec" onFocus={() => setHeld(k)} onBlur={(e) => document.activeElement !== e.target && setHeld(null)}>
                  <h4>{head}</h4>
                  <Editable name={head} className={`v${k === "asked" ? " said1" : ""}`} value={words.parts[k] ?? ""} off={off} onType={(text) => type({ parts: { [k]: text } })} />
                </section>
              ))}
              {words.questions.length > 0 && (
                <section className="sec todo">
                  <h4>For you to answer</h4>
                  <div>
                    {words.questions.map((q) => (
                      <div key={q.ask} className="an">
                        <p>{q.ask}</p>
                        <input className="fi" aria-label={q.ask} placeholder="Answer now, or leave it and the agent asks you later" readOnly={off} value={q.answer}
                          onChange={(e) => type({ answers: { [q.ask]: e.target.value } })} />
                      </div>
                    ))}
                  </div>
                </section>
              )}
              {rows.length > 0 && (
                <section className="sec">
                  <h4>Saved with it</h4>
                  <div>
                    <div className="fs1">
                      {!files && main.map((x) => <button key={x.name} className="b" onClick={() => openRow(x)}>{x.name}</button>)}
                      <button className="b g" aria-expanded={files} onClick={() => setFiles(!files)}>
                        {files ? "Show less" : rows.length === 1 && rows[0].files[0].kind === "conversation" ? "1 conversation" : "Everything"}
                      </button>
                    </div>
                    {files && <div className="saved">{rows.map((x, i) => <FileRow key={i} name={x.name} line={x.line} url={x.files.length > 1 ? undefined : x.files[0].url} onClick={() => openRow(x)} />)}</div>}
                  </div>
                </section>
              )}
            </>
          )}
        </div>
      </div>
      <div className="ftb">
        <div className="ce note">
          <div className="say1">
            <input className="fi" aria-label="Say what to change" placeholder="Click any part to edit it, or say what to change here" disabled={off} value={say}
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
      {open && open !== "issue" && ("files" in open
        ? <SavedRow row={open} onOpen={setOpen} onClose={() => setOpen(null)} />
        : open.kind === "conversation"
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
