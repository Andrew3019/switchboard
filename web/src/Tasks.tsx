import { useState } from "react";
import { PR, RepoState, State, Task, ago, plural, pullHref, span, taskHref, taskName } from "./api";
import { ACTIVITY, Glyph, StageBar } from "./marks";
import { Ordering } from "./order";
import { entryText } from "./parts";
import { Dialog } from "./Window";

export const changedAt = (t: Task) => t.newest?.at ?? t.created_at;

export const TABS = ["decision", "pulls", "timeline", "files", "agent", "stats"] as const;
export type Tab = (typeof TABS)[number];

function TaskRow({ repo, t, now, on, tab, drag }: {
  repo: RepoState; t: Task; now: number; on: boolean; tab?: Tab | ""; drag?: ReturnType<Ordering["row"]>;
}) {
  return (
    <a href={taskHref(repo.id, t.id, tab)} className={`it${on ? " on" : ""}`} title={[t.newest ? entryText(t.newest) : taskName(t), ...(t.stage?.latest.length ? t.stage.latest : t.stage?.stage ? [t.stage] : []).map((x) => `${x.stage}${x.assumed ? ", assumed" : ""}${x.at ? `, set ${ago(now, x.at)}` : ""}`)].filter(Boolean).join("\n")} {...drag}>
      <Glyph mark={ACTIVITY[t.activity].mark} />
      <span className={`t el${t.finished ? " over" : ""}`}>{taskName(t)}</span>
      <span className={`r${t.activity === "stuck" ? " bad" : ""}`}>{span(now - (t.finished_at ?? changedAt(t)))}</span>
      <span className="s">
        <StageBar stage={t.stage?.stage} assumed={t.stage?.assumed} under={t.stage?.latest.slice(1).map((x) => x.stage)} />
        {t.prs.length > 0 && <span>{plural(t.prs.length, "PR")}{t.unchecked && ", not checked"}</span>}
      </span>
    </a>
  );
}

const troubles = (r: RepoState) => [
  r.error && `Cannot read this repo's store: ${r.error}`,
  r.status_error && `sb status failed here: ${r.status_error}`,
  r.pr_error && `Pull requests were not checked: ${r.pr_error}`,
  ...(r.comment_errors ?? []),
].filter((x): x is string => Boolean(x));

export function TasksCard({ state, order, at, tabs, tab, openRepo, terminals }: {
  state: State; order: Ordering; at: { repo: string; task: string } | null; tabs: Record<string, Tab | "">; tab?: Tab; openRepo: () => void; terminals: boolean;
}) {
  const [finished, setFinished] = useState(false);
  const [loose, setLoose] = useState(false);
  const { groups } = order;
  const open = groups.reduce((n, g) => n + g.tasks.length, 0);
  const free = state.repos.flatMap((r) => r.no_task.map((p): { r: RepoState; p: PR } => ({ r, p })));
  const over = state.repos
    .flatMap((r) => r.tasks.filter((t) => t.finished).map((t) => ({ r, t })))
    .sort((a, b) => (b.t.finished_at ?? 0) - (a.t.finished_at ?? 0));
  const here = (r: RepoState, t: Task) => at?.repo === r.id && at.task === t.id;
  return (
    <section className="card" aria-label="Tasks">
      <div className="ch">Tasks <span className="n">{open || ""}</span></div>
      <div className="scr" data-list>
        {open === 0 && (
          <div className="lab">
            No tasks yet. Type what you want done in New task, or open another repo.
            <button className="lk" onClick={openRepo}>Open a repo</button>
          </div>
        )}
        {groups.map(({ repo, tasks, folded }) => {
          const wrong = troubles(repo);
          if (!tasks.length && !wrong.length) return null;
          return (
            <div key={repo.checkout}>
              <button className="lab fold" aria-expanded={!folded} onClick={() => order.fold(repo)} title={repo.checkout} {...order.row(repo)}>
                <span>{folded ? "\u25B8" : "\u25BE"} {repo.name}</span>
                {wrong.length > 0 && <span className="bad el" title={wrong.join("\n")}>{wrong.join(". ")}</span>}
                <span>{tasks.length}</span>
              </button>
              {!folded && tasks.map((t) => (
                <TaskRow key={t.id} repo={repo} t={t} now={state.now} on={here(repo, t)} tab={tabs[t.id] ?? tab} drag={order.row(repo, t.id)} />
              ))}
            </div>
          );
        })}
        {terminals && <div className="lab"><a className="lk" href="#/terminals">Terminals</a></div>}
        {free.length > 0 && <div className="lab"><button className="lk" onClick={() => setLoose(true)}>{plural(free.length, "pull request")} with no task</button></div>}
        {over.length > 0 && (
          <div className="lab">
            <button className="lk" aria-expanded={finished} onClick={() => setFinished(!finished)}>{finished ? "Hide finished" : `Show finished (${over.length})`}</button>
          </div>
        )}
        {finished && over.map(({ r, t }) => <TaskRow key={`${r.id} ${t.id}`} repo={r} t={t} now={state.now} on={here(r, t)} tab={tabs[t.id] ?? tab} />)}
      </div>
      {loose && (
        <Dialog title="Pull requests with no task" onClose={() => setLoose(false)}>
          <p className="q">Your open pull requests that belong to no task. Pick one to give it a task, or to ignore it.</p>
          {free.map(({ r, p }) => (
            <a key={p.url} href={pullHref(r.id, p.url)} className="agr" onClick={() => setLoose(false)}>
              <span className="el">{p.title}</span><span className="sp" /><span className="q">{r.name}, {p.checks || "no checks"}</span>
            </a>
          ))}
        </Dialog>
      )}
    </section>
  );
}
