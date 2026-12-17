import { useState } from "react";
import { Question, RepoState, State, TaskPR, post, enc, plural, pullHref, span, taskHref, taskName } from "./api";
import { Glyph, Mark } from "./marks";
import { AgentLink, agentHref } from "./parts";
import { Dialog } from "./Window";

export type Need = {
  key: string;
  kind: "terminal" | "question" | "merge" | "stuck";
  title: string;
  where: string;
  at: number | null;
  href: string;
  approved?: boolean;
  /** The task it is in, as `repo id`. */
  task: string | null;
};

const MARKS: Record<Need["kind"], Mark> = { terminal: "you", question: "you", merge: "merge", stuck: "stuck" };
export const NEXT = { terminal: "an agent waiting", question: "a question", merge: "a merge", stuck: "a stuck agent" };

export const questionHref = (repo: string, q: { id: number; task_id: string | null }) =>
  q.task_id ? taskHref(repo, q.task_id, "decision", q.id) : `#/needs?at=${enc(`q-${repo}-${q.id}`)}`;

export const asksMerge = (p: TaskPR) => p.state === "open" && p.stage === "Merge ready" && !p.approved_at;

/** A merge question is shown by its pull requests while one of them waits for approval. */
export const shownByPull = (q: Question, prs: TaskPR[]) =>
  q.merge && prs.some((p) => asksMerge(p) && !p.draft && q.prs.some((x) => x.url === p.url));

/** Everything that waits on the person, in the order the page shows it. */
export function needs(state: State): Need[] {
  const all = <T,>(list: (r: RepoState) => T[]) => state.repos.flatMap((r) => list(r).map((x) => ({ x, r })));
  const inTask = (task: { id: string; title: string | null } | null, r: RepoState) => (task ? taskName(task) : `${r.name}, no task`);
  const waiting = all((r) => r.menus).map(({ x, r }): Need => ({
    key: `terminal ${r.id} ${x.name}`, kind: "terminal", title: x.name, at: x.last_activity, task: x.task && `${r.id} ${x.task.id}`,
    where: `Waiting in its terminal, ${inTask(x.task, r)}`, href: agentHref(r.id, x.name, x.created_at, "terminal", x.task?.id),
  }));
  const asked = all((r) => {
    const prs = r.tasks.flatMap((t) => t.prs);
    return r.questions.filter((q) => !shownByPull(q, prs));
  }).sort((a, b) => b.x.created_at - a.x.created_at).map(({ x, r }): Need => ({
    key: `question ${r.id} ${x.id}`, kind: "question", title: x.body, at: x.created_at, task: x.task_id && `${r.id} ${x.task_id}`, href: questionHref(r.id, x),
    where: x.request ? `About your new task in ${r.name}` : x.task_id ? `Question in ${taskName({ id: x.task_id, title: x.task_title })}` : `Question from ${x.asker}`,
  }));
  const merges = all((r) => r.tasks.flatMap((t) => t.prs.filter((p) => p.state === "open" && p.stage === "Merge ready").map((p) => ({ p, t }))))
    .sort((a, b) => Number(Boolean(a.x.p.approved_at)) - Number(Boolean(b.x.p.approved_at)) || (b.x.p.stage_at ?? 0) - (a.x.p.stage_at ?? 0))
    .map(({ x: { p, t }, r }): Need => ({
      key: `merge ${p.url}`, kind: "merge", title: p.title || `Pull request ${p.number}`, at: p.stage_at ?? null, task: `${r.id} ${t.id}`,
      where: `${p.approved_at ? "You approved it, in" : "Merge ready in"} ${taskName(t)}`,
      href: pullHref(r.id, p.url, "decision"), approved: Boolean(p.approved_at),
    }));
  const stuck = all((r) => r.stuck).map(({ x, r }): Need => ({
    key: `stuck ${r.id} ${x.name}`, kind: "stuck", title: x.name, at: x.last_activity, task: x.task && `${r.id} ${x.task.id}`,
    where: `${x.gone ? "Its pane is gone" : "Stuck"}, in ${inTask(x.task, r)}${x.unread ? `, ${x.unread} unread` : ""}`,
    href: agentHref(r.id, x.name, x.created_at, x.gone ? undefined : "terminal", x.task?.id),
  }));
  return [...waiting, ...asked, ...merges, ...stuck];
}

function Between({ q, repo, now }: { q: Question; repo: RepoState; now: number }) {
  const [said, setSaid] = useState<string | null>(null);
  return (
    <div className="between">
      <p>{q.body}</p>
      <span className="q">
        <AgentLink repo={repo.id} name={q.asker} at={q.created_at} /> to <AgentLink repo={repo.id} name={q.target} at={q.created_at} />, {repo.name}, open {span(now - q.created_at)}
      </span>
      <button
        className="b"
        onClick={async () => {
          const r = await post(`/api/q/${enc(repo.id)}/${q.id}/escalate`);
          setSaid(r.ok ? "It is yours now, and moves to Needs you." : r.error || "that did not work");
        }}
      >
        Take it myself
      </button>
      {said && <span className="q" role="status">{said}</span>}
    </div>
  );
}

export function NeedsCard({ state, rows, hash, children }: { state: State; rows: Need[]; hash: string; children?: React.ReactNode }) {
  const [asking, setAsking] = useState(false);
  const between = state.repos.flatMap((r) => r.between.map((q) => ({ q, r })));
  const stuck = rows.filter((n) => n.kind === "stuck").length;
  return (
    <section className="card" aria-label="Needs you">
      <div className="ch">
        Needs you <span className="cnt">{rows.filter((n) => !n.approved).length}</span>
        <span className="sp" />
        {stuck > 0 && <span className="bad stuck-n">{stuck} stuck</span>}
      </div>
      <div className="scr needs-list">
        {rows.length === 0 && <div className="lab">Nothing waits on you.</div>}
        {rows.map((n) => (
          <a key={n.key} href={n.href} className={`it${n.href === hash ? " on" : ""}`} title={n.title}>
            <Glyph mark={n.approved ? "done" : MARKS[n.kind]} />
            <span className={`t el${n.kind === "question" || n.kind === "merge" ? "" : " m"}`}>{n.title}</span>
            <span className="r">{n.at ? span(state.now - n.at) : ""}</span>
            <span className="s el">{n.where}</span>
          </a>
        ))}
        {between.length > 0 && (
          <div className="lab"><button className="lk" onClick={() => setAsking(true)}>{plural(between.length, "question")} between agents</button></div>
        )}
      </div>
      {children}
      {asking && (
        <Dialog title="Questions between agents" onClose={() => setAsking(false)}>
          {between.length === 0 && <p>None are open.</p>}
          {between.map(({ q, r }) => <Between key={`${r.id} ${q.id}`} q={q} repo={r} now={state.now} />)}
        </Dialog>
      )}
    </section>
  );
}
