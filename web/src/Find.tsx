import { KeyboardEvent, ReactNode, useEffect, useRef, useState } from "react";
import { State, ago, enc, getJSON, pullHref, taskHref, taskName } from "./api";
import { runs, useTerminals } from "./Agent";
import { ACTIVITY, Glyph, Icon } from "./marks";
import { agentHref, pullName, readerHref, terminalHref } from "./parts";
import { go } from "./route";
import { Dialog } from "./Window";

type InTask = { task: { id: string; title: string | null } };
type Found = {
  repos: {
    id: string;
    agents: (InTask & { name: string; created_at: number; closed?: boolean; role: string })[];
    files: (InTask & { target: string; title: string | null })[];
    index: { checkout: string; roots: string[]; paths: string[] };
  }[];
};
type Item = { number: number; title: string; state: string; url: string; updatedAt?: string };
type Recent = { pulls: Item[]; issues: Item[]; error: string | null };
type Numbered = { found: (Item & { pull: boolean }) | null; error: string | null };
type Hit = { key: string; href?: string; run?: () => void; lines?: string; mark: ReactNode; text: string; mono?: boolean; say: string; also?: string; out?: boolean };

type Said = {
  found: { repo: string; name: string; created_at: number; closed: boolean; task: InTask["task"]; id: string; at: number | null; text: string; count: number }[];
};

const FEW = 4;
const LATEST = 3;
const MOST_FILES = 50;
const NUMBER = /^#?(\d+)$/;
const SEARCH_FROM = 3;

/** Find a task, pull request, agent, terminal or file by name or number, or a conversation by what was said in it. */
export function Find({ state, back, onClose }: { state: State; back: string; onClose: () => void }) {
  const [text, setText] = useState("");
  const [at, setAt] = useState(0);
  const [found, setFound] = useState<Found | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [recent, setRecent] = useState<Recent | null>(null);
  const [numbered, setNumbered] = useState<Record<number, Numbered>>({});
  const repo = state.repos[0].id;
  const terminals = useTerminals().data?.terminals ?? [];
  const list = useRef<HTMLDivElement>(null);
  useEffect(() => {
    getJSON<Found>("/api/find").then(setFound, (e) => setError(e.message));
    getJSON<Recent>(`/api/github?repo=${enc(repo)}`).then(setRecent, (e) => setRecent({ pulls: [], issues: [], error: e.message }));
  }, [repo]);
  const typed = text.trim();
  const q = typed.toLowerCase();
  const number = Number(typed.match(NUMBER)?.[1]) || null;
  const known = (n: number) => [...(recent?.pulls ?? []), ...(recent?.issues ?? [])].some((x) => x.number === n)
    || state.repos.some((r) => [...r.no_task, ...r.tasks.flatMap((t) => t.prs)].some((p) => p.number === n));
  useEffect(() => {
    if (!number || !recent || known(number) || numbered[number]) return;
    const wait = setTimeout(() => getJSON<Numbered>(`/api/github?repo=${enc(repo)}&number=${number}`)
      .then((x) => setNumbered((was) => ({ ...was, [number]: x })), () => undefined), 300);
    return () => clearTimeout(wait);
  }, [number, recent]);
  const [said, setSaid] = useState<{ q: string; data?: Said; error?: string } | null>(null);
  const search = () => {
    const words = text.trim();
    setSaid({ q });
    getJSON<Said>(`/api/search?q=${enc(words)}&repo=${enc(repo)}`).then((data) => ({ q, data }), (e) => ({ q, error: e.message as string }))
      .then((got) => setSaid((was) => (was?.q === q ? got : was)));
  };
  const asked = said?.q === q ? said : null;
  const conversations: Hit[] = asked?.data
    ? asked.data.found.map((x) => ({
      key: `said ${x.repo} ${x.name} ${x.created_at}`, href: agentHref(x.repo, x.name, x.created_at, undefined, x.task.id, undefined, x.id), mono: true,
      mark: <Glyph mark={x.closed ? "done" : "idle"} />, text: x.name, lines: x.text,
      say: `${taskName(x.task)}, ${ago(state.now, x.at)}${x.count > 1 ? `, ${x.count} messages` : ""}`,
    }))
    : !asked && q.length >= SEARCH_FROM ? [{ key: "search", run: search, mark: <Icon name="find" />, text: `Search conversations for "${text.trim()}"`, say: "" }] : [];
  const ok = (h: Hit) => `${h.text} ${h.also ?? ""}`.toLowerCase().includes(q);
  const tasks = state.repos.flatMap((r) => r.tasks.map((t) => ({ r, t }))).sort((a, b) => Number(a.t.finished) - Number(b.t.finished));
  const here_ = found?.repos.find((r) => r.id === repo);
  const sbPulls = [
    ...tasks.flatMap(({ r, t }) => t.prs.map((p) => ({ r, p, say: p.state === "open" ? p.stage ?? "open" : p.state }))),
    ...state.repos.flatMap((r) => r.no_task.map((p) => ({ r, p, say: "in no task" }))),
  ].map(({ r, p, say }): Hit => ({ key: p.url.toLowerCase(), href: pullHref(r.id, p.url), mark: null, text: pullName(p), say: `#${p.number}, ${say}`, also: `#${p.number}` }));
  const one = numbered[number ?? 0]?.found;
  const gitPulls = [...(recent?.pulls ?? []), ...(one?.pull ? [one] : [])].map((p): Hit => ({
    key: p.url.toLowerCase(), href: pullHref(repo, p.url), mark: null, text: p.title, say: `#${p.number}, ${p.state}`, also: `#${p.number}`,
  }));
  const issues = [...(recent?.issues ?? []), ...(one && !one.pull ? [one] : [])].map((p): Hit => ({
    key: p.url.toLowerCase(), href: p.url, out: true, mark: <Icon name="out" />, text: p.title, say: `#${p.number}, ${p.state}`, also: `#${p.number}`,
  }));
  const pulls = q || !recent?.pulls.length
    ? [...sbPulls, ...gitPulls.filter((g) => !sbPulls.some((s) => s.key === g.key))]
    : gitPulls.slice(0, LATEST).map((g) => sbPulls.find((s) => s.key === g.key) ?? g);
  const roots = [...(here_?.index.roots ?? [])].sort((a, b) => b.length - a.length);
  const [, typedPath, typedLine] = typed.match(/^(.*?)(?::(\d+))?$/)!;
  const line = Number(typedLine) || null;
  const root = roots.find((r) => typedPath.startsWith(`${r}/`));
  const wanted = (root ? typedPath.slice(root.length + 1) : typedPath.replace(/^\.\//, "")).toLowerCase();
  const absolute = /^[~/]/.test(typedPath) && typedPath.includes("/", 1);
  const files: Hit[] = [
    ...(here_?.files ?? []).map((f) => ({ target: f.target, title: f.title, say: taskName(f.task) })),
    ...(here_?.index.paths ?? []).map((p) => ({ target: `${here_!.index.checkout}/${p}`, title: null, say: p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : "" })),
  ].filter((f, n, all) => all.findIndex((g) => g.target === f.target) === n).map((f) => ({
    key: f.target, mark: null, text: f.title || f.target.split("/").pop()!, say: f.say, also: f.target.slice((here_?.index.checkout.length ?? -1) + 1),
    href: readerHref(repo, f.target, back),
  }));
  const exact = (h: Hit) => h.also!.toLowerCase() === wanted;
  const fileHits = () => files
    .filter((h) => `${h.text} ${h.also}`.toLowerCase().includes(wanted) && !(absolute && h.key === typedPath))
    .sort((a, b) => Number(exact(b)) - Number(exact(a)))
    .slice(0, MOST_FILES)
    .map((h) => (line && exact(h) ? { ...h, href: readerHref(repo, h.key, back, null, line) } : h));
  const pasted: Hit[] = absolute
    ? [{ key: `open ${typed}`, mark: null, text: typed, mono: true, say: "open this path", href: readerHref(repo, typedPath, back, null, line) }]
    : [];
  const groups: [string, Hit[]][] = [
    ["Tasks", tasks.filter(({ t }) => q || !t.finished).map(({ r, t }) => ({
      key: `${r.id} ${t.id}`, href: taskHref(r.id, t.id), mark: <Glyph mark={ACTIVITY[t.activity].mark} />, text: taskName(t),
      say: t.finished ? "finished" : t.stage?.stage ?? "",
    }))],
    ["Pull requests", pulls],
    ["Issues", issues],
    ["Agents", [
      ...state.repos.flatMap((r) => r.dispatchers.map((n) => ({ r: r.id, n: { ...n, closed: false }, task: undefined }))),
      ...(found?.repos ?? []).filter(r => r.id === repo).flatMap((r) => r.agents.map((n) => ({ r: r.id, n, task: n.task }))),
    ].filter(({ n }) => q || !n.closed).map(({ r, n, task }) => ({
      key: `${r} ${n.name} ${n.created_at}`, href: agentHref(r, n.name, n.created_at, undefined, task?.id), mono: true,
      mark: <Glyph mark={n.closed ? "done" : "idle"} />, text: n.name, say: `${task ? taskName(task) : "in no task"}${n.closed ? ", closed" : ""}`,
    }))],
    ["Terminals", terminals.filter(t => t.repo === repo).map((t) => ({
      key: t.id, href: terminalHref(t, t.tasks[0]), mark: <Icon name="terminal" />, text: t.name, say: runs(t), also: `${t.running ?? ""} ${t.agent ?? ""}`,
    }))],
    ["Files", files],
  ];
  const pick = (name: string, hits: Hit[]) => {
    if (name === "Files") return q ? [...pasted, ...fileHits()] : hits.slice(0, FEW);
    if (!q) return hits.slice(0, name === "Pull requests" || name === "Issues" ? LATEST : FEW);
    return hits.filter(number ? (h) => h.also === `#${number}` || ok(h) : ok);
  };
  const shown = groups.map(([name, hits]) => [name, pick(name, hits)] as const).filter(([, hits]) => hits.length);
  if (conversations.length) shown.push(["Conversations", conversations]);
  const all = shown.flatMap(([, hits]) => hits);
  const here = Math.min(at, all.length - 1);
  useEffect(() => {
    list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [here, q]);
  const open = (h: Hit) => {
    if (h.run) return h.run();
    onClose();
    if (h.out) window.open(h.href!, "_blank", "noopener,noreferrer");
    else go(h.href!);
  };
  const key = (e: KeyboardEvent) => {
    const by = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (by && all.length) {
      e.preventDefault();
      setAt((here + by + all.length) % all.length);
    } else if (e.key === "Enter" && all[here]) {
      e.preventDefault();
      open(all[here]);
    }
  };
  return (
    <Dialog bare title="Find" onClose={onClose}>
      <input
        className="fi find"
        role="combobox"
        aria-expanded="true"
        aria-controls="found"
        aria-activedescendant={all[here] ? `hit-${here}` : undefined}
        aria-label="Find"
        autoComplete="off"
        placeholder="Find a name, a file, #123, or something that was said"
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          setAt(0);
        }}
        onKeyDown={key}
      />
      <div ref={list} id="found" className="db scr found" role="listbox" aria-label="Found">
        {shown.map(([name, hits]) => (
          <div key={name} role="group" aria-label={name}>
            <div className="lab">{name}</div>
            {hits.map((h) => {
              const n = all.indexOf(h);
              return (
                <div key={h.key} id={`hit-${n}`} role="option" aria-selected={n === here} className={`agr${n === here ? " on" : ""}`} title={h.text} onClick={() => open(h)} onPointerMove={() => n !== here && setAt(n)}>
                  {h.mark || <span className="gap" />}
                  {h.lines ? (
                    <span className="said-in"><span className="l"><span className="el m">{h.text}</span><span className="sp" /><span className="q el">{h.say}</span></span><span className="q lines">{h.lines}</span></span>
                  ) : (
                    <>
                      <span className={`el${h.mono ? " m" : ""}`}>{h.text}</span>
                      <span className="sp" />
                      <span className="q el">{h.say}</span>
                    </>
                  )}
                </div>
              );
            })}
          </div>
        ))}
        {error && <p className="bad note">Agents and files could not be read: {error}</p>}
        {recent?.error && <p className="bad note">GitHub could not be read: {recent.error}</p>}
        {number && numbered[number]?.error && !all.some((h) => h.also === `#${number}`) && <p className="bad note">#{number} could not be read from GitHub: {numbered[number].error}</p>}
        {asked && !asked.data && <p className={`note ${asked.error ? "bad" : "q"}`} role="status">{asked.error ? `Conversations could not be searched: ${asked.error}` : "Searching conversations"}</p>}
        {asked?.data && !conversations.length && <p className="q note" role="status">Nobody said that in a conversation.</p>}
        {!all.length && !asked && <p className="q note">{found || error ? "Nothing is called that." : "Looking"}</p>}
      </div>
    </Dialog>
  );
}
