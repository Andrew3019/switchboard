import { ReactNode, Suspense, lazy, useState } from "react";
import { AgentFull, FullTask, Node, RepoState, State, TaskName, Term, enc, post, taskHref, taskName } from "./api";
import { usePoll, useTitle } from "./hooks";
import { AgentLink, NotThere } from "./parts";
import { dotColor, say } from "./Tree";

const Screen = lazy(() => import("./Screen"));
const POLL_MS = 5000;

export const useTerminals = () => usePoll<{ terminals: Term[] }>("/api/terminals", POLL_MS);

export const terminalHref = (t: { id: string; repo: string | null }, task?: string) =>
  `#/terminal?repo=${enc(t.repo || "")}&id=${enc(t.id)}${task ? `&task=${enc(task)}` : ""}`;

const runs = (t: Term) =>
  t.agent ? `${t.agent}, started by hand, ${t.state === "working" ? "working" : t.state === "blocked" ? "waiting for you" : "idle"}` : t.running || "Idle";

function TerminalButtons({ t, after }: { t: Term; after: () => void }) {
  const [name, setName] = useState<string | null>(null);
  const [running, setRunning] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const url = `/api/terminal/-/${enc(t.id)}`;
  async function close(sure: string | null) {
    const r = await post(`${url}/close`, { running: sure });
    setRunning(r.running ?? null);
    setError(r.error || null);
    if (r.ok) after();
  }
  return (
    <>
      <button className="btn small-btn" onClick={() => setName(name === null ? t.name : null)}>Rename</button>
      <button className="btn small-btn danger" onClick={() => close(null)}>Close</button>
      {name !== null && (
        <form
          className="row full"
          onSubmit={async (e) => {
            e.preventDefault();
            const r = await post(`${url}/rename`, { name });
            setError(r.error || null);
            if (r.ok) {
              setName(null);
              after();
            }
          }}
        >
          <input aria-label="Terminal name" value={name} autoFocus onChange={(e) => setName(e.target.value)} />
          <button className="btn small-btn primary" disabled={!name.trim()}>Save</button>
        </form>
      )}
      {running && (
        <div className="confirm full" role="region" aria-label="Confirm closing this terminal">
          <div><span className="mono">{running}</span> is running in it. Closing the terminal stops it.</div>
          <div className="row">
            <button className="btn small-btn danger-solid" onClick={() => close(running)}>Close it</button>
            <button className="btn small-btn" onClick={() => setRunning(null)}>Cancel</button>
          </div>
        </div>
      )}
      {error && <div className="err-msg full">{error}</div>}
    </>
  );
}

function TerminalRow({ t, task, after, here }: { t: Term; task?: string; after: () => void; here?: boolean }) {
  return (
    <div className={`term-row${here ? " hot" : ""}`}>
      <a href={terminalHref(t, task)} className="strong">{t.name}</a>
      <span className="small muted wrap">
        <span className="mono">{t.folder.replace(/^\/Users\/[^/]+/, "~")}</span> · {runs(t)}
        {t.finished && <> · <a href={taskHref(t.repo!, t.finished.id)}>{taskName(t.finished)}</a>, finished</>}
      </span>
      <div className="row"><TerminalButtons t={t} after={after} /></div>
    </div>
  );
}

/** Opens a shell in `folders[0]`, after a choice when there are several, and goes to it. */
export function NewTerminal({ repo, folders, task }: { repo: string; folders: string[]; task?: string }) {
  const [picking, setPicking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function open(folder?: string) {
    const r = await post(`/api/terminal/${enc(repo)}/new/open`, { folder });
    if (r.ok) window.location.hash = terminalHref({ id: r.id!, repo }, task);
    else setError(r.error || "it did not open");
  }
  return (
    <div className="field">
      <div>
        <button className="btn small-btn" onClick={() => (folders.length > 1 ? setPicking(!picking) : open(folders[0]))}>New terminal</button>
      </div>
      {picking && folders.map((f) => (
        <button key={f} className="link small mono" onClick={() => open(f)}>{f.split("/").slice(-1)[0]}</button>
      ))}
      {error && <div className="err-msg">{error}</div>}
    </div>
  );
}

const foldersOf = (nodes: Node[]) =>
  [...new Set([...nodes].sort((a, b) => b.created_at - a.created_at).map((n) => n.folder).filter((f): f is string => !!f))];

export function TaskTerminals({ repo, task, nodes, here, folder }: {
  repo: string; task: string; nodes: Node[]; here?: string; folder?: string | null;
}) {
  const { data, error, load } = useTerminals();
  const mine = (data?.terminals ?? []).filter((t) => t.repo === repo && (t.tasks.includes(task) || t.finished?.id === task));
  return (
    <>
      {error && <span className="small muted">{error.message}</span>}
      {data && mine.length === 0 && <span className="small muted">None</span>}
      {mine.map((t) => <TerminalRow key={t.id} t={t} task={task} after={load} here={t.id === here} />)}
      <NewTerminal repo={repo} task={task} folders={folder ? [folder] : foldersOf(nodes)} />
    </>
  );
}

/** The task's other agents and terminals, beside the one being looked at. */
export function TaskNav({ repo, task, nodes, now, agent, terminal, folder }: {
  repo: RepoState; task: TaskName | null; nodes: Node[]; now: number; agent?: AgentFull; terminal?: string; folder?: string | null;
}) {
  if (!task) return null;
  return (
    <nav className="desk-nav" aria-label="In this task">
      <h2 className="lbl">Agents</h2>
      {nodes.map((n) => {
        const here = n.name === agent?.name && n.created_at === agent.created_at;
        return (
          <div key={`${n.name}-${n.created_at}`} className={`node${here ? " hot" : ""}`} style={{ marginLeft: n.depth ? 12 : 0 }}>
            <div className="node-top">
              <span className="dot" style={{ background: dotColor(n) }} />
              <AgentLink repo={repo.id} name={n.name} at={n.created_at} />
            </div>
            <div className="node-say">{say(n, now).slice(0, 80)}</div>
          </div>
        );
      })}
      <h2 className="lbl">Terminals</h2>
      <TaskTerminals repo={repo.id} task={task.id} nodes={nodes} here={terminal} folder={folder} />
    </nav>
  );
}

function CopyAll({ id }: { id: string }) {
  const [said, setSaid] = useState<string | null>(null);
  return (
    <>
      <button
        className="btn small-btn"
        onClick={async () => {
          const r = await post(`/api/terminal/-/${enc(id)}/copy`);
          if (!r.ok) return setSaid(r.error || "copy failed");
          await navigator.clipboard.writeText(r.text!);
          setSaid("Copied.");
        }}
      >
        Copy all
      </button>
      {said && <span className="small muted">{said}</span>}
    </>
  );
}

export function TerminalPage({ repo, id, task, state }: { repo: string; id: string; task: string; state: State }) {
  const { data, error, load } = useTerminals();
  const inTask = usePoll<{ now: number; task: FullTask }>(task ? `/api/task/${enc(repo)}/${enc(task)}?entries=1` : "/api/state", 5000);
  const t = data?.terminals.find((x) => x.id === id);
  useTitle(t?.name || "Terminal");
  const inRepo = state.repos.find((r) => r.id === repo);
  if (data && !t) return <NotThere what="That terminal is closed." />;
  if (!t) return <main className="empty">{error ? error.message : "Loading…"}</main>;
  const full = task ? inTask.data?.task : null;
  return (
    <main className="desk">
      {full && inRepo && <TaskNav repo={inRepo} task={full} nodes={full.nodes} now={inTask.data!.now} terminal={id} />}
      <section className="desk-main">
        <div className="small muted">
          {full ? <a href={taskHref(repo, full.id)}>{taskName(full)}</a> : <a href="#/terminals">Terminals</a>} / {inRepo?.name || "Elsewhere"}
        </div>
        <div className="row baseline">
          <h1 className="ptitle">{t.name}</h1>
          <span className="small muted wrap"><span className="mono">{t.folder}</span> · {runs(t)}</span>
          <span className="push" />
          {!t.agent && <CopyAll id={id} />}
          <TerminalButtons t={t} after={load} />
        </div>
        {task && t.main && (
          <div className="small">This is the repo's main checkout, so it is listed on the <a href="#/terminals">Terminals page</a> and not in the task.</div>
        )}
        <Suspense fallback={<div className="muted">Loading the terminal…</div>}>
          <Screen kind="terminal" repo={repo} id={id} agent={!!t.agent} />
        </Suspense>
      </section>
    </main>
  );
}

function OpenRepo() {
  const near = usePoll<{ near: string[] }>("/api/repos", 30000);
  const [folder, setFolder] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  async function open(path: string) {
    setBusy(true);
    const r = await post("/api/repo/-/-/open", { folder: path });
    setBusy(false);
    setMsg(r.ok ? { ok: true, text: "Opened. It is now everywhere in this page." } : { ok: false, text: r.error || "it did not open" });
    if (r.ok) setFolder("");
    near.load();
  }
  return (
    <section className="card side-card">
      <h2 className="lbl">Open a repo</h2>
      {(near.data?.near.length ?? 0) > 0 && <span className="small muted">Next to the repos you already have:</span>}
      <div className="row">
        {near.data?.near.map((p) => (
          <button key={p} className="btn small-btn" title={p} disabled={busy} onClick={() => open(p)}>{p.split("/").pop()}</button>
        ))}
      </div>
      <form className="row" onSubmit={(e) => { e.preventDefault(); open(folder); }}>
        <input aria-label="Folder of a git repo" placeholder="Or type a folder, such as ~/Code/another" value={folder} onChange={(e) => setFolder(e.target.value)} />
        <button className="btn small-btn" disabled={busy || !folder.trim()}>Open</button>
      </form>
      {msg && <div className={msg.ok ? "ok-msg" : "err-msg"}>{msg.text}</div>}
    </section>
  );
}

function Group({ title, where, children }: { title: string; where?: string; children: ReactNode }) {
  return (
    <section className="repo-block">
      <div className="repo-head"><h2>{title}</h2>{where && <span className="mono small muted">{where}</span>}</div>
      {children}
    </section>
  );
}

export function TerminalsPage({ state, repos, filter }: { state: State; repos: RepoState[]; filter: string | null }) {
  useTitle("Terminals");
  const { data, error, load } = useTerminals();
  const free = (data?.terminals ?? []).filter((t) => t.tasks.length === 0);
  const other = free.filter((t) => !t.repo);
  return (
    <main className="activity">
      {error && <div className="err-msg">{error.message}</div>}
      {repos.map((r) => {
        const mine = free.filter((t) => t.repo === r.id);
        return (
          <Group key={r.id} title={r.name} where={r.checkout}>
            {(r.dispatchers.length > 0 || mine.length > 0) && (
              <div className="card side-card">
                {r.dispatchers.map((n) => (
                  <div key={n.name} className="term-row">
                    <AgentLink repo={r.id} name={n.name} at={n.created_at} />
                    <span className="small muted">Dispatcher · {say(n, state.now)}</span>
                  </div>
                ))}
                {mine.map((t) => <TerminalRow key={t.id} t={t} after={load} />)}
              </div>
            )}
            <NewTerminal repo={r.id} folders={[]} />
          </Group>
        );
      })}
      {!filter && other.length > 0 && (
        <Group title="Elsewhere">
          <div className="card side-card">{other.map((t) => <TerminalRow key={t.id} t={t} after={load} />)}</div>
        </Group>
      )}
      <OpenRepo />
    </main>
  );
}
