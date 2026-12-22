import "react-diff-view/style/index.css";
import { MouseEvent, ReactElement, ReactNode, useEffect, useMemo, useRef, useState } from "react";
import {
  ChangeData, Decoration, Diff, EventMap, FileData, Hunk, HunkData, HunkTokens,
  expandFromRawCode, getChangeKey, getCollapsedLinesCountBetween, markEdits, parseDiff, tokenize,
} from "react-diff-view";
import { refractor } from "refractor";
import jsx from "refractor/jsx";
import toml from "refractor/toml";
import tsx from "refractor/tsx";
import { FullTask, enc, getJSON, plural, post } from "./api";
import { usePoll, useStored } from "./hooks";
import { render } from "./markdown";
import { LinkItem } from "./parts";
import { Popup } from "./Window";

[jsx, tsx, toml].forEach((l) => refractor.register(l));
const highlighter = { highlight: (code: string, lang: string) => refractor.highlight(code, lang).children };

const LANG: Record<string, string> = {
  py: "python", ts: "typescript", tsx: "tsx", js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "jsx",
  css: "css", json: "json", md: "markdown", sh: "bash", zsh: "bash", yml: "yaml", yaml: "yaml", toml: "toml",
  html: "markup", svg: "markup", go: "go", rs: "rust", sql: "sql", rb: "ruby", java: "java", c: "c", h: "c", cpp: "cpp",
};
const IMAGES = ["png", "jpg", "jpeg", "gif", "webp", "svg"];
const STATUS: Record<string, string> = { add: "A", delete: "D", modify: "M", rename: "R", copy: "C" };
const WORK = "work";
const BIG = 1500;
const HIDDEN_STEP = 20;

type Commit = { sha: string; subject: string; merge: boolean; main: boolean; parent: string | null };
type Branch = { name: string; head: string; commits: Commit[]; work: string | null; to: string | null; pr: string | null };
type Listing = { main: string; branches: (Branch & { error: string | null })[]; errors: string[]; agents: string[]; mains: string[] };
type Span = { before: string; after: string; conflicts: string[]; patch: string; names: { status: string; old: string; new: string }[] };
type Run = { first: string; last: string };
type Note = { id: number; branch: string; path: string; where: string; range: string; at: string; key?: string; quote: string; text: string };
type Draft = { path: string; from?: string; to?: string; where?: string; quote?: string; text: string; at: string };

const short = (sha: string | null) => (sha === WORK ? "uncommitted" : (sha ?? "").slice(0, 7));
const pathOf = (f: FileData) => (f.type === "delete" ? f.oldPath : f.newPath);
const dirOf = (p: string) => p.slice(0, p.lastIndexOf("/") + 1);
const byDir = (a: string, b: string) => dirOf(a).localeCompare(dirOf(b)) || a.localeCompare(b);
const extOf = (p: string) => p.slice(p.lastIndexOf(".") + 1).toLowerCase();
const changesOf = (hunks: HunkData[]) => hunks.flatMap((h) => h.changes);
const lineOf = (c: ChangeData) => (c.type === "normal" ? `${c.newLineNumber}` : c.type === "delete" ? `${c.lineNumber} (old)` : `${c.lineNumber}`);
const KIND: Record<string, FileData["type"]> = { A: "add", D: "delete", R: "rename", C: "copy" };
const built = (p: string) => /(^|\/)(dist|web_dist|build|vendor|node_modules)\//.test(p) || /(\.min\.\w+|-lock\.json|\.lock)$/.test(p);

function sign(f: FileData): string {
  let h = 0;
  for (const c of changesOf(f.hunks)) {
    const line = `${getChangeKey(c)}\u0001${c.content}\u0002`;
    for (let i = 0; i < line.length; i++) h = (h * 31 + line.charCodeAt(i)) | 0;
  }
  return `${f.oldRevision}:${f.newRevision}:${f.hunks.length}:${h}`;
}

/** The Files tab: one task's branches and commits, the diff of the run picked, and a review to send. */
export default function Files({ repo, task, back }: { repo: string; task: FullTask; back: string }) {
  const base = `/api/files/${enc(repo)}/${enc(task.id)}`;
  const list = usePoll<Listing>(base, 5000);
  const [branchName, setBranchName] = useState<string | null>(null);
  const [run, setRun] = useState<Run | null>(null);
  const [drag, setDrag] = useState<string | null>(null);
  const [notes, setNotes] = useStored<Note[]>(`sb:review:${repo}:${task.id}`, []);
  const branches = list.data?.branches ?? [];
  const branch = branches.find((b) => b.name === branchName) ?? branches.find((b) => b.commits.length || b.work) ?? branches[0];
  const entries = branch ? [...branch.commits, ...(branch.work ? [{ sha: WORK, subject: "Uncommitted changes", merge: false, main: false, parent: branch.head }] : [])] : [];
  const ids = entries.map((c) => c.sha);
  const picked = run && ids.includes(run.first) && ids.includes(run.last) ? run : null;
  const lo = picked ? ids.indexOf(picked.first) : 0;
  const hi = picked ? ids.indexOf(picked.last) : ids.length - 1;

  useEffect(() => {
    if (!drag) return;
    const up = () => setDrag(null);
    window.addEventListener("mouseup", up);
    return () => window.removeEventListener("mouseup", up);
  }, [drag]);

  const pick = (a: number, b: number) => {
    const [i, j] = [Math.min(a, b), Math.max(a, b)];
    setRun(i === 0 && j === ids.length - 1 ? null : { first: ids[i], last: ids[j] });
  };
  const press = (i: number, shift: boolean) => {
    if (!shift && picked && lo === hi && lo === i) return setRun(null);
    const anchor = shift ? (i < lo ? hi : lo) : i;
    setDrag(ids[anchor]);
    pick(anchor, i);
  };

  const left = (
    <>
      {(task.issues.length > 0 || task.files.length > 0) && (
        <>
          <h4>Linked</h4>
          {task.issues.map((x) => <div key={x.target} className="row"><LinkItem link={{ ...x, kind: "url" }} repo={repo} back={back} className="el" /><span className="sp" /><span className="q">Issue</span></div>)}
          {task.files.map((x) => <div key={x.target} className="row"><LinkItem link={{ ...x, kind: "file" }} repo={repo} back={back} className="el" /><span className="sp" /><span className="q">Note</span></div>)}
        </>
      )}
      <h4>Branch</h4>
      {branch ? (
        <Popup at="bp" className="bpick" label={<><span className="m el">{branch.name}</span><span className="sp" /><span className="q">{plural(branch.commits.length, "commit")}</span><span className="caret">▾</span></>} title="Pick a branch">
          {(shut) => branches.map((b) => (
            <button key={b.name} className="bopt" aria-current={b.name === branch.name} onClick={() => { setBranchName(b.name); setRun(null); shut(); }}>
              <span className="m el">{b.name}</span><span className="sp" />
              {b.pr && <span className="q">PR</span>}<span className="q">{b.commits.length}{b.work ? " +edits" : ""}</span>
            </button>
          ))}
        </Popup>
      ) : (
        <>
          <p className="q pad">{list.error ? `This cannot be read: ${list.error.message}` : list.data ? "This task has no branch to show." : "Loading"}</p>
          {list.data?.errors.map((e) => <p key={e} className="bad small">{e}</p>)}
        </>
      )}
      {branch && (
        <>
          <h4>Commits{picked && <button className="lk" onClick={() => setRun(null)}>Show all</button>}</h4>
          <div className="commits">
            {entries.map((c, i) => (
              <div
                key={c.sha}
                className={`commit${i >= lo && i <= hi ? " in" : ""}${i === lo ? " lo" : ""}${i === hi ? " hi" : ""}${c.main ? " mrg" : ""}`}
                title={c.main ? `${c.subject}\nA merge of ${list.data?.main}: its changes are left out` : c.subject}
                onMouseDown={(e) => { if (e.button) return; e.preventDefault(); press(i, e.shiftKey); }}
                onMouseEnter={() => drag && pick(ids.indexOf(drag), i)}
              >
                <span className="m sha">{c.sha === WORK ? "●" : short(c.sha)}</span>
                <span className="el">{c.subject}</span>
              </div>
            ))}
            {!entries.length && <p className="q pad">No commits of its own yet.</p>}
            {[...(list.data?.errors ?? []), ...(branch.error ? [branch.error] : [])].map((e) => <p key={e} className="bad small">{e}</p>)}
          </div>
        </>
      )}
    </>
  );
  if (!branch || !entries.length) return <section className="card files"><aside className="fl scr">{left}</aside><div className="fr" /></section>;
  const first = entries[lo];
  const range = `${short(first.sha === WORK ? branch.head : first.parent)}..${short(entries[hi].sha)}`;
  const stamp = `${branch.head}${branch.work ?? ""}`;
  return (
    <Changes
      key={`${branch.name}`}
      left={left}
      url={`${base}/diff?branch=${enc(branch.name)}&first=${enc(ids[lo])}&last=${enc(ids[hi])}&at=${enc(stamp)}`}
      blob={(run, side, path) => `${base}/blob?branch=${enc(branch.name)}&first=${enc(run.split("..")[0])}&last=${enc(run.split("..")[1])}&side=${side}&path=${enc(path)}`}
      range={range}
      span={`${ids[lo]}..${ids[hi]}`}
      picked={run}
      branch={branch}
      agents={branch.pr ? list.data?.mains ?? [] : list.data?.agents ?? []}
      main={list.data?.main ?? "main"}
      repo={repo}
      notes={notes}
      setNotes={setNotes}
    />
  );
}

function Changes({ left, url, blob, range, span, picked, branch, agents, main: trunk, repo, notes, setNotes }: {
  left: ReactNode; url: string; blob: (run: string, side: "old" | "new", path: string) => string; range: string; span: string;
  picked: Run | null; branch: Branch; agents: string[]; main: string; repo: string; notes: Note[]; setNotes: (n: Note[] | ((was: Note[]) => Note[])) => void;
}) {
  const [diff, setDiff] = useState<{ span: string; range: string; data: Span } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [split, setSplit] = useStored("sb:files-split", false);
  const [filter, setFilter] = useState("");
  const [shut, setShut] = useState<Record<string, boolean>>({});
  const [seen, setSeen] = useState<Record<string, string>>({});
  const [folded, setFolded] = useState<Record<string, boolean>>({});
  const [draft, setDraft] = useState<Draft | null>(null);
  const [active, setActive] = useState("");
  const [review, setReview] = useState(false);
  const [summary, setSummary] = useState("");
  const main = useRef<HTMLDivElement>(null);
  const tree = useRef<HTMLDivElement>(null);
  const secs = useRef<Record<string, HTMLElement | null>>({});

  useEffect(() => {
    let live = true;
    getJSON<Span>(url).then((d) => live && (setDiff({ span, range, data: d }), setError(null)), (e) => live && setError(e.message));
    return () => { live = false; };
  }, [url]);
  useEffect(() => {
    if (main.current) main.current.scrollTop = 0;
  }, [picked]);

  const files = useMemo(() => {
    if (!diff?.data.patch) return [];
    const parsed = parseDiff(diff.data.patch, { nearbySequences: "zip" });
    const names = diff.data.names;
    return parsed.length !== names.length ? parsed : parsed.map((f, i) => ({
      ...f, oldPath: names[i].old, newPath: names[i].new, type: KIND[names[i].status] ?? "modify",
    }));
  }, [diff?.data.patch]);
  const shown = files.filter((f) => pathOf(f).toLowerCase().includes(filter.toLowerCase())).sort((a, b) => byDir(pathOf(a), pathOf(b)));
  const big = (f: FileData) => changesOf(f.hunks).length > BIG || changesOf(f.hunks).some((c) => c.content.length > 1000);
  const signs = useMemo(() => Object.fromEntries(files.map((f) => [pathOf(f), sign(f)])), [files]);
  const isSeen = (p: string) => seen[p] === signs[p];
  const isShut = (f: FileData) => { const p = pathOf(f); return shut[p] ?? (isSeen(p) || built(p) || big(f)); };

  const spy = () => {
    if (!main.current) return;
    const top = main.current.getBoundingClientRect().top + 90;
    let cur = shown[0] ? pathOf(shown[0]) : "";
    for (const f of shown) if ((secs.current[pathOf(f)]?.getBoundingClientRect().top ?? 1e9) <= top) cur = pathOf(f);
    setActive(cur);
  };
  useEffect(spy, [files, filter, shut, split]);
  useEffect(() => {
    tree.current?.querySelector(`[data-row="${CSS.escape(active)}"]`)?.scrollIntoView({ block: "nearest" });
  }, [active]);
  const jump = (p: string) => {
    setShut((s) => ({ ...s, [p]: false }));
    setTimeout(() => {
      const el = secs.current[p];
      if (el && main.current) main.current.scrollTop += el.getBoundingClientRect().top - main.current.getBoundingClientRect().top - 44;
    });
  };

  const rows: ReactNode[] = [];
  let last = "";
  for (const f of shown) {
    const p = pathOf(f), cut = p.lastIndexOf("/"), dir = cut < 0 ? "" : p.slice(0, cut);
    if (dir !== last) {
      last = dir;
      if (dir) rows.push(<button key={`d ${dir}`} className="row dir" title={dir} onClick={() => setFolded({ ...folded, [dir]: !folded[dir] })}><span className="chev">{folded[dir] ? "▸" : "▾"}</span><span className="el">{dir}/</span></button>);
    }
    if (dir && folded[dir]) continue;
    const n = notes.filter((c) => c.branch === branch.name && c.path === p).length;
    rows.push(
      <button key={`${f.type} ${p}`} data-row={p} className={`row${dir ? " sub" : ""}${active === p ? " on" : ""}${isSeen(p) ? " seen" : ""}`} title={p} onClick={() => jump(p)}>
        <St f={f} /><span className="el">{p.slice(cut + 1)}</span><span className="sp" />
        {n > 0 && <span className="cn">{n}</span>}
        {isSeen(p) ? <span className="good num">✓</span> : <Stat f={f} />}
      </button>,
    );
  }
  const mine = notes.filter((c) => c.branch === branch.name);
  const all = (to: boolean) => setShut(Object.fromEntries(files.map((f) => [pathOf(f), to])));
  return (
    <section className="card files" onKeyDown={(e) => e.key === "Escape" && ((e.target as HTMLElement).matches("textarea") || (e.target as HTMLElement).matches(".filter") && Boolean(filter)) && e.preventDefault()}>
      <aside className="fl scr">
        {left}
        <input className="fi filter" type="search" placeholder="Filter files" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <h4>{plural(files.length, "changed file")}</h4>
        <div ref={tree}>{rows}</div>
      </aside>
      <div className="fr scr" ref={main} onScroll={spy}>
        <div className="tools">
          <span className="m range" title={`Compared: ${range}`}>{range}</span>
          {diff && diff.span !== span && <span className="q">Loading</span>}
          {error && <span className="bad small el">{error}</span>}
          <span className="sp" />
          <button className="tb" onClick={() => all(true)}>Collapse all</button>
          <button className="tb" onClick={() => all(false)}>Expand all</button>
          <span className="seg"><button aria-pressed={!split} onClick={() => setSplit(false)}>Unified</button><button aria-pressed={split} onClick={() => setSplit(true)}>Split</button></span>
          <button className="b y" aria-expanded={review} onClick={() => setReview(!review)}>Finish review{mine.length ? ` (${mine.length})` : ""}</button>
        </div>
        {review && <Review notes={mine} branch={branch} agents={agents} repo={repo} summary={summary} setSummary={setSummary} onSent={() => { setNotes((was) => was.filter((c) => c.branch !== branch.name)); setSummary(""); setReview(false); }} />}
        {shown.map((f) => {
          const p = pathOf(f);
          return (
            <File
              key={`${f.type} ${p}`} file={f} sig={signs[p]} blob={(side, path) => `${blob(diff!.span, side, path)}&v=${diff!.data.after}`} split={split} shut={isShut(f)} span={diff!.span}
              conflict={diff?.data.conflicts.includes(p) ?? false} built={built(p) || big(f)}
              toggle={() => setShut((s) => ({ ...s, [p]: !isShut(f) }))}
              seen={isSeen(p)} setSeen={(v) => { setSeen((s) => ({ ...s, [p]: v ? signs[p] : "" })); setShut(({ [p]: _, ...s }) => s); }}
              notes={mine.filter((c) => c.path === p)} draft={draft?.path === p ? draft : null} setDraft={setDraft}
              add={(c) => { setNotes((was) => [...was, { ...c, id: Date.now() + Math.random(), branch: branch.name, range: diff!.range, at: diff!.span }]); setDraft(null); }}
              newDraft={(d) => setDraft({ ...d, path: p, at: diff!.span, text: draft?.path === p ? draft.text : "" })}
              drop={(id) => setNotes((was) => was.filter((c) => c.id !== id))}
              refFn={(el) => { secs.current[p] = el; }}
            />
          );
        })}
        {diff && !shown.length && <p className="q pad">{files.length ? "No file matches." : `These commits change nothing of the branch's own. A clean merge of ${trunk} shows nothing.`}</p>}
        {!diff && !error && <p className="q pad">Loading</p>}
        <div style={{ height: "50vh" }} />
      </div>
    </section>
  );
}

const St = ({ f }: { f: FileData }) => <span className={`fs ${STATUS[f.type]}`}>{STATUS[f.type]}</span>;

function Stat({ f }: { f: FileData }) {
  const all = changesOf(f.hunks);
  return <span className="num"><span className="good">+{all.filter((c) => c.type === "insert").length}</span> <span className="bad">−{all.filter((c) => c.type === "delete").length}</span></span>;
}

function Box({ where, text, setText, onAdd, onCancel }: { where: string; text: string; setText: (t: string) => void; onAdd: (text: string) => void; onCancel: () => void }) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => ref.current?.focus({ preventScroll: true }), []);
  return (
    <div className="note">
      <div className="q">Comment on {where}</div>
      <textarea ref={ref} rows={3} value={text} onChange={(e) => setText(e.target.value)} placeholder="Leave a comment" />
      <div className="bs"><button className="b y" disabled={!text.trim()} onClick={() => onAdd(text.trim())}>Add to review</button><button className="b g" onClick={onCancel}>Cancel</button></div>
    </div>
  );
}

const Pending = ({ c, onDrop }: { c: Note; onDrop: (id: number) => void }) => (
  <div className="note">
    <div className="q">Pending · {c.where} · <span className="m">{c.range}</span><span className="sp" /><button className="lk" onClick={() => onDrop(c.id)}>Delete</button></div>
    <div className="txt">{c.text}</div>
  </div>
);

function useText(url: string | null) {
  const [text, setText] = useState<{ url: string; text: string } | null>(null);
  useEffect(() => {
    if (!url) return;
    let live = true;
    fetch(url, { credentials: "same-origin" }).then((r) => (r.ok ? r.text() : "")).then((t) => live && setText({ url, text: t }));
    return () => { live = false; };
  }, [url]);
  return url ? text?.text ?? null : null;
}

function File({ file, sig, blob, split, shut, span, conflict, built, toggle, seen, setSeen, notes, draft, setDraft, newDraft, add, drop, refFn }: {
  file: FileData; sig: string; newDraft: (d: Omit<Draft, "path" | "at" | "text">) => void; blob: (side: "old" | "new", path: string) => string; split: boolean; shut: boolean; span: string;
  conflict: boolean; built: boolean; toggle: () => void; seen: boolean; setSeen: (v: boolean) => void; notes: Note[]; draft: Draft | null;
  setDraft: (d: Draft | null) => void; add: (c: Omit<Note, "id" | "branch" | "range" | "at">) => void; drop: (id: number) => void;
  refFn: (el: HTMLElement | null) => void;
}) {
  const path = pathOf(file);
  const oldPath = file.type === "add" ? path : file.oldPath;
  const ext = extOf(path);
  const [hunks, setHunks] = useState(file.hunks);
  const [oldText, setOldText] = useState<string | null>(null);
  const [source, setSource] = useState(true);
  const [sel, setSel] = useState<[number, number] | null>(null);
  const image = IMAGES.includes(ext);
  const md = ext === "md" && file.type !== "delete";
  const two = split || (md && file.type !== "add");
  const mdText = useText(md && !shut && !source ? blob("new", path) : null);
  useEffect(() => { setHunks(file.hunks); setOldText(null); }, [sig]);

  const changes = changesOf(hunks);
  const live = useRef(changes);
  live.current = changes;
  const at = (c: ChangeData) => live.current.findIndex((x) => getChangeKey(x) === getChangeKey(c));
  const tokens = useMemo<HunkTokens | undefined>(() => {
    const lang = LANG[ext];
    if (shut || !hunks.length || changes.length > BIG * 2) return undefined;
    try {
      return tokenize(hunks, { highlight: Boolean(lang && refractor.registered(lang)), refractor: highlighter, language: lang, enhancers: [markEdits(hunks, { type: "block" })] });
    } catch {
      return undefined;
    }
  }, [hunks, shut]);

  const keyAt = (k?: string) => (k ? changes.findIndex((x) => getChangeKey(x) === k) : -1);
  const [da, db] = draft?.from && draft.at === span ? [keyAt(draft.from), keyAt(draft.to)] : [-1, -1];
  const placed = da >= 0 && db >= 0;
  useEffect(() => {
    if (!sel) return;
    const up = () => {
      const [a, b] = [Math.min(...sel), Math.max(...sel)];
      newDraft({
        from: getChangeKey(changes[a]), to: getChangeKey(changes[b]), where: where(a, b),
        quote: changes.slice(a, b + 1).map((c) => (c.type === "insert" ? "+" : c.type === "delete" ? "-" : " ") + c.content).join("\n"),
      });
      setSel(null);
    };
    window.addEventListener("mouseup", up);
    return () => window.removeEventListener("mouseup", up);
  }, [sel]);

  const where = (a: number, b: number) => {
    const [x, y] = [lineOf(changes[a]), lineOf(changes[b])];
    return a === b || x === y ? `line ${x}` : `lines ${x} to ${y}`;
  };
  const events: EventMap = {
    onMouseDown: ({ change }, e) => {
      const ev = e as unknown as MouseEvent;
      if (!change || ev.button) return;
      ev.preventDefault();
      const i = at(change);
      setSel([ev.shiftKey && placed ? da : i, i]);
    },
    onMouseEnter: ({ change }) => { if (change) setSel((s) => s && [s[0], at(change)]); },
  };
  const range0 = sel ? [Math.min(...sel), Math.max(...sel)] : placed ? [da, db] : null;
  const selected = range0 ? changes.slice(range0[0], range0[1] + 1).map(getChangeKey) : [];
  const widgets: Record<string, ReactNode> = {};
  const put = (key: string, node: ReactNode) => { widgets[key] = <>{widgets[key]}{node}</>; };
  notes.filter((c) => c.key && c.at === span && changes.some((x) => getChangeKey(x) === c.key)).forEach((c) => put(c.key!, <Pending key={c.id} c={c} onDrop={drop} />));
  const box = draft && (
    <Box
      where={placed ? draft.where! : draft.from ? "the whole file, as the lines you picked have changed" : "the whole file"}
      text={draft.text} setText={(text) => setDraft({ ...draft, text })} onCancel={() => setDraft(null)}
      onAdd={(text) => add(placed ? { path, key: draft.to, where: draft.where!, quote: draft.quote!, text } : { path, where: "whole file", quote: "", text })}
    />
  );
  if (placed) put(draft!.to!, box);

  const expand = async (start: number, end: number) => {
    let text = oldText;
    if (text === null) {
      const r = await fetch(blob("old", oldPath), { credentials: "same-origin" });
      text = r.ok ? await r.text() : "";
      setOldText(text);
    }
    const total = text.split("\n").length - (text.endsWith("\n") ? 1 : 0);
    if (start <= total) setHunks(expandFromRawCode(hunks, text, start, Math.min(end, total + 1)));
  };
  const renderHunks = (hs: HunkData[]) => {
    const out: ReactElement[] = [];
    let prev: HunkData | null = null;
    for (const h of hs) {
      const hidden = getCollapsedLinesCountBetween(prev, h);
      if (hidden > 0 && file.type !== "add") {
        const start = prev ? prev.oldStart + prev.oldLines : 1;
        out.push(<Decoration key={`x ${h.content}`}><button className="more" onClick={() => expand(Math.max(start, h.oldStart - HIDDEN_STEP), h.oldStart)}>↕ Show {Math.min(HIDDEN_STEP, hidden)} of {hidden} hidden lines</button></Decoration>);
      }
      out.push(<Hunk key={h.content} hunk={h} />);
      prev = h;
    }
    const end = prev ? prev.oldStart + prev.oldLines : 0;
    if (prev && file.type === "modify" && oldText !== null && end <= oldText.split("\n").length - (oldText.endsWith("\n") ? 1 : 0)) {
      out.push(<Decoration key="x end"><button className="more" onClick={() => expand(end, end + HIDDEN_STEP)}>↓ Show more lines</button></Decoration>);
    } else if (prev && file.type === "modify" && oldText === null) {
      out.push(<Decoration key="x end"><button className="more" onClick={() => expand(end, end + HIDDEN_STEP)}>↓ Show more lines</button></Decoration>);
    }
    return out;
  };

  const sides: ["old" | "new", string, boolean][] = [["old", "Before", file.type !== "add"], ["new", "After", file.type !== "delete"]];
  return (
    <div className={`file${shut ? " shut" : ""}`} ref={refFn}>
      <div className="fh">
        <button className="chev" onClick={toggle} aria-expanded={!shut} aria-label={shut ? "Expand" : "Collapse"}>{shut ? "▸" : "▾"}</button>
        <St f={file} />
        <button className="m el nm" onClick={toggle} title={file.type === "rename" ? `${file.oldPath} → ${file.newPath}` : path}>{file.type === "rename" ? `${file.oldPath} → ${file.newPath}` : path}</button>
        <Stat f={file} />
        {conflict && <span className="q" title="This file conflicted when the default branch was merged in, so it is compared with the default branch's version, which can show older changes of the branch too">conflicted merge</span>}
        {shut && built && !seen && <span className="q">built or large, starts closed</span>}
        <span className="sp" />
        {md && !shut && <button className="tb" onClick={() => setSource(!source)}>{source ? "Preview" : "Source"}</button>}
        <button className="tb" onClick={() => { if (shut) toggle(); newDraft({}); }}>Comment on file</button>
        <label className="vw"><input type="checkbox" checked={seen} onChange={(e) => setSeen(e.target.checked)} />Viewed</label>
      </div>
      {!shut && (
        <>
          {notes.filter((c) => !c.key).map((c) => <Pending key={c.id} c={c} onDrop={drop} />)}
          {!placed && box}
          {image ? (
            <div className="imgs">
              {sides.map(([side, title, has]) => <figure key={side}><figcaption className="q">{title}</figcaption>{has ? <img src={blob(side, side === "old" ? oldPath : path)} alt={`${path}, ${title.toLowerCase()}`} /> : <span className="q">No file</span>}</figure>)}
            </div>
          ) : md && !source ? (
            mdText === null ? <p className="q pad">Loading</p> : <div className="md pad" dangerouslySetInnerHTML={{ __html: render(mdText).body.innerHTML }} />
          ) : !hunks.length ? (
            <p className="q pad">{file.type === "rename" ? "Renamed, with no other change." : "A binary file, an empty one, or a change of mode only."}</p>
          ) : (
            <div className="dcode">
              <Diff
                viewType={two ? "split" : "unified"} diffType={file.type} hunks={hunks} tokens={tokens} widgets={widgets}
                selectedChanges={selected} gutterEvents={events}
                renderGutter={({ side, renderDefault, inHoverState }) => <>{inHoverState && !sel && (two || side === "new") && <span className="plus">+</span>}{renderDefault()}</>}
              >
                {renderHunks}
              </Diff>
            </div>
          )}
        </>
      )}
    </div>
  );
}

/** The text an agent is sent: the overall comment, then each comment with where it is and the code it is about. */
function reviewText(branch: string, summary: string, notes: Note[]): string {
  const parts = [`Review of branch ${branch}, sent from sb web.`];
  if (summary.trim()) parts.push(summary.trim());
  notes.forEach((c, i) => {
    const quote = c.quote ? `\n\`\`\`diff\n${c.quote.split("\n").slice(0, 15).join("\n")}\n\`\`\`` : "";
    parts.push(`${i + 1}. ${c.path}, ${c.where}, in ${c.range}${quote}\n${c.text}`);
  });
  return parts.join("\n\n");
}

function Review({ notes, branch, agents, repo, summary, setSummary, onSent }: {
  notes: Note[]; branch: Branch; agents: string[]; repo: string; summary: string; setSummary: (s: string) => void; onSent: () => void;
}) {
  const [to, setTo] = useState(branch.to ?? agents[0] ?? "");
  const [said, setSaid] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const choices = [...new Set([...(branch.to ? [branch.to] : []), ...agents])];
  const send = async () => {
    setBusy(true);
    const text = reviewText(branch.name, summary, notes);
    const r = branch.pr
      ? await post(`/api/task/${enc(repo)}/pr/changes`, { url: branch.pr, text, to })
      : await post(`/api/agent/${enc(repo)}/${enc(to)}/tell`, { text });
    setBusy(false);
    if (!r.ok) return setSaid(r.error || "It was not sent.");
    if ((r.result as { closed?: string[] } | null)?.closed?.length) return setSaid(`${to} is closed, so nobody will read it. Restore it, or pick another agent and send again.`);
    setSaid(null);
    onSent();
  };
  return (
    <div className="review">
      <textarea rows={3} placeholder="Overall comment (optional)" value={summary} onChange={(e) => setSummary(e.target.value)} />
      {notes.length ? (
        <ol>{notes.map((c) => <li key={c.id}><span className="m">{c.path}</span> <span className="q">{c.where} · {c.range}</span><div className="txt">{c.text}</div></li>)}</ol>
      ) : <p className="q">No comments yet. Drag down line numbers, or press Comment on file.</p>}
      <div className="to">
        Send to
        {choices.length ? (
          <select value={to} onChange={(e) => setTo(e.target.value)}>{choices.map((a) => <option key={a} value={a}>{a}{a === branch.to ? ", main agent on this branch" : ""}</option>)}</select>
        ) : <span className="bad">no open agent in this task</span>}
        <span className="sp" />
        <button className="b y" disabled={busy || !to || (!notes.length && !summary.trim())} onClick={send}>{busy ? "Sending" : "Send to AI"}</button>
      </div>
      {branch.pr && <p className="q">Goes as a change request on its open pull request, which takes back an approval.</p>}
      {said && <p className="bad">{said}</p>}
    </div>
  );
}
