import { useEffect, useState } from "react";
import { State, getJSON } from "./api";
import { AgentPage } from "./Agent";
import { HerdrBanner } from "./Herdr";
import { dropClosedAnswers, useLook, useStored } from "./hooks";
import { Icon, Logo } from "./marks";
import { NeedsCard, needs } from "./Needs";
import { NeedsYou } from "./NeedsYou";
import { From, NewTask } from "./NewTask";
import { useOrder } from "./order";
import { PullPage } from "./Pull";
import { Reader } from "./Reader";
import { Where, go, useWhere } from "./route";
import { Settings } from "./Settings";
import { Edge, SizesContext, useSizes, useWidth } from "./sizes";
import { TaskPage } from "./Task";
import { TasksCard } from "./Tasks";
import { TerminalPage, TerminalsPage } from "./Terminals";
import { Popup } from "./Window";

const POLL_MS = 2000;

function useServer() {
  const [state, setState] = useState<State | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    const load = () =>
      getJSON<State>("/api/state").then(
        (s) => {
          if (!alive) return;
          setState(s);
          dropClosedAnswers(s.repos);
          setError(null);
        },
        (e) => alive && setError(e.message),
      );
    load();
    const t = setInterval(load, POLL_MS);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, []);
  return { state, error };
}

function Right({ state, where }: { state: State; where: Where }) {
  const { view, get } = where;
  const repo = get("repo");
  if (view === "task") return <TaskPage key={where.hash} repo={repo} id={get("id")} state={state} at={get("at")} />;
  if (view === "pr") return <PullPage key={where.hash} repo={repo} url={get("url")} state={state} />;
  if (view === "agent") {
    return (
      <AgentPage key={where.hash} repo={repo} name={get("name")} at={/^\d+$/.test(get("at")) ? get("at") : ""}
        show={get("show") === "terminal" ? "terminal" : null} state={state} />
    );
  }
  if (view === "terminals") return <TerminalsPage state={state} repos={state.repos} filter={null} />;
  if (view === "terminal") return <TerminalPage key={where.hash} repo={repo} id={get("id")} task={get("task")} state={state} />;
  if (view === "read") return <Reader repo={repo} path={get("path")} back={get("back")} now={state.now} />;
  return <NeedsYou state={state} repos={state.repos} />;
}

/** The task an address is about, as far as the page knows it without asking. */
function taskAt(state: State | null, { view, get }: Where): From {
  const repo = get("repo");
  if (view === "task") return { repo, task: get("id") };
  if (get("task")) return { repo, task: get("task") };
  const t = view === "pr" && state?.repos.find((r) => r.id === repo)?.tasks.find((t) => t.prs.some((p) => p.url === get("url")));
  return t ? { repo, task: t.id } : null;
}

export function App() {
  const { state, error } = useServer();
  const where = useWhere();
  const look = useLook();
  const width = useWidth();
  const sizes = useSizes(width);
  const order = useOrder(state?.repos ?? []);
  const [left, setLeft] = useStored("sb:left", true);
  const [last, setLast] = useStored<{ hash: string; from: From }>("sb:last", { hash: "", from: null });
  const at = taskAt(state, where);
  useEffect(() => {
    if (at) setLast({ hash: where.hash, from: at });
  }, [where.hash, at?.repo, at?.task]);

  const rows = state ? needs(state) : [];
  const focus = where.get("new");
  useEffect(() => {
    if (focus) setLeft(true);
  }, [focus]);
  const { needs: high } = sizes.sizes;
  return (
    <SizesContext.Provider value={sizes}>
      <div className={`app${order.dragging ? " dragging" : ""}`}>
        <header className="top">
          <span className="logo"><Logo />switchboard</span>
          <nav className="seg" aria-label="View">
            <a href={last.hash || "#/needs"} aria-current={where.view.startsWith("terminal") ? undefined : "page"}>Workbench</a>
            <a href="#/terminals" aria-current={where.view.startsWith("terminal") ? "page" : undefined}>Terminals</a>
          </nav>
          <span className="sp" />
          {error && state && <span className="note-bad" role="status">sb web is not answering</span>}
          {!left && (
            <>
              <button className="tb" onClick={() => setLeft(true)}>Needs you <span className="cnt">{rows.filter((n) => !n.approved).length}</span></button>
              <button className="tb" onClick={() => { setLeft(true); go(`#/activity?new=${Date.now()}`); }}>New task</button>
            </>
          )}
          <button className="tb" aria-pressed={left} aria-label="Show or hide the left side" title="Left side" onClick={() => setLeft(!left)}><Icon name="left" /></button>
          <Popup label={<Icon name="settings" />} title="Settings" at="set">
            {() => <Settings {...look} resetSizes={sizes.reset} />}
          </Popup>
        </header>
        {!state && <p className="pad">{error ? `sb web is not answering: ${error}` : "Loading"}</p>}
        {state && (
          <div className="cols" style={{ gridTemplateColumns: `${left ? `${sizes.sizes.left}px ` : ""}minmax(0, 1fr)` }}>
            {left && (
              <div className="side" style={{ gridTemplateRows: `minmax(112px, ${high ? `${high}px` : "min(372px, 41%)"}) minmax(200px, 1fr) auto` }}>
                <NeedsCard state={state} rows={rows} hash={where.hash}>
                  <Edge of="needs" side="bottom" label="Height of Needs you" />
                </NeedsCard>
                <TasksCard state={state} order={order} at={at} openRepo={() => go("#/terminals")} />
                <NewTask state={state} from={at ?? last.from} focus={focus} />
                <Edge of="left" side="right" label="Width of the left side" />
              </div>
            )}
            <section className="card">
              <div className="scr old">
                <HerdrBanner state={state} />
                <Right state={state} where={where} />
              </div>
            </section>
          </div>
        )}
      </div>
    </SizesContext.Provider>
  );
}
