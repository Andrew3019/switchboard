import { useEffect, useState } from "react";
import { State, getJSON, taskHref } from "./api";
import { HerdrNote } from "./Herdr";
import { dropClosedAnswers, useLook, useStored } from "./hooks";
import { Icon, Logo } from "./marks";
import { NeedsCard, needs } from "./Needs";
import { From, NewTask } from "./NewTask";
import { useOrder } from "./order";
import { LoosePull } from "./Pull";
import { Reader } from "./Reader";
import { Where, go, parse, useWhere } from "./route";
import { Settings } from "./Settings";
import { Edge, OVERLAY, PHONE, SizesContext, useSizes, useWidth } from "./sizes";
import { Tab, TasksCard } from "./Tasks";
import { FreeTerminal, OpenRepo, TerminalsView } from "./Terminals";
import { Popup } from "./Window";
import { LooseQuestion, Workbench, questionAt } from "./Workbench";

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

/** The task an address is about, as far as the page knows it without asking. */
function taskAt(state: State | null, { view, get }: Where): From {
  const repo = get("repo");
  if (view === "task") return { repo, task: get("id") };
  if (get("task")) return { repo, task: get("task") };
  const t = view === "pr" && state?.repos.find((r) => r.id === repo)?.tasks.find((t) => t.prs.some((p) => p.url === get("url")));
  return t ? { repo, task: t.id } : null;
}

const Nothing = ({ phone }: { phone: boolean }) => (
  <section className="card quiet">
    <h3>Nothing is running yet</h3>
    <p>Type what you want done in the box {phone ? "under New task" : "at the bottom left"}. Its pull requests, timeline and agent will show here.</p>
  </section>
);

export function App() {
  const { state, error } = useServer();
  const asked = useWhere();
  const under = asked.view === "read" ? parse(`#/${asked.get("back")}`) : asked;
  const look = useLook();
  const width = useWidth();
  const phone = width < PHONE;
  const sizes = useSizes(width);
  const order = useOrder(state?.repos ?? []);
  const [left, setLeft] = useStored("sb:left", true);
  const [panel, setPanel] = useStored("sb:panel", true);
  const [over, setOver] = useState(false);
  const [repoWindow, setRepoWindow] = useState(false);
  const [last, setLast] = useStored<{ hash: string; from: From }>("sb:last", { hash: "", from: null });

  const question = questionAt(under.get("at"));
  const list = (under.view === "needs" || under.view === "activity") && !question;
  const there = (from: From) => Boolean(from && state?.repos.find((r) => r.id === from.repo)?.tasks.some((t) => t.id === from.task));
  const first = order.groups.flatMap((g) => g.tasks.map((t) => taskHref(g.repo.id, t.id)))[0];
  const home = there(last.from) ? last.hash : first ?? "";
  const loose = under.view === "pr" ? state?.repos.flatMap((r) => r.no_task.map((p) => ({ r, p }))).find((x) => x.p.url.toLowerCase() === under.get("url").toLowerCase()) : undefined;
  const where = (list || loose) && home ? parse(home) : under;
  const at = (list || loose) && !home ? null : taskAt(state, where);
  useEffect(() => {
    if (!list && !loose && at) setLast({ hash: under.hash, from: at });
  }, [under.hash, at?.repo, at?.task]);

  const focus = under.get("new");
  useEffect(() => {
    if (focus) setLeft(true);
  }, [focus]);
  const rows = state ? needs(state) : [];
  const count = rows.filter((n) => !n.approved).length;
  const terminals = where.view === "terminals" || (where.view === "terminal" && !where.get("task"));
  const bench = !terminals;
  const wide = width > OVERLAY;
  const shown = wide ? panel : over;
  const showPanel = (open: boolean) => (wide ? setPanel(open) : setOver(open));
  const beside = bench && ["task", "pr"].includes(where.view) && !where.get("tab") && !questionAt(where.get("at"));

  const right = () => {
    if (!state) return null;
    if (question) return <LooseQuestion key={under.hash} state={state} repo={question.repo} id={question.id} rows={rows} back={home || "#/terminals"} />;
    if (where.view === "terminals") return <TerminalsView state={state} openRepo={() => setRepoWindow(true)} />;
    if (terminals) return <FreeTerminal key={where.hash} where={where} />;
    if (!where.get("repo")) return <Nothing phone={phone} />;
    return <Workbench state={state} where={where} rows={rows} panel={shown} setPanel={showPanel} back={home || "#/needs"} />;
  };
  const { needs: high } = sizes.sizes;
  return (
    <SizesContext.Provider value={sizes}>
      <div className={`app${order.dragging ? " dragging" : ""}`}>
        <header className="top">
          <span className="logo"><Logo />switchboard</span>
          <nav className="seg" aria-label="View">
            <a href={home || "#/needs"} aria-current={bench ? "page" : undefined}>Workbench</a>
            <a href="#/terminals" aria-current={terminals ? "page" : undefined}>Terminals</a>
          </nav>
          <span className="sp" />
          {!left && (
            <>
              <button className="tb" onClick={() => setLeft(true)}>Needs you <span className="cnt">{count}</span></button>
              <button className="tb" onClick={() => { setLeft(true); setTimeout(() => document.getElementById("new-task")?.focus()); }}>New task</button>
            </>
          )}
          {state && <HerdrNote state={state} away={Boolean(error)} phone={phone} />}
          <button className="tb" aria-pressed={left} aria-label="Show or hide the left side" title="Left side" onClick={() => setLeft(!left)}><Icon name="left" /></button>
          {beside
            ? <button className="tb" aria-pressed={shown} aria-label="Show or hide the agent" title="Agent" onClick={() => showPanel(!shown)}><Icon name="right" /></button>
            : <span className="hold" />}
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
                <TasksCard state={state} order={order} at={bench ? at : null} tab={keepTab(where)} openRepo={() => setRepoWindow(true)} />
                <NewTask state={state} from={at ?? last.from} focus={focus} />
                <Edge of="left" side="right" label="Width of the left side" />
              </div>
            )}
            {right()}
          </div>
        )}
        {state && asked.view === "read" && <Reader repo={asked.get("repo")} path={asked.get("path")} back={asked.get("back")} now={state.now} />}
        {loose && <LoosePull repo={loose.r} url={loose.p.url} title={loose.p.title} onClose={() => go(home || "#/needs")} />}
        {repoWindow && <OpenRepo onClose={() => setRepoWindow(false)} />}
      </div>
    </SizesContext.Provider>
  );
}

/** The opened tab goes along to another task, but not a decision. */
function keepTab(where: Where): Tab | undefined {
  if (where.view === "agent" || (where.view === "terminal" && where.get("task"))) return "agent";
  const tab = where.get("tab") as Tab;
  return tab && tab !== "decision" ? tab : undefined;
}
