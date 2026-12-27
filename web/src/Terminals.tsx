import { useRef, useState } from "react";
import { State, Term, enc, plural, post, taskHref, taskName } from "./api";
import { AgentBody, CloseX, ClosedTalk, StartHerdr, TerminalBody, ViewSwitch, nodeMark, runs, useAgentView, useCloseTerminal, useTerminals } from "./Agent";
import { useEscape, usePoll } from "./hooks";
import { Glyph, Icon } from "./marks";
import { NotThere, agentHref, terminalHref } from "./parts";
import { Where, go } from "./route";
import { Dialog } from "./Window";

const home = (folder: string) => folder.replace(/^\/Users\/[^/]+/, "~");

const idle = (t: Term) => !t.running && !t.agent;

function Tiles({ terminals, close, busy }: { terminals: Term[]; close: (t: Term) => void; busy: string[] }) {
  return (
    <div className="tiles">
      {terminals.map((t) => (
        <div key={t.id} className="tile">
          <div className="tt">
            <Icon name="terminal" />
            <a className="el" href={terminalHref(t)} title={runs(t)}>{t.name}</a>
            <span className="sp" />
            <span className={`el${idle(t) ? " q" : ""}`}>{runs(t)}</span>
            <CloseX t={t} close={close} busy={busy} />
          </div>
          <div className="q at">{home(t.folder)}{t.finished && <> from {taskName(t.finished)}, finished</>}</div>
          <pre>{t.last?.join("\n")}</pre>
        </div>
      ))}
    </div>
  );
}

function CloseIdle({ terminals, onClose, after }: { terminals: Term[]; onClose: () => void; after: (problem: string | null) => void }) {
  const [busy, setBusy] = useState(false);
  const stopped = useRef(false);
  const stop = () => {
    stopped.current = true;
    onClose();
  };
  async function close() {
    setBusy(true);
    const stayed: string[] = [];
    for (const t of terminals) {
      if (stopped.current) break;
      const r = await post(`/api/terminal/-/${enc(t.id)}/close`, { running: null });
      if (!r.ok) stayed.push(`${t.name} stayed open. ${r.running ? `${r.running} is running in it now.` : r.error || "It did not close."}`);
    }
    after(stayed.join(" ") || null);
    if (!stopped.current) onClose();
  }
  return (
    <Dialog
      title={`Close ${plural(terminals.length, "idle terminal")}?`}
      onClose={stop}
      foot={
        <>
          <button className="b del" disabled={busy} onClick={close}>{busy ? "Closing" : `Close ${plural(terminals.length, "terminal")}`}</button>
          <button className="b" onClick={stop}>{busy ? "Stop" : "Cancel"}</button>
        </>
      }
    >
      <p>Nothing is running in them. What they printed goes with them.</p>
    </Dialog>
  );
}

/** Opens another repo in the page, from a folder next to the ones already here or a typed one. */
export function OpenRepo({ onClose }: { onClose: () => void }) {
  const near = usePoll<{ near: string[] }>("/api/repos", 30000);
  const [folder, setFolder] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function open(path: string) {
    setBusy(true);
    const r = await post("/api/repo/-/-/open", { folder: path });
    setBusy(false);
    if (r.ok) location.assign(`/${r.repo}`);
    else setError(r.error || "It did not open.");
  }
  return (
    <Dialog
      title="Open a repo"
      onClose={onClose}
      foot={
        <>
          <button className="b p" disabled={busy || !folder.trim()} onClick={() => open(folder)}>Open</button>
          <button className="b" onClick={onClose}>Cancel</button>
          {error && <span className="bad" role="alert">{error}</span>}
        </>
      }
    >
      {(near.data?.near.length ?? 0) > 0 && <p className="q">Next to the ones you have</p>}
      {near.data?.near.map((p) => (
        <button key={p} className="agr" disabled={busy} onClick={() => open(p)}>
          <span className="el">{p.split("/").pop()}</span><span className="sp" /><span className="q el">{home(p)}</span>
        </button>
      ))}
      <p className="q note">Or type a folder</p>
      <input className="fi" aria-label="Folder of a git repo" placeholder="~/code/my-repo" value={folder} onChange={(e) => setFolder(e.target.value)} onKeyDown={(e) => e.key === "Enter" && folder.trim() && open(folder)} />
      <p className="q">Nothing in the repo is changed.</p>
    </Dialog>
  );
}

/** Terminals and agents that belong to no open task, by repo. */
export function TerminalsView({ state, openRepo }: { state: State; openRepo: () => void }) {
  const { data, error, load } = useTerminals(true);
  const [failed, setFailed] = useState<string | null>(null);
  const [closing, setClosing] = useState<Term[] | null>(null);
  const after = (problem: string | null) => {
    setFailed(problem);
    load();
  };
  const { close, busy, asking } = useCloseTerminal(() => after(null), after);
  const free = (data?.terminals ?? []).filter((t) => t.tasks.length === 0);
  const other = free.filter((t) => !t.repo);
  const closeIdle = (group: Term[]) => {
    const some = group.filter(idle);
    return some.length > 1 && <button className="lk" onClick={() => setClosing(some)}>Close {some.length} idle</button>;
  };
  return (
    <div className="right plain">
      <header className="hdr">
        <div className="l1">
          <h3>Terminals</h3>
          <span className="q el">Ones that belong to no open task, also when opened in herdr.</span>
          <span className="sp" />
          {(error || failed) && <span className="bad" role="alert">{failed ?? error!.message}</span>}
          <button className="b" onClick={openRepo}>Open a repo</button>
        </div>
      </header>
      <section className="card">
        <div className="scr">
          {state.repos.map((r) => {
            const mine = free.filter((t) => t.repo === r.id);
            return (
              <div key={r.id}>
                <div className="trg" title={r.checkout}>
                  <span>{r.name}</span><span className="sp" />
                  {closeIdle(mine)}
                  <button
                    className="lk"
                    disabled={!state.herdr.running}
                    onClick={async () => {
                      const made = await post(`/api/terminal/${enc(r.id)}/new/open`, {});
                      if (made.ok) go(terminalHref({ id: made.id!, repo: r.id }));
                      else setFailed(made.error || "It did not open.");
                    }}
                  >
                    New terminal
                  </button>
                </div>
                {r.dispatchers.map((n) => (
                  <a key={n.name} className="trow" href={agentHref(r.id, n.name, n.created_at)}>
                    <Glyph mark={nodeMark(n)} /><span className="m el">{n.name}</span><span className="q el">{n.role}, in no task</span><span />
                  </a>
                ))}
                {mine.length > 0 && <Tiles terminals={mine} close={close} busy={busy} />}
                {!mine.length && !r.dispatchers.length && <div className="trow q">None</div>}
              </div>
            );
          })}
          {other.length > 0 && (
            <>
              <div className="trg"><span>Elsewhere</span><span className="sp" />{closeIdle(other)}</div>
              <Tiles terminals={other} close={close} busy={busy} />
            </>
          )}
        </div>
      </section>
      {asking}
      {closing && <CloseIdle terminals={closing} onClose={() => setClosing(null)} after={after} />}
    </div>
  );
}

const Crumb = ({ name, mono, about }: { name: string; mono?: boolean; about?: React.ReactNode }) => (
  <div className="l1">
    <a className="up" href="#/terminals">Terminals</a><span className="up slash">/</span>
    <h3 className={`el${mono ? " m" : ""}`}>{name}</h3>
    <span className="q el">{about}</span>
  </div>
);

/** One terminal that is in no task, filling the right side. */
export function FreeTerminal({ where }: { where: Where }) {
  const { data, error, load } = useTerminals();
  const t = data?.terminals.find((x) => x.id === where.get("id") && (x.repo || "") === where.get("repo"));
  useEscape(() => go("#/terminals"));
  if (data && !t) return <NotThere what="That terminal is closed." />;
  if (!t) return <section className="card quiet"><p>{error ? error.message : "Loading"}</p></section>;
  return (
    <div className="right plain">
      <header className="hdr">
        <Crumb name={t.name} about={<>{t.repo ? `${t.repo}, ` : ""}{home(t.folder)}{t.finished && <> from <a className="lnk" href={taskHref(t.repo!, t.finished.id)}>{taskName(t.finished)}</a>, finished</>}</>} />
      </header>
      <section className="card opened"><TerminalBody t={t} full after={load} onClosed={() => go("#/terminals")} /></section>
    </div>
  );
}

/** An agent that is in no task, such as a dispatcher. */
export function FreeAgent({ where, state }: { where: Where; state: State }) {
  const repo = where.get("repo");
  const name = where.get("name");
  const at = Number(where.get("at")) || null;
  const { view, setView, pickView, broken } = useAgentView(where);
  const [focused, setFocused] = useState<string | null>(null);
  useEscape(() => go("#/terminals"));
  const waiting = state.repos.find((r) => r.id === repo)?.questions.filter((q) => q.asker === name).length;
  return (
    <div className="right plain">
      <header className="hdr"><Crumb name={name} mono about={waiting ? plural(waiting, "open question") : "In no task"} /></header>
      <section className="card opened">
        <div className="ch">
          <ViewSwitch view={view} setView={pickView} />
          <span className="sp" />
          {focused && <span className="q" role="status">{focused}</span>}
          <button
            className="tb"
            disabled={!state.herdr.running}
            title="Moves focus inside herdr. It cannot bring the herdr window to the front"
            onClick={async () => {
              const r = await post(`/api/agent/${enc(repo)}/${enc(name)}/focus`);
              setFocused(r.ok ? "Focused in herdr" : r.error || "That did not work");
            }}
          >
            Focus in herdr
          </button>
        </div>
        {!state.herdr.running ? <><ClosedTalk repo={repo} sel={{ agent: name, at }} /><StartHerdr /></> : <AgentBody
          repo={repo} name={name} at={at} view={view} setView={setView} broken={broken} full asksHere
          changes={null} endChanges={() => {}} sendChanges={async () => null} pickTo={() => {}}
        />}
      </section>
    </div>
  );
}
