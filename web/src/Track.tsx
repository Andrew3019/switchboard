import { useState } from "react";
import { RepoState, State, Stage, Task, TaskPR, plural, pullHref, span, taskHref, taskName } from "./api";
import { useTitle } from "./hooks";
import { ACTIVITY, Glyph, STAGES, StageBar } from "./marks";
import { Ordering } from "./order";
import { pullName, setWhen } from "./parts";
import { TrackWork } from "./Stats";
import { changedAt } from "./Tasks";

const stageOf = (p: TaskPR): Stage => (p.state !== "open" ? "Done" : p.stage ?? "Building");

/** The stages of work in a task that no pull request stands for. */
function withoutPull(t: Task): Stage[] {
  const open = t.prs.filter((p) => p.state === "open" && p.stage);
  const own = (t.stage?.counts ?? []).filter((c) => c.stage !== "Done" && c.n > open.filter((p) => p.stage === c.stage).length).map((c) => c.stage);
  if (own.length || open.length || !t.stage?.stage) return own;
  return t.stage.stage === "Done" && t.prs.length ? [] : [t.stage.stage];
}

const Mark = ({ t }: { t: Task }) => <Glyph mark={t.activity === "needs you" ? "idle" : ACTIVITY[t.activity].mark} />;

function Chip({ repo, p, now }: { repo: string; p: TaskPR; now: number }) {
  return (
    <a className={`chip el${p.stage === "Merge ready" && p.state === "open" ? " rdy" : ""}`} href={pullHref(repo, p.url)} title={[pullName(p), p.state === "open" && setWhen(now, p.stage_at, p.stage_assumed)].filter(Boolean).join(", ")} data-still draggable={false}>
      {p.state === "closed" && <span className="q">Closed, not merged: </span>}{pullName(p)}
    </a>
  );
}

function Row({ repo, t, now, drag }: { repo: RepoState; t: Task; now: number; drag?: ReturnType<Ordering["row"]> }) {
  const own = withoutPull(t);
  const at = STAGES.indexOf(t.stage?.stage ?? "Clarifying");
  return (
    <div className="trr" {...drag}>
      <span className="name"><Mark t={t} /><a className="el" href={taskHref(repo.id, t.id)} title={taskName(t)} draggable={false}>{taskName(t)}</a></span>
      {STAGES.map((s, i) => {
        const prs = t.prs.filter((p) => stageOf(p) === s);
        const alone = own.includes(s);
        return (
          <span key={s} className={!prs.length && !alone && i < at ? "past" : ""}>
            {prs.map((p) => <Chip key={p.url} repo={repo.id} p={p} now={now} />)}
            {alone && <span className="chip own el" title={setWhen(now, t.stage?.at, t.stage?.assumed) ?? undefined}>No PR yet{t.stage?.assumed && ", assumed"}</span>}
          </span>
        );
      })}
      <span className={`q${t.activity === "stuck" ? " bad" : ""}`}>{span(now - (t.finished_at ?? changedAt(t)))}</span>
      <TrackWork repo={repo.id} task={t.id} />
    </div>
  );
}

function PhoneRow({ repo, t, now }: { repo: RepoState; t: Task; now: number }) {
  return (
    <div className="tph">
      <a className="it" href={taskHref(repo.id, t.id)}><Mark t={t} /><span className="t el">{taskName(t)}</span><span className="r">{span(now - changedAt(t))}</span></a>
      <TrackWork repo={repo.id} task={t.id} />
      {t.prs.map((p) => (
        <a key={p.url} className="tpr" href={pullHref(repo.id, p.url)}>
          {p.state === "closed" ? <span className="q">Closed, not merged</span> : <StageBar stage={stageOf(p)} assumed={p.stage_assumed} />}
          <span className="el">{pullName(p)}</span>
        </a>
      ))}
      {withoutPull(t).map((s) => <div key={s} className="tpr"><StageBar stage={s} assumed={t.stage?.assumed} /><span className="q">No PR yet</span></div>)}
    </div>
  );
}

/** How far every task is: a row each, with its pull requests in the column of their stage. */
export function TrackView({ state, order, phone }: { state: State; order: Ordering; phone: boolean }) {
  useTitle("Track");
  const [finished, setFinished] = useState(false);
  const { groups } = order;
  const open = groups.flatMap((g) => g.tasks);
  const over = state.repos.flatMap((r) => r.tasks.filter((t) => t.finished).map((t) => ({ r, t }))).sort((a, b) => (b.t.finished_at ?? 0) - (a.t.finished_at ?? 0));
  const count = (s: Stage) => open.reduce((n, t) => n + t.prs.filter((p) => stageOf(p) === s).length + Number(withoutPull(t).includes(s)), 0);
  const fold = over.length > 0 && <button className="tb" aria-expanded={finished} onClick={() => setFinished(!finished)}>{finished ? "Hide finished" : `Show finished (${over.length})`}</button>;
  const empty = !open.length && <p className="lab">No tasks yet. Each one gets a row here, with its pull requests in the column of their stage.</p>;
  if (phone) {
    return (
      <section className="card" aria-label="Track">
        <div className="ch">Track<span className="sp" />{fold}</div>
        <div className="scr">
          {empty}
          {groups.filter((g) => g.tasks.length).map(({ repo, tasks }) => (
            <div key={repo.checkout}><div className="trg">{repo.name}</div>{tasks.map((t) => <PhoneRow key={t.id} repo={repo} t={t} now={state.now} />)}</div>
          ))}
          {finished && over.map(({ r, t }) => <PhoneRow key={`${r.id} ${t.id}`} repo={r} t={t} now={state.now} />)}
        </div>
      </section>
    );
  }
  return (
    <div className="right plain">
      <header className="hdr">
        <div className="l1">
          <h3>Track</h3>
          <span className="q el">{plural(open.length, "task")}. Click a task or a pull request to open it in the Workbench.</span>
          <span className="sp" />{fold}
        </div>
      </header>
      <section className="card">
        <div className="scr track" data-list>
          <div className="th0">
            <span>Task</span>
            {STAGES.map((s) => <span key={s}>{s}<span className="q">{count(s) || "None"}</span></span>)}
            <span>Last<span className="q">change</span></span>
            <span>Lines<span className="q">Worked</span></span>
          </div>
          {empty}
          {groups.filter((g) => g.tasks.length).map(({ repo, tasks, folded }) => (
            <div key={repo.checkout}>
              <button className="trg fold" aria-expanded={!folded} onClick={() => order.fold(repo)} title={repo.checkout} {...order.row(repo)}>
                <span>{folded ? "\u25B8" : "\u25BE"} {repo.name}</span><span className="n">{tasks.length}</span>
              </button>
              {!folded && tasks.map((t) => <Row key={t.id} repo={repo} t={t} now={state.now} drag={order.row(repo, t.id)} />)}
            </div>
          ))}
          {finished && <div className="trg">Finished</div>}
          {finished && over.map(({ r, t }) => <Row key={`${r.id} ${t.id}`} repo={r} t={t} now={state.now} />)}
        </div>
      </section>
    </div>
  );
}
