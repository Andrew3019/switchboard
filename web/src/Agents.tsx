import { ReactNode, useState } from "react";
import { nodeMark, shut } from "./Agent";
import { Node, RepoState, Task, plural, pullHref, span, taskHref, taskName } from "./api";
import { Glyph, SAYS, StageBar } from "./marks";
import { agentHref } from "./parts";

const counts = [
  ["working", "working"], ["you", "asking you"], ["stuck", "stuck"],
  ["idle", "idle or waiting"], ["open", "done, still open"],
] as const;

type Context = { repo: RepoState; now: number };

export function Agents({ repo, tasks, now }: Context & { tasks: Task[] }) {
  const trees = repo.trees;
  if (!trees) return <p className="pad">{repo.error || "Loading agents"}</p>;
  const open = tasks.flatMap(t => trees[t.id]).filter(n => !shut(n));
  const roles = new Map<string, number>();
  for (const n of open) roles.set(n.role, (roles.get(n.role) ?? 0) + 1);
  return (
    <main className="agents scr">
      <div className="agent-totals">
        <span><b>{open.length}</b> {open.length === 1 ? "agent" : "agents"} open</span>
        {counts.map(([mark, label]) => {
          const total = open.filter(n => nodeMark(n) === mark).length;
          return total > 0 && <span key={mark}><b>{total}</b><Glyph mark={mark} />{label}</span>;
        })}
        {roles.size > 0 && <span>{[...roles].sort((a, b) => b[1] - a[1]).map(([role, n]) => plural(n, role)).join(" · ")}</span>}
      </div>
      <div className="agent-cards">
        {tasks.map(task => <AgentCard key={task.id} repo={repo} task={task} nodes={trees[task.id]} now={now} />)}
        {!tasks.length && <p className="pad">No open tasks</p>}
      </div>
    </main>
  );
}

function AgentCard({ repo, task, nodes, now }: Context & { task: Task; nodes: Node[] }) {
  const [all, setAll] = useState(false);
  const closed = nodes.filter(shut).length;
  const merged = task.prs.filter(p => p.state === "merged").length;
  const children = new Map<string | null, Node[]>();
  for (const n of nodes) {
    const parent = n.depth === 0 ? null : n.parent;
    const siblings = children.get(parent) ?? [];
    siblings.push(n);
    children.set(parent, siblings);
  }
  function tree(n: Node): ReactNode {
    const below = n.deleted ? undefined : children.get(n.name)?.map(tree);
    if (!all && shut(n)) return below;
    const mark = nodeMark(n);
    const state = mark === "idle" && n.derived === "waiting on child" ? "Waiting on helpers"
      : mark === "you" && n.question?.target === "human" ? "Asks you" : SAYS[mark];
    const q = n.question?.target === "human" ? repo.questions.find(q => q.id === n.question?.id) : null;
    const line = q?.merge ? `Merge ${plural(q.prs.length, "PR")}: ${q.prs.map(p => "#" + p.number).join(" ")}` : q?.body ?? n.about;
    const name = n.name.startsWith(n.role + "-") ? n.name.slice(n.role.length + 1) : n.name;
    return (
      <div className="agent-branch" key={`${n.name}-${n.created_at}`}>
        <a className="agent-row" href={agentHref(repo.id, n.name, n.created_at, undefined, task.id)} title={line ?? n.name}>
          <Glyph mark={mark} />
          <span className="agent-role" data-role={n.role}>{n.role}</span>
          <span className="m el">{name}</span>
          <span className={`agent-state ${mark}`}>{state}</span>
          <span className="q">{span(now - (n.last_activity ?? n.created_at))}</span>
          <span className={`agent-line el q${q ? " asking" : ""}`}>{line}</span>
        </a>
        {below}
      </div>
    );
  }
  return (
    <section className="agent-card">
      <header>
        <a className="el" href={taskHref(repo.id, task.id)} title={taskName(task)}>{taskName(task)}</a>
        <span>{nodes.length - closed} open</span>
        <div>
          <StageBar stage={task.stage?.stage} assumed={task.stage?.assumed} />
          <span className="sp" />
          {task.prs.filter(p => p.state === "open").map(p => (
            <a key={p.url} className={p.stage === "Merge ready" ? "good" : ""} href={pullHref(repo.id, p.url)}>#{p.number} {p.stage}</a>
          ))}
          {merged > 0 && <span className="q">{merged} merged</span>}
        </div>
      </header>
      {children.get(null)?.map(tree)}
      {closed > 0 && <button className="lk" aria-expanded={all} onClick={() => setAll(!all)}>{all ? "Hide" : "Show"} {closed} closed</button>}
    </section>
  );
}
