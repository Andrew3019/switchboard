import { Suspense, lazy, useEffect, useState } from "react";
import { AgentFull, Node, RepoState, State, TaskName, ago, enc, plural, post, taskHref, taskName } from "./api";
import { Conversation } from "./Conversation";
import { isCommand, takeTyped, useDraft, usePoll, useStored, useTitle } from "./hooks";
import { NotThere, StageTag } from "./parts";
import { QuestionCard } from "./Question";
import { TaskNav } from "./Terminals";

export const Screen = lazy(() => import("./Screen"));

type View = "conversation" | "terminal";
type Page = { now: number; agent: AgentFull; task: TaskName | null; nodes: Node[]; questions: RepoState["questions"] };
type Preview = {
  helpers: string[];
  closes: boolean;
  why: string[];
  force: boolean;
  still: string[];
  unread: Record<string, number>;
  spaces: string[];
  kept: { name: string; reason: string }[];
  terminals: string[];
  panes: string[];
  branch: string | null;
  codex: boolean;
};

function doing(a: AgentFull, now: number): string {
  if (a.closed) return a.closed_at ? `Closed ${ago(now, a.closed_at)}` : "Closed";
  if (a.gone) return "Its pane is gone";
  if (a.menu) return "Waiting in its terminal";
  if (a.herdr === "working") return "Working";
  if (a.finished) return "Finished";
  const said = a.derived === "working" ? "idle" : a.derived || "idle";
  return said.charAt(0).toUpperCase() + said.slice(1);
}

function CloseAgent({ url, name, onDone }: { url: string; name: string; onDone: () => void }) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    post(`${url}/preview`).then((r) =>
      r.ok ? setPreview(r.result as Preview) : setError(r.error || "the check failed"));
  }, [url]);
  const p = preview;
  const unread = p ? Object.entries(p.unread) : [];
  return (
    <div role="region" aria-label="Confirm closing this agent" className="confirm">
      <div className="strong">Close {name}?</div>
      {!p && !error && <div>Checking what goes with it…</div>}
      {p && (
        <>
          {p.why.length > 0 && <div className="warn-text">sb refuses: {p.why.join("; ")}</div>}
          {p.closes && (
            <ul>
              {p.helpers.length > 0 && <li>Closes {plural(p.helpers.length, "helper")} under it: {p.helpers.join(", ")}.</li>}
              {unread.map(([n, count]) => <li key={n} className="warn-text">{n} has {plural(count, "message")} it has not read.</li>)}
              {p.spaces.length > 0 ? (
                <>
                  <li className="warn-text">
                    Its worktree goes too, so it cannot be brought back afterwards.
                    {p.branch && <> Commits that are not merged stay on the branch <span className="mono">{p.branch}</span>.</>}
                  </li>
                  <li>{p.codex ? "Its conversation goes too, because Codex keeps it with the worktree." : "Its conversation can still be read."}</li>
                  {p.terminals.length > 0 && <li>Closes {plural(p.terminals.length, "idle terminal")}: {p.terminals.join(", ")}.</li>}
                </>
              ) : (
                <li>You can bring it back later.</li>
              )}
              {p.kept.map((k) => <li key={k.name}>Its worktree stays: {k.reason}</li>)}
            </ul>
          )}
          {!p.closes && p.still.length > 0 && <div className="warn-text">It cannot be closed from here.</div>}
        </>
      )}
      {error && <div className="err-msg">{error}</div>}
      <div className="row">
        <button
          className="btn danger-solid"
          disabled={busy || !p?.closes}
          onClick={async () => {
            setBusy(true);
            setError(null);
            const r = await post(`${url}/close`, { shown: p });
            setBusy(false);
            if (r.changed) setPreview(r.changed as Preview);
            if (r.ok) onDone();
            else setError(r.error || "close failed");
          }}
        >
          {busy ? "Closing…" : p?.force ? "Close anyway" : "Close agent"}
        </button>
        <button className="btn" onClick={onDone}>Cancel</button>
      </div>
    </div>
  );
}

function MessageBox({ url, agent, draft, toTerminal, sent }: {
  url: string; agent: AgentFull; draft: string; toTerminal: (text: string) => void; sent: () => void;
}) {
  const [text, setText] = useDraft(draft);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const command = isCommand(text);
  async function act(verb: "tell" | "stop") {
    if (verb === "tell" && command) {
      toTerminal(text.trim());
      return setText("");
    }
    setBusy(true);
    const r = await post(`${url}/${verb}`, verb === "tell" ? { text } : {});
    setBusy(false);
    if (!r.ok) return setMsg({ ok: false, text: r.error || "failed" });
    if (verb === "tell") setText("");
    setMsg(verb === "stop" ? { ok: true, text: r.stopped ? "Stopped." : "It had already finished, so nothing was pressed." } : null);
    sent();
  }
  return (
    <div className="field">
      <label className="lbl" htmlFor="agent-message">Message {agent.name}</label>
      <textarea id="agent-message" rows={3} value={text} onChange={(e) => setText(e.target.value)} />
      <div className="row">
        <button className="btn primary" disabled={busy || !text.trim()} onClick={() => act("tell")}>
          {command ? "Type it in the terminal" : "Send"}
        </button>
        {agent.herdr === "working" && <button className="btn" disabled={busy} onClick={() => act("stop")}>Stop</button>}
        {command && <span className="small muted">This only runs in the terminal. Press Enter there.</span>}
        {msg && <span className={msg.ok ? "ok-msg" : "err-msg"}>{msg.text}</span>}
      </div>
    </div>
  );
}

export function AgentPage({ repo, name, at, show, state }: {
  repo: string; name: string; at: string; show: View | null; state: State;
}) {
  useTitle(name);
  const url = `/api/agent/${enc(repo)}/${enc(name)}`;
  const { data, error, missing, load } = usePoll<Page>(`${url}${at ? `?at=${enc(at)}` : ""}`, 2000);
  const [last, setLast] = useStored<View>("sb:agent-view", "conversation");
  const [view, setView] = useState<View>(show || last);
  const [typed, setTyped] = useState(() => takeTyped(repo, name));
  const [closing, setClosing] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const inRepo = state.repos.find((r) => r.id === repo);
  if (missing || !inRepo) return <NotThere what="There is no such agent." />;
  if (!data) return <main className="empty">{error ? `Cannot read this agent: ${error.message}` : "Loading…"}</main>;
  const a = data.agent;
  const live = !a.closed && !a.gone;
  const seen: View = live ? view : "conversation";
  const pick = (v: View) => {
    setView(v);
    setLast(v);
  };
  return (
    <main className="desk">
      <TaskNav
        repo={inRepo}
        task={data.task}
        nodes={data.nodes}
        now={data.now}
        agent={a}
        folder={a.closed ? null : a.folder}
      />
      <section className="desk-main">
        <div className="small muted">
          {data.task ? <a href={taskHref(repo, data.task.id)}>{taskName(data.task)}</a> : <a href="#/terminals">Terminals</a>} / {inRepo.name}
        </div>
        <div className="row baseline">
          <h1 className="ptitle mono">{a.name}</h1>
          <StageTag stage={data.task?.stage?.stage} />
          <span className={`pill${a.menu ? " amber" : ""}`}>{doing(a, data.now)}</span>
          <span className="push" />
          {live && (
            <button
              className="link small"
              title="Moves focus inside herdr. It cannot bring the herdr window to the front."
              onClick={async () => {
                const r = await post(`${url}/focus`);
                setMsg(r.ok ? { ok: true, text: "Focused in herdr." } : { ok: false, text: r.error || "focus failed" });
              }}
            >
              Focus in herdr
            </button>
          )}
          {!a.closed && <button className="btn small-btn danger" onClick={() => setClosing(!closing)}>Close agent</button>}
          {(a.closed || a.gone) && a.can_return && (
            <button
              className="btn small-btn primary"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                const r = await post(`${url}/restore`);
                setBusy(false);
                setMsg(r.ok ? { ok: true, text: "It is back." } : {
                  ok: false, text: `${r.error || "It did not come back."}${a.branch_left ? ` Its work is on the branch ${a.branch}.` : ""}`,
                });
                load();
              }}
            >
              {busy ? "Bringing it back…" : "Bring back"}
            </button>
          )}
        </div>
        {a.about && <div className="muted">{a.about}</div>}
        {msg && <div className={msg.ok ? "ok-msg" : "err-msg"}>{msg.text}</div>}
        {closing && <CloseAgent url={url} name={a.name} onDone={() => { setClosing(false); load(); }} />}
        {live && (
          <div className="seg" role="tablist" aria-label="What to show">
            {(["conversation", "terminal"] as View[]).map((v) => (
              <button key={v} role="tab" aria-selected={seen === v} className={seen === v ? "on" : ""} onClick={() => pick(v)}>
                {v === "conversation" ? "Conversation" : "Terminal"}
              </button>
            ))}
          </div>
        )}
        {seen === "terminal" ? (
          <Suspense fallback={<div className="muted">Loading the terminal…</div>}>
            <Screen kind="agent" repo={repo} id={a.name} agent typed={typed || undefined} onTyped={() => setTyped("")} />
          </Suspense>
        ) : (
          <>
            <Conversation key={a.created_at} repo={repo} agent={a} terminal={live ? () => pick("terminal") : null} />
            {data.questions.map((q) => (
              <QuestionCard key={q.id} q={q} repo={repo} now={data.now} page={`agent?repo=${enc(repo)}&name=${enc(name)}&at=${a.created_at}`} />
            ))}
            {live && (
              <MessageBox
                url={url}
                agent={a}
                draft={`sb:message-agent:${repo}:${a.name}:${a.created_at}`}
                toTerminal={(text) => { setTyped(text); setView("terminal"); }}
                sent={load}
              />
            )}
          </>
        )}
        {!live && !a.can_return && (
          <div className="small muted">
            {a.worktree_gone ? "Its worktree is gone, so it cannot be brought back." : "It cannot be brought back."}
            {a.branch && (a.branch_left
              ? <> Its work is on the branch <span className="mono">{a.branch}</span>.</>
              : <> Its branch <span className="mono">{a.branch}</span> is gone too.</>)}
          </div>
        )}
        {!live && a.can_return && <div className="small muted">Bring it back to send a message.</div>}
      </section>
    </main>
  );
}
