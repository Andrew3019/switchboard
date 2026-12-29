import { AgentLine } from "./Stats";
import { ReactNode, RefObject, Suspense, lazy, useContext, useEffect, useRef, useState } from "react";
import { AgentFull, FullTask, Mode, Node, RepoState, TaskName, Term, ago, enc, plural, post } from "./api";
import { Composer, parse, tidy } from "./comments";
import { Conversation } from "./Conversation";
import { PickAgent } from "./Decide";
import { isCommand, useDraft, usePoll, useStored } from "./hooks";
import { Glyph, Icon, Mark } from "./marks";
import { questionHref } from "./Needs";
import { ContextLine, RefreshPanel } from "./Refresh";
import { SideChat } from "./SideChat";
import { Where } from "./route";
import { Edge, SizesContext } from "./sizes";
import { Rename } from "./TaskWindows";
import { Dialog, Popup } from "./Window";

const Screen = lazy(() => import("./Screen"));

export type View = "conversation" | "terminal";
export type Sel = { agent: string; at: number | null } | { terminal: string };
type Page = { now: number; agent: AgentFull; task: TaskName | null; nodes: Node[]; questions: RepoState["questions"] };
export type Preview = {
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

export const useTerminals = (last = false) => usePoll<{ terminals: Term[] }>(`/api/terminals${last ? "?last=1" : ""}`, 5000);

export const runs = (t: Term) =>
  t.agent ? `${t.agent}, started by hand, ${t.state === "working" ? "working" : t.state === "blocked" ? "waiting for you" : "idle"}` : t.running || "idle";

/** Closes a terminal, and asks first when something runs in it. Draw `asking` where it is used. */
export function useCloseTerminal(onClosed: (t: Term) => void, onError: (text: string) => void) {
  const [sure, setSure] = useState<{ t: Term; running: string } | null>(null);
  const [busy, setBusy] = useState<string[]>([]);
  async function close(t: Term, running: string | null = null) {
    setBusy((was) => [...was, t.id]);
    const r = await post(`/api/terminal/-/${enc(t.id)}/close`, { running });
    if (!r.ok) setBusy((was) => was.filter((id) => id !== t.id));
    setSure(r.running ? { t, running: r.running } : null);
    if (r.ok) onClosed(t);
    else if (!r.running) onError(r.error || "It did not close.");
  }
  const asking = sure && (
    <Dialog
      title={`Close ${sure.t.name}?`}
      onClose={() => setSure(null)}
      foot={
        <>
          <button className="b del" disabled={busy.includes(sure.t.id)} onClick={() => close(sure.t, sure.running)}>Close terminal</button>
          <button className="b" onClick={() => setSure(null)}>Cancel</button>
        </>
      }
    >
      <p><b>{sure.running}</b> is running in it and will stop.</p>
    </Dialog>
  );
  return { close, busy, asking };
}

export const CloseX = ({ t, close, busy }: { t: Term; close: (t: Term) => void; busy: string[] }) => (
  <button className="ex" disabled={busy.includes(t.id)} aria-label={`Close ${t.name}`} title="Close" onClick={() => close(t)}><Icon name="close" /></button>
);

export function nodeMark(n: Pick<Node, "closed" | "deleted" | "menu" | "gone" | "derived" | "finished" | "herdr" | "your_turn"> & { question?: Node["question"] }): Mark {
  if (n.closed || n.deleted) return "done";
  if (n.question?.target === "human" || n.menu || n.your_turn != null) return "you";
  if (n.gone || n.derived === "stalled") return "stuck";
  if (n.herdr === "working") return "working";
  return n.finished ? "open" : "idle";
}

function say(n: Node, now: number): string {
  if (n.question) return n.question.target === "human" ? `Waiting on you: ${n.question.body}` : `Waiting on ${n.question.target}`;
  if (n.menu) return "Waiting in its terminal";
  if (n.your_turn != null) return "Your turn: it replied to you";
  if (n.closed) return n.done?.text ? `Closed: ${n.done.text}` : "Closed";
  if (n.finished) return n.done?.text ? `Done, still open: ${n.done.text}` : "Done, still open";
  if (n.gone) return "Its pane is gone";
  return n.last_activity ? `Last active ${ago(now, n.last_activity)}` : "Open";
}

export const shut = (n: Node) => Boolean(n.closed || n.deleted);

/** The task's agents as a tree, then its terminals. Closed agents are folded. */
export function Picker({ repo, task, nodes, now, sel, terminals, onSel, close, busy, problem }: {
  repo: string; task: FullTask; nodes: Node[]; now: number; sel: Sel | null; terminals: Term[]; onSel: (sel: Sel) => void;
  close: (t: Term) => void; busy: string[]; problem: string | null;
}) {
  const [all, setAll] = useState(false);
  const [choosing, setChoosing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const open = nodes.filter((n) => !shut(n));
  const closed = open.length ? nodes.filter(shut) : [];
  const base = Math.min(...nodes.map((n) => n.depth));
  const row = (n: Node) => (
    <button
      key={`${n.name}-${n.created_at}`}
      className={`agr${sel && "agent" in sel && sel.agent === n.name && (sel.at === null || sel.at === n.created_at) ? " on" : ""}`}
      style={{ paddingLeft: 6 + (n.depth - base) * 18 }}
      title={[n.about, say(n, now)].filter(Boolean).join("\n")}
      onClick={() => onSel({ agent: n.name, at: n.created_at })}
    >
      <Glyph mark={nodeMark(n)} />
      <span className="m el">{n.name}</span>
      {n.finished && !shut(n) && <><span className="sp" /><span className="q">Done, still open</span></>}
    </button>
  );
  const own = sel && "agent" in sel && nodes.find((n) => n.name === sel.agent && !shut(n))?.folder;
  const folders = own ? [own] : [...new Set([...nodes].sort((a, b) => b.created_at - a.created_at).flatMap((n) => n.folder ?? []))];
  async function add(folder: string | undefined) {
    const r = await post(`/api/terminal/${enc(repo)}/new/open`, { folder });
    if (!r.ok) return setError(r.error || "It did not open.");
    onSel({ terminal: r.id! });
  }
  return (
    <>
      {(open.length ? open : nodes).map(row)}
      {closed.length > 0 && (
        <button className="agr" aria-expanded={all} onClick={() => setAll(!all)}><span className="lk">{all ? "Hide" : "Show"} {closed.length} closed</span></button>
      )}
      {all && closed.map(row)}
      <div className="lab">Terminals</div>
      {terminals.map((t) => (
        <div key={t.id} className="agx">
          <button className={`agr${sel && "terminal" in sel && sel.terminal === t.id ? " on" : ""}`} title={t.folder} onClick={() => onSel({ terminal: t.id })}>
            <Icon name="terminal" /><span className="el">{t.name}</span><span className="sp" /><span className="q el">{runs(t)}</span>
          </button>
          <CloseX t={t} close={close} busy={busy} />
        </div>
      ))}
      <button
        className="agr"
        aria-expanded={folders.length > 1 ? choosing : undefined}
        onClick={() => (folders.length > 1 ? setChoosing(!choosing) : add(folders[0]))}
      >
        <span className="lk">New terminal</span>
      </button>
      {choosing && folders.map((f) => (
        <button key={f} className="agr" title={f} onClick={() => add(f)}><span className="gap" /><span className="el">in {f.split("/").pop()}</span></button>
      ))}
      {(error || problem) && <p className="lab err" role="alert">{error || problem}</p>}
      {!task.nodes.length && !nodes.length && <p className="lab">No agent has worked on this yet.</p>}
    </>
  );
}

/** What closing an agent takes with it. */
export const CloseEffects = ({ p }: { p: Preview }) => (
  <>
    {p.why.length > 0 && <p className="bad">sb refuses: {p.why.join("; ")}</p>}
    {p.closes && (
      <ul className="what">
        {p.helpers.length > 0 && <li>{plural(p.helpers.length, "helper")} under it will close too: <span className="m">{p.helpers.join(", ")}</span></li>}
        {Object.entries(p.unread).map(([n, count]) => <li key={n} className="bad">{n} has {plural(count, "message")} it has not read.</li>)}
        {p.spaces.length > 0 ? (
          <>
            <li className="bad">Its worktree goes too, so it cannot be brought back afterwards.{p.branch && <> Commits that are not merged stay on the branch <span className="m">{p.branch}</span>.</>}</li>
            <li>{p.codex ? "Its conversation goes too, because Codex keeps it with the worktree." : "Its conversation can still be read."}</li>
            {p.terminals.length > 0 && <li>{plural(p.terminals.length, "idle terminal")} will close: {p.terminals.join(", ")}.</li>}
          </>
        ) : <li>You can bring it back later.</li>}
        {p.kept.map((k) => <li key={k.name}>Its worktree stays: {k.reason}</li>)}
      </ul>
    )}
    {!p.closes && p.still.length > 0 && <p className="bad">It cannot be closed from here.</p>}
  </>
);

function CloseAgent({ url, name, onClose }: { url: string; name: string; onClose: () => void }) {
  const [p, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    post(`${url}/preview`).then((r) => (r.ok ? setPreview(r.result as Preview) : setError(r.error || "The check failed.")));
  }, [url]);
  async function close() {
    setBusy(true);
    setError(null);
    const r = await post(`${url}/close`, { shown: p });
    setBusy(false);
    if (r.changed) setPreview(r.changed as Preview);
    if (r.ok) onClose();
    else setError(r.error || "It could not be closed.");
  }
  return (
    <Dialog
      title={`Close ${name}?`}
      onClose={onClose}
      foot={
        <>
          <button className="b del" disabled={busy || !p?.closes} onClick={close}>{busy ? "Closing" : p?.force ? "Close anyway" : "Close agent"}</button>
          <button className="b" onClick={onClose}>Cancel</button>
        </>
      }
    >
      {!p && !error && <p>Checking what goes with it.</p>}
      {p && <CloseEffects p={p} />}
      {error && <p className="bad" role="alert">{error}</p>}
    </Dialog>
  );
}

const MODES: [Mode, string, string][] = [
  ["discussion", "Discussion", "It answers you in chat and stops"],
  ["hands-free", "Hands-free", "It works on alone, asks only when it cannot go on, and reports when done"],
];
const held = ({ refresh }: AgentFull) =>
  !refresh || refresh.state === "failed" ? "" : refresh.state === "waiting" ? ". Your reply starts it" : ". It is held until the refresh is over";
const INTERRUPT = "Stops what it is doing now, like Esc in its terminal";

/** Asking for changes on a pull request, written in the agent's message box. */
export type Changes = { url: string; title: string; to: string; choices: string[]; takesBack: boolean; pick: boolean };

function MessageBox({ url, repo, agent, box, toTerminal, sent, side, changes, endChanges, sendChanges, pickTo }: {
  url: string; repo: string; agent: AgentFull; box: RefObject<HTMLTextAreaElement>; side: ReactNode; toTerminal: (text: string) => void; sent: () => void;
  changes: Changes | null; endChanges: () => void; sendChanges: (text: string, to: string) => Promise<string | null>; pickTo: (name: string) => void;
}) {
  const own = useDraft(`sb:message-agent:${repo}:${agent.name}:${agent.created_at}`);
  const asked = useDraft(changes ? `sb:changes:${repo}:${changes.url}` : "sb:changes:none");
  const [text, setText] = changes ? asked : own;
  const [busy, setBusy] = useState(false);
  const [closing, setClosing] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  useEffect(() => {
    if (changes) box.current?.focus();
  }, [changes?.url]);
  const command = !changes && isCommand(text) && parse(text).length === 1;
  const ready = !busy && Boolean(tidy(text)) && (!changes || Boolean(changes.to));
  async function send() {
    if (!ready) return;
    if (command) {
      toTerminal(text.trim());
      return setText("");
    }
    setBusy(true);
    const failed = changes ? await sendChanges(changes.to === agent.name ? tidy(text) : tidy(text).replace(/^<comment on="your /gm, `<comment on="${agent.name}'s `), changes.to)
      : await post(`${url}/tell`, { text: tidy(text) }).then((r) => (r.ok ? null : r.error || "It was not sent."));
    setBusy(false);
    setMsg(failed ? { ok: false, text: failed } : null);
    if (failed) return;
    setText("");
    endChanges();
    sent();
  }
  async function interrupt() {
    setBusy(true);
    const r = await post(`${url}/stop`);
    setBusy(false);
    setMsg(r.ok ? { ok: true, text: r.stopped ? "Interrupted." : "It had already finished." } : { ok: false, text: r.error || "That did not work." });
    sent();
  }
  const stuck = agent.derived === "stalled";
  async function dismiss() {
    setBusy(true);
    const r = await post(`${url}/dismiss`);
    setBusy(false);
    setMsg(r.ok ? null : { ok: false, text: r.error || "That did not work." });
    sent();
  }
  async function switchTo(mode: Mode) {
    if (mode === agent.mode) return;
    setBusy(true);
    const r = await post(`${url}/mode`, { mode });
    setBusy(false);
    setMsg(r.ok ? null : { ok: false, text: r.error || "That did not work." });
    sent();
  }
  return (
    <>
      {changes && (
        <div className="asks">
          <span className="el">Asking for changes on {changes.title}{changes.takesBack && ". Sending takes back your approval"}</span>
          <span className="sp" />
          <button className="ex" onClick={endChanges} aria-label="Do not ask for changes"><Icon name="close" /></button>
        </div>
      )}
      {changes && (changes.pick || agent.name !== changes.to) && <PickAgent names={changes.choices} value={changes.to} onChange={pickTo} />}
      <Composer
        id={`${repo} ${agent.name}`}
        agent={agent.name}
        box={box}
        value={text}
        onChange={setText}
        send={send}
        label={changes ? "What should change" : `Message ${agent.name}${held(agent)}`}
      />
      <div className="bs fixed">
        <button className="b p" disabled={!ready} onClick={send} title={command ? "This only runs in the terminal. Press Enter there." : undefined}>
          {command ? "Type it in the terminal" : "Send"}
        </button>
        {side}
        {msg && <span className={`el small ${msg.ok ? "q" : "bad"}`} role="status" title={msg.text}>{msg.text}</span>}
        <span className="sp" />
        <span className="seg" role="group" aria-label="How it works with you">
          {MODES.map(([mode, label, title]) => (
            <button key={mode} aria-pressed={agent.mode === mode} disabled={busy} title={title} onClick={() => switchTo(mode)}>{label}</button>
          ))}
        </span>
        {agent.your_turn != null && <button className="tb" disabled={busy} onClick={dismiss} title="Take it out of Needs you without replying">Dismiss your turn</button>}
        <button className="tb" onClick={() => setClosing(true)}>Close agent</button>
        <button
          className="b intr"
          disabled={busy || !(agent.herdr === "working" || agent.menu || stuck)}
          title={agent.menu ? "Stops it, and refuses the menu it is waiting at" : INTERRUPT}
          onClick={interrupt}
        >
          <Icon name="stop" />Interrupt
        </button>
      </div>
      {closing && <CloseAgent url={url} name={agent.name} onClose={() => { setClosing(false); sent(); }} />}
    </>
  );
}

/** Which view of an agent is shown. `broken` is set while the address asks for a conversation that may not open. */
export function useAgentView({ get, hash }: Where) {
  const [stored, setStored] = useStored<View>("sb:agent-view", "conversation");
  const asked = (["conversation", "terminal"] as View[]).find((v) => v === get("show")) ?? (get("say") ? "conversation" : undefined);
  const [view, setView] = useState<View>(asked ?? stored);
  const [orTerminal, setOrTerminal] = useState(false);
  const fell = useRef(false);
  useEffect(() => {
    const arrive = () => {
      if (asked) setView(asked);
      else if (fell.current) setView(stored);
      fell.current = false;
      setOrTerminal(get("show") === "conversation");
    };
    const again = (e: Event) => (e as CustomEvent<string>).detail === hash && arrive();
    arrive();
    window.addEventListener("sb:need", again);
    return () => window.removeEventListener("sb:need", again);
  }, [hash]);
  const pickView = (v: View) => {
    fell.current = false;
    setOrTerminal(false);
    setView(v);
    setStored(v);
  };
  const broken = () => {
    fell.current = true;
    setOrTerminal(false);
    setView("terminal");
  };
  return { view, setView, pickView, broken: orTerminal ? broken : undefined };
}

const Loading = () => <div className="cv q">Loading</div>;

/** One agent: its conversation or its terminal, and what you can do with it. */
export function AgentBody({ repo, name, at, say, view, setView, broken, full, asksHere, changes, endChanges, sendChanges, pickTo }: {
  repo: string; name: string; at: number | null; say?: string; view: View; setView: (view: View) => void; broken?: () => void;
  full: boolean; asksHere: boolean;
  changes: Changes | null; endChanges: () => void; sendChanges: (text: string, to: string) => Promise<string | null>; pickTo: (name: string) => void;
}) {
  const url = `/api/agent/${enc(repo)}/${enc(name)}`;
  const { data, error, missing, load } = usePoll<Page>(`${url}${at ? `?at=${at}` : ""}`, 2000);
  const box = useRef<HTMLTextAreaElement>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const [past, setPast] = useState<string | null>(null);
  if (missing) return <div className="cv q">There is no such agent.</div>;
  if (!data) return <div className="cv q">{error ? `Cannot read this agent: ${error.message}` : "Loading"}</div>;
  const a = data.agent;
  const live = !a.closed && !a.gone;
  const asked = data.questions[0];
  const aside = asking || a.side_chat;
  const side = (
    <button className="b" disabled={aside || !a.can_side_chat} title={a.can_side_chat ? "Ask a copy of this agent something. The agent carries on and does not see it" : "Its conversation or its folder is not there to copy"} onClick={() => setAsking(true)}>Side chat</button>
  );
  return (
    <div className={`talk${full ? "" : " narrow"}`}>
      <div className="talking">
        <ContextLine url={url} agent={a} live={live} past={past} setPast={setPast} after={load} />
        {live && a.refresh && <RefreshPanel url={url} repo={repo} agent={a} refresh={a.refresh} after={load} />}
        {past ? (
          <Conversation key={past} repo={repo} agent={{ ...a, waiting: [], herdr: null, menu: false }} task={data.task?.id} terminal={null} session={past} />
        ) : live && view === "terminal" ? (
          <Suspense fallback={<Loading />}>
            <Screen
              key={`${repo} ${name}`}
              kind="agent" repo={repo} id={a.name} agent take={full}
              typed={typed || undefined} onTyped={() => setTyped("")}
              onLeave={() => box.current?.focus()}
            />
          </Suspense>
        ) : (
          <Conversation key={`${a.created_at} ${say}`} say={say} repo={repo} agent={a} task={data.task?.id} terminal={live ? () => setView("terminal") : null} broken={live ? broken : undefined} />
        )}
        <div className="cmp">
          {asksHere && asked && (
            <a className="asks" href={questionHref(repo, asked)}>
              <Glyph mark="you" /><span className="el">{asked.body}</span><span className="sp" /><b>Open</b>
            </a>
          )}
          {live ? (
            <MessageBox
              key={`${a.name}:${a.created_at}:${changes?.url ?? ""}`}
              url={url} repo={repo} agent={a} box={box} sent={load} side={side}
              toTerminal={(text) => { setTyped(text); setView("terminal"); }}
              changes={changes} endChanges={endChanges} sendChanges={sendChanges} pickTo={pickTo}
            />
          ) : (
            <>
              {failed && <p className="bad small" role="alert">{failed}</p>}
              <div className="bs fixed">
                <span className="q wait">
                  {a.closed ? `Closed${a.closed_at ? ` ${ago(data.now, a.closed_at)}` : ""}. You can still read it.` : "Its pane is gone."}
                  {!a.can_return && ` ${a.worktree_gone ? "Its worktree is gone, so it cannot be brought back." : "It cannot be brought back."}`}
                  {!a.can_return && a.branch && (a.branch_left ? ` Its work is on the branch ${a.branch}.` : ` Its branch ${a.branch} is gone too.`)}
                </span>
                <span className="sp" />
                {side}
                {a.can_return && (
                  <button
                    className="b"
                    disabled={busy}
                    onClick={async () => {
                      setBusy(true);
                      const r = await post(`${url}/restore`);
                      setBusy(false);
                      setFailed(r.ok ? null : `${r.error || "It did not come back."}${a.branch_left ? ` Its work is on the branch ${a.branch}.` : ""}`);
                      load();
                    }}
                  >
                    {busy ? "Bringing it back" : "Bring back"}
                  </button>
                )}
                <button className="b intr" disabled><Icon name="stop" />Interrupt</button>
              </div>
            </>
          )}
        </div>
      </div>
      {aside && <SideChat url={url} repo={repo} agent={a} onClosed={async () => { await load(); setAsking(false); }} />}
    </div>
  );
}

/** A plain terminal and its buttons. */
export function TerminalBody({ t, full, inTask, after, onClosed }: { t: Term; full: boolean; inTask?: boolean; after: () => void; onClosed: () => void }) {
  const url = `/api/terminal/-/${enc(t.id)}`;
  const [naming, setNaming] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const first = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const gone = msg?.ok ? setTimeout(() => setMsg(null), 4000) : 0;
    return () => clearTimeout(gone);
  }, [msg]);
  const { close, busy, asking } = useCloseTerminal(onClosed, (text) => setMsg({ ok: false, text }));
  async function copy() {
    const r = await post(`${url}/copy`);
    if (r.ok) await navigator.clipboard.writeText(r.text!);
    setMsg(r.ok ? { ok: true, text: "Copied." } : { ok: false, text: r.error || "It was not copied." });
  }
  async function interrupt() {
    const r = await post(`${url}/interrupt`);
    setMsg(r.ok ? { ok: true, text: r.stopped ? "Interrupted." : "Nothing was running." } : { ok: false, text: r.error || "That did not work." });
    after();
  }
  return (
    <>
      {inTask && t.main && <p className="q main">This is in the main checkout, so it is listed under Terminals and not in the task.</p>}
      <Suspense fallback={<Loading />}>
        <Screen key={t.id} kind="terminal" repo={t.repo || ""} id={t.id} agent={!!t.agent} take={full} onLeave={() => first.current?.focus()} />
      </Suspense>
      <div className="cmp">
        {msg && <div className={`told small ${msg.ok ? "" : "bad"}`} role="status">{msg.text}</div>}
        <div className="bs fixed">
          {!t.agent && <button ref={first} className="b" onClick={copy}>Copy all</button>}
          <button ref={t.agent ? first : undefined} className="tb" onClick={() => setNaming(true)}>Rename</button>
          <span className="sp" />
          <button className="tb" disabled={busy.includes(t.id)} onClick={() => close(t)}>Close{full ? " terminal" : ""}</button>
          <button className="b intr" disabled={!t.running && !t.agent} title="Sends Control and C" onClick={interrupt}><Icon name="stop" />Interrupt</button>
        </div>
      </div>
      {naming && (
        <Rename
          what="terminal"
          name={t.name}
          save={async (name) => {
            const r = await post(`${url}/rename`, { name });
            after();
            return r.ok ? null : r.error || "It was not renamed.";
          }}
          onClose={() => setNaming(false)}
        />
      )}
      {asking}
    </>
  );
}

export const ViewSwitch = ({ view, setView }: { view: View; setView: (view: View) => void }) => (
  <span className="seg" role="group" aria-label="What to show">
    {(["conversation", "terminal"] as View[]).map((v) => (
      <button key={v} aria-pressed={view === v} onClick={() => setView(v)}>{v === "conversation" ? "Conversation" : "Terminal"}</button>
    ))}
  </span>
);

export function StartHerdr() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="cmp">
      <div className="bs fixed">
        <span className="wait">{error || "herdr is not running, so agents cannot answer."}</span>
        <span className="sp" />
        <button
          className="b p"
          disabled={busy}
          onClick={async () => {
            setBusy(true);
            const r = await post("/api/herdr/-/-/start");
            setError(r.error || null);
            setTimeout(() => setBusy(false), 10000);
          }}
        >
          {busy ? "Starting" : "Start herdr"}
        </button>
      </div>
    </div>
  );
}

type PanelProps = {
  repo: string; task: FullTask; now: number; sel: Sel | null; onSel: (sel: Sel) => void; running: boolean;
  body: Omit<Parameters<typeof AgentBody>[0], "repo" | "name" | "at" | "full" | "asksHere">;
};

/** The agent part of a task: beside the overview as a card, or filling the right side. */
export function AgentPanel({ repo, task, now, sel, onSel, running, body, full, expand, phone }: PanelProps & { full: boolean; expand?: string; phone: boolean }) {
  const { sizes } = useContext(SizesContext);
  const terms = useTerminals();
  const terminals = (terms.data?.terminals ?? []).filter((t) => t.repo === repo && (t.tasks.includes(task.id) || t.finished?.id === task.id));
  const term = sel && "terminal" in sel ? terminals.find((t) => t.id === sel.terminal) : undefined;
  const node = sel && "agent" in sel ? task.nodes.find((n) => n.name === sel.agent && (sel.at === null || n.created_at === sel.at)) ?? task.nodes.find((n) => n.name === sel.agent) : undefined;
  const open = task.nodes.filter((n) => !shut(n)).length;
  const pick = (next: Sel) => {
    onSel(next);
    terms.load();
  };
  const leave = () => task.nodes[0] && pick({ agent: (task.nodes.find((n) => !shut(n)) ?? task.nodes[0]).name, at: null });
  const shown = useRef(sel);
  shown.current = sel;
  const [problem, setProblem] = useState<string | null>(null);
  const { close: closeTerm, busy, asking } = useCloseTerminal((t) => {
    setProblem(null);
    if (shown.current && "terminal" in shown.current && shown.current.terminal === t.id) leave();
    else terms.load();
  }, setProblem);
  const list = (close?: () => void) => (
    <Picker
      repo={repo} task={task} nodes={task.nodes} now={now} sel={sel} terminals={terminals}
      onSel={(next) => { pick(next); close?.(); }}
      close={closeTerm} busy={busy} problem={problem}
    />
  );
  const isTerm = Boolean(sel && "terminal" in sel);
  const content = !running ? (
    <>
      {sel && "agent" in sel ? <ClosedTalk repo={repo} sel={sel} /> : <div className="cv q">Terminals stopped with herdr.</div>}
      <StartHerdr />
    </>
  ) : isTerm ? (
    term ? <TerminalBody t={term} full={full} inTask after={terms.load} onClosed={leave} />
      : <div className="cv q">{terms.data ? "That terminal is closed." : terms.error ? terms.error.message : "Loading"}</div>
  ) : sel && "agent" in sel ? (
    <AgentBody key={`${sel.agent} ${sel.at}`} {...body} repo={repo} name={sel.agent} at={sel.at} full={full} asksHere={full} />
  ) : <div className="cv q">No agent has worked on this yet.</div>;

  if (full && !phone) {
    return (
      <section className="card opened agf" aria-label="Agent" style={sizes.list ? { gridTemplateColumns: `min(${sizes.list}px, 50%) minmax(0, 1fr)` } : undefined}>
        <div className="slot">
          <div className="li scr"><div className="head">{isTerm ? <b className="el">{term?.name}</b> : <ViewSwitch view={body.view} setView={body.setView} />}</div>{list()}</div>
          <Edge of="list" side="right" label="Width of the agent list" />
        </div>
        <div className="talking">{content}</div>
        {asking}
      </section>
    );
  }
  return (
    <section className="card" aria-label="Agent">
      <div className="ch">
        {isTerm ? <b className="el">{term?.name}</b> : <ViewSwitch view={body.view} setView={body.setView} />}
        <span className="sp" />
        {expand && <a className="ex" href={expand} aria-label="Expand the agent" title="Expand the agent"><Icon name="expand" /></a>}
      </div>
      <Popup
        className="pick"
        at="agp"
        label={
          <>
            {isTerm ? <Icon name="terminal" /> : node ? <Glyph mark={nodeMark(node)} /> : null}
            <span className={`el${isTerm ? "" : " m"}`}>{isTerm ? term?.name : node?.name ?? "No agent"}</span>
            <span className="sp" />
            <span className="q">{open ? plural(open, "agent") : "Closed"}{terminals.length > 0 && `, ${plural(terminals.length, "terminal")}`}</span>
            <Icon name="down" />
          </>
        }
      >
        {list}
      </Popup>
      {!isTerm && node && <AgentLine repo={repo} name={node.name} at={node.created_at} />}
      {content}
      {asking}
      {!phone && <Edge of="agent" side="left" label="Width of the agent" />}
    </section>
  );
}

/** The saved conversation while herdr is down, when nothing can be sent. */
export function ClosedTalk({ repo, sel }: { repo: string; sel: { agent: string; at: number | null } }) {
  const { data } = usePoll<Page>(`/api/agent/${enc(repo)}/${enc(sel.agent)}${sel.at ? `?at=${sel.at}` : ""}`, 5000);
  return data ? <Conversation key={data.agent.created_at} repo={repo} agent={data.agent} task={data.task?.id} terminal={null} /> : <Loading />;
}
