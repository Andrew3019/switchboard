import { KeyboardEvent, ReactNode, useEffect, useRef, useState } from "react";
import { State, getJSON, pullHref, taskHref, taskName } from "./api";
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
  }[];
};
type Hit = { key: string; href: string; mark: ReactNode; text: string; mono?: boolean; say: string; also?: string };

const FEW = 4;

/** Find a task, pull request, agent, terminal or file by name or number, and go to it. */
export function Find({ state, back, onClose }: { state: State; back: string; onClose: () => void }) {
  const [text, setText] = useState("");
  const [at, setAt] = useState(0);
  const [found, setFound] = useState<Found | null>(null);
  const [error, setError] = useState<string | null>(null);
  const repo = state.repos[0].id;
  const terminals = useTerminals().data?.terminals ?? [];
  const list = useRef<HTMLDivElement>(null);
  useEffect(() => {
    getJSON<Found>("/api/find").then(setFound, (e) => setError(e.message));
  }, []);
  const q = text.trim().toLowerCase();
  const ok = (h: Hit) => `${h.text} ${h.also ?? ""}`.toLowerCase().includes(q);
  const tasks = state.repos.flatMap((r) => r.tasks.map((t) => ({ r, t }))).sort((a, b) => Number(a.t.finished) - Number(b.t.finished));
  const groups: [string, Hit[]][] = [
    ["Tasks", tasks.filter(({ t }) => q || !t.finished).map(({ r, t }) => ({
      key: `${r.id} ${t.id}`, href: taskHref(r.id, t.id), mark: <Glyph mark={ACTIVITY[t.activity].mark} />, text: taskName(t),
      say: t.finished ? "finished" : t.stage?.stage ?? "",
    }))],
    ["Pull requests", [
      ...tasks.flatMap(({ r, t }) => t.prs.map((p) => ({ r, p, say: p.state === "open" ? p.stage ?? "open" : p.state }))),
      ...state.repos.flatMap((r) => r.no_task.map((p) => ({ r, p, say: "in no task" }))),
    ].map(({ r, p, say }) => ({ key: p.url, href: pullHref(r.id, p.url), mark: null, text: pullName(p), say: `#${p.number}, ${say}`, also: `#${p.number}` }))],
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
    ["Files", (found?.repos ?? []).filter(r => r.id === repo).flatMap((r) => r.files.map((f) => ({
      key: `${r.id} ${f.target} ${f.task.id}`, mark: null, text: f.title || f.target.split("/").pop()!, say: taskName(f.task), also: f.target,
      href: f.target.toLowerCase().endsWith(".md") ? readerHref(r.id, f.target, back) : taskHref(r.id, f.task.id, "files"),
    })))],
  ];
  const shown = groups.map(([name, hits]) => [name, q ? hits.filter(ok) : hits.slice(0, FEW)] as const).filter(([, hits]) => hits.length);
  const all = shown.flatMap(([, hits]) => hits);
  const here = Math.min(at, all.length - 1);
  useEffect(() => {
    list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [here, q]);
  const open = (h: Hit) => {
    onClose();
    go(h.href);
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
        placeholder="Find a task, pull request, agent, terminal or file"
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
                  <span className={`el${h.mono ? " m" : ""}`}>{h.text}</span>
                  <span className="sp" />
                  <span className="q el">{h.say}</span>
                </div>
              );
            })}
          </div>
        ))}
        {error && <p className="bad note">Agents and files could not be read: {error}</p>}
        {!all.length && <p className="q note">{found || error ? "Nothing is called that." : "Looking"}</p>}
      </div>
    </Dialog>
  );
}
