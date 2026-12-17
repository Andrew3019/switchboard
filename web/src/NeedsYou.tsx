import { useState } from "react";
import { Question, RepoState, State, ago, enc, post, span } from "./api";
import { useTitle } from "./hooks";
import { AgentLink, PullLink, TaskLink, agentHref } from "./parts";
import { QuestionCard } from "./Question";

function Between({ q, repo, now }: { q: Question; repo: RepoState; now: number }) {
  const [msg, setMsg] = useState<string | null>(null);
  return (
    <div className="side-item">
      <span className="prose small-prose">{q.body}</span>
      <span className="small muted">
        <AgentLink repo={repo.id} name={q.asker} at={q.created_at} /> to <AgentLink repo={repo.id} name={q.target} at={q.created_at} /> · {repo.name} · open {span(now - q.created_at)}
      </span>
      <div>
        <button
          className="btn small-btn"
          onClick={async () => {
            const r = await post(`/api/q/${enc(repo.id)}/${q.id}/escalate`);
            setMsg(r.ok ? "Now yours: it moves to the left on the next refresh." : r.error || "failed");
          }}
        >
          Take it myself
        </button>
      </div>
      {msg && <span className="small">{msg}</span>}
    </div>
  );
}

const NEW = "new";
const group = (q: Question) => (q.request ? NEW : q.task_id);

export function NeedsYou({ state, repos }: { state: State; repos: RepoState[] }) {
  const now = state.now;
  const asking = repos.filter((r) => r.questions.length);
  const prs = repos.flatMap((r) =>
    r.tasks.flatMap((t) =>
      t.prs.filter((p) => p.state === "open" && p.stage === "Merge ready").map((p) => ({ p, r })),
    ),
  );
  useTitle("Needs you");
  const stuck = repos.flatMap((r) => r.stuck.map((s) => ({ s, r })));
  const menus = repos.flatMap((r) => r.menus.map((m) => ({ m, r })));
  const between = repos.flatMap((r) => r.between.map((q) => ({ q, r })));
  return (
    <main className="needs">
      <section className="qcol" aria-label="Questions for you">
        {menus.map(({ m, r }) => (
          <article key={`${r.id}-${m.name}`} className="card side-card">
            <div className="row baseline">
              <AgentLink repo={r.id} name={m.name} at={m.created_at} />
              <span className="pill amber">Waiting in its terminal</span>
              <span className="small muted">{r.name}{m.task && <> · <TaskLink repo={r.id} task={m.task} /></>}</span>
              <a href={agentHref(r.id, m.name, m.created_at, "terminal")} className="btn small-btn push">Open the terminal</a>
            </div>
          </article>
        ))}
        {asking.length === 0 && menus.length === 0 && (
          <div className="empty">
            <h2>Nothing is waiting on you.</h2>
            <p className="muted">Questions agents ask you appear here within a couple of seconds.</p>
          </div>
        )}
        {asking.map((r) => {
          const tasks = [...new Set(r.questions.map(group))];
          return (
            <div key={r.id} className="repo-block">
              <div className="repo-head">
                <h2>{r.name}</h2>
                <span className="mono small muted">{r.checkout}</span>
              </div>
              {tasks.map((task) => {
                const qs = r.questions.filter((q) => group(q) === task);
                return (
                  <div key={task} className="tree-group">
                    <div className="tree-line">
                      <span className="lbl">Task</span>
                      {task === NEW ? (
                        <a href="#/activity" className="strong">New task</a>
                      ) : task ? (
                        <TaskLink repo={r.id} task={{ id: task, title: qs[0].task_title }} />
                      ) : (
                        <span className="strong">No task</span>
                      )}
                    </div>
                    {qs.map((q) => (
                      <QuestionCard key={q.id} q={q} repo={r.id} now={now} page="needs" />
                    ))}
                  </div>
                );
              })}
            </div>
          );
        })}
      </section>

      <aside className="side" aria-label="Also worth a look">
        <div className="small muted">For visibility. Nothing here is waiting on an answer.</div>
        <section className="card side-card">
          <h2 className="lbl">Merge ready</h2>
          {prs.length === 0 && <span className="small muted">None</span>}
          {prs.map(({ p, r }) => (
            <div key={`${r.id}-${p.url}`} className="side-item">
              <PullLink repo={r.id} pr={p} />
              <span className="small muted">
                {[r.name, p.draft && "draft", p.checks || "no checks", p.approved_at && `you approved it ${ago(now, p.approved_at)}`]
                  .filter(Boolean).join(" · ")}
              </span>
            </div>
          ))}
          {repos.filter((r) => r.pr_error).map((r) => (
            <span key={r.id} className="small err-msg">{r.name}: gh failed ({r.pr_error})</span>
          ))}
        </section>
        <section className="card side-card">
          <h2 className="lbl">Stuck or gone</h2>
          {stuck.length === 0 && <span className="small muted">None</span>}
          {stuck.map(({ s, r }) => (
            <div key={`${r.id}-${s.name}`} className="stuck">
              <span className="dot" style={{ background: s.gone ? "var(--red)" : "var(--orange)", marginTop: 6 }} />
              <div className="side-item">
                <AgentLink repo={r.id} name={s.name} at={s.created_at} />
                <span className="small muted">
                  {r.name} · {s.gone ? "pane gone" : `stalled, idle ${span(s.idle || 0)}`}
                  {s.unread ? ` · ${s.unread} unread` : ""}
                </span>
              </div>
            </div>
          ))}
        </section>
        <section className="card side-card">
          <h2 className="lbl">Questions between agents</h2>
          {between.length === 0 && <span className="small muted">None</span>}
          {between.map(({ q, r }) => (
            <Between key={`${r.id}-${q.id}`} q={q} repo={r} now={now} />
          ))}
        </section>
      </aside>
    </main>
  );
}
