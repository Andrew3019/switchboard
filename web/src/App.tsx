import { useEffect, useRef, useState } from "react";
import { RepoState, State, getJSON, taskHref } from "./api";
import { Computer, ComputerButton, Machine } from "./Computer";
import { Feedback } from "./Feedback";
import { StatsView, Work, WorkContext, WorkError } from "./Stats";
import { Find } from "./Find";
import { HerdrNote } from "./Herdr";
import { dropClosedAnswers, useTitle, useLook, usePoll, useStored } from "./hooks";
import { LaterNote } from "./Later";
import { Limits } from "./Limits";
import { Icon, Logo } from "./marks";
import { NeedsCard, needs } from "./Needs";
import { From, NewTask, useStarts } from "./NewTask";
import { Notifications } from "./Notifications";
import { useOrder } from "./order";
import { LoosePull } from "./Pull";
import { Reader } from "./Reader";
import { readerHref } from "./parts";
import { Where, go, parse, useWhere } from "./route";
import { RepoList, Switcher } from "./Repos";
import { Settings } from "./Settings";
import { Edge, OVERLAY, PHONE, SizesContext, useSizes, useWidth } from "./sizes";
import { Agents } from "./Agents";
import { Tab, TasksCard } from "./Tasks";
import { FreeTerminal, OpenRepo, TerminalsView } from "./Terminals";
import { TrackView } from "./Track";
import { Popup } from "./Window";
import { LooseQuestion, Workbench, questionAt } from "./Workbench";

const POLL_MS = 2000;
const MAC = /Mac|iPhone|iPad/.test(navigator.platform);

function useServer(agents: boolean) {
  const [state, setState] = useState<State | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    const load = () =>
      getJSON<State>(agents ? `/api/state?agents=${location.pathname.slice(1)}` : "/api/state").then(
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
  }, [agents]);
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
  const asked = useWhere();
  const under = asked.view === "read" ? parse(`#/${asked.get("back")}`) : asked;
  const { state, error } = useServer(under.view === "agents");
  const look = useLook();
  const [opening, setOpening] = useState(false);
  const path = location.pathname.slice(1);
  const id = asked.get("repo") || questionAt(asked.get("at"))?.repo || new URLSearchParams(location.search).get("repo") || path || localStorage.getItem("sb:repo");
  const current = state?.repos.find(r => r.id === id);
  useEffect(() => {
    if (!current) return;
    if (current.id !== path) {
      location.replace(`/${current.id}${asked.hash}`);
      return;
    }
    const remember = () => localStorage.setItem("sb:repo", current.id);
    remember();
    window.addEventListener("focus", remember);
    return () => window.removeEventListener("focus", remember);
  }, [current?.id, path, asked.hash]);
  if (!state || (current && current.id !== path)) return <p className="pad">{error || "Loading"}</p>;
  if (!current) return <main className="card repo-list">
    <h3>Choose a repo</h3>
    <RepoList all={state} open={() => setOpening(true)} />
    {opening && <OpenRepo onClose={() => setOpening(false)} />}
  </main>;
  return <RepoWindow key={current.id} look={look} all={state} current={current} asked={asked} under={under} error={error} />;
}

function RepoWindow({ all, current, asked, under, error, look }: { look: ReturnType<typeof useLook>; all: State; current: RepoState; asked: Where; under: Where; error: string | null }) {
  const state = { ...all, repos: [current] };
  const width = useWidth();
  const phone = width < PHONE;
  const order = useOrder(state.repos);
  const starts = useStarts(current.id);
  const [left, setLeft] = useStored("sb:left", true);
  const sizes = useSizes(width, left);
  const [panel, setPanel] = useStored("sb:panel", true);
  const [over, setOver] = useState(false);
  const [repoWindow, setRepoWindow] = useState(false);
  const [finding, setFinding] = useState(false);
  const [last, setLast] = useStored<{ hash: string; from: From }>(`sb:${current.id}:last`, { hash: "", from: null });
  const [tabs, setTabs] = useStored<Record<string, Tab | "">>(`sb:${current.id}:tabs`, {});

  const question = questionAt(under.get("at"));
  const list = (under.view === "needs" || under.view === "activity") && !question;
  const there = (from: From) => Boolean(from && state?.repos.find((r) => r.id === from.repo)?.tasks.some((t) => t.id === from.task));
  const first = order.groups.flatMap((g) => g.tasks.map((t) => taskHref(g.repo.id, t.id)))[0];
  const home = there(last.from) ? last.hash : first ?? "";
  const loose = under.view === "pr" ? state?.repos.flatMap((r) => r.no_task.map((p) => ({ r, p }))).find((x) => x.p.url.toLowerCase() === under.get("url").toLowerCase()) : undefined;
  const where = !phone && (list || loose) && home ? parse(home) : under;
  const at = (list || loose) && (phone || !home) ? null : taskAt(state, where);
  useEffect(() => {
    if (!list && !loose && at) setLast({ hash: under.hash, from: at });
  }, [under.hash, at?.repo, at?.task]);

  useEffect(() => {
    const click = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = e.target instanceof Element && e.target.closest<HTMLElement>("a[data-path]");
      if (!a) return;
      e.preventDefault();
      const now = parse(window.location.hash);
      const back = now.view === "read" ? now.get("back") : now.hash.replace(/^#\/?/, "");
      go(readerHref(current.id, a.dataset.path!, back, a.closest("[data-agent]")?.getAttribute("data-agent"), Number(a.dataset.line) || null));
    };
    document.addEventListener("click", click);
    return () => document.removeEventListener("click", click);
  }, [current.id]);

  const focus = under.get("new");
  useEffect(() => {
    if (focus) setLeft(true);
  }, [focus]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key.toLowerCase() !== "k" || !(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey) return;
      if ((e.target as HTMLElement).closest?.(".screen.held") || document.querySelector("dialog[open]")) return;
      e.preventDefault();
      setFinding(true);
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, []);
  const rows = state ? needs(state) : [];
  const count = rows.length;
  useTitle(`(${count}) ${current.name}`);
  useEffect(() => {
    const icon = document.createElement("link");
    icon.rel = "icon";
    icon.href = `/api/icon/${current.id}`;
    document.head.append(icon);
    return () => icon.remove();
  }, [current.id]);
  const terminals = where.view === "terminals" || (where.view === "terminal" && !where.get("task"));
  const track = where.view === "track";
  const stats = where.view === "stats";
  const agents = where.view === "agents";
  const bench = !agents && !terminals && !track && !stats;
  const [computerOpen, setComputerOpen] = useState(false);
  const details = computerOpen || stats || where.get("tab") === "stats";
  const agentLine = bench && !!at && (!where.get("tab") || (phone && where.get("tab") === "agent"));
  const computer = usePoll<Computer>(details ? "/api/computer?details=1" : agentLine ? "/api/computer?agents=1" : "/api/computer",
    details ? 2000 : agentLine ? 5000 : 30000, "computer");
  const work = usePoll<Work>("/api/work", 20000);
  useEffect(() => {
    if (!work.data?.loading) return;
    const timer = setTimeout(work.load, 1500);
    return () => clearTimeout(timer);
  }, [work.data, work.load]);
  const wide = width > OVERLAY;
  const shown = wide ? panel : over;
  const showPanel = (open: boolean) => (wide ? setPanel(open) : setOver(open));
  const beside = bench && ["task", "pr"].includes(where.view) && !where.get("tab") && !questionAt(where.get("at"));

  const onList = phone && !question ? (focus ? "new" : list || track ? under.view : null) : null;
  const up = useRef("#/activity");
  if (onList) up.current = under.hash || "#/needs";

  const right = () => {
    if (question) return <LooseQuestion key={under.hash} state={state} repo={question.repo} id={question.id} rows={rows} back={home || "#/terminals"} />;
    if (agents) return <Agents {...order.groups[0]} now={state.now} />;
    if (stats) return <StatsView state={state} />;
    if (track) return <TrackView state={state} order={order} phone={phone} />;
    if (where.view === "terminals") return <TerminalsView state={state} openRepo={() => setRepoWindow(true)} />;
    if (where.view === "later") return <LaterNote repo={current} id={where.get("id")} now={state.now} back={home || "#/needs"} />;
    if (terminals) return <FreeTerminal key={where.hash} where={where} />;
    if (!where.get("repo") || loose) return <Nothing phone={phone} />;
    return <Workbench state={state} where={where} rows={rows} panel={shown} setPanel={showPanel} back={home || "#/needs"} up={up.current} onTab={(task, tab) => setTabs((was) => ({ ...was, [task]: tab }))} />;
  };
  const { needs: high } = sizes.sizes;
  const needsCard = (
    <NeedsCard state={state} rows={rows} hash={where.hash}>
      {!phone && <Edge of="needs" side="bottom" label="Height of Needs you" />}
    </NeedsCard>
  );
  const tasksCard = (
    <TasksCard state={state} order={order} at={bench ? at : null} tabs={tabs} tab={keepTab(where)} openRepo={() => setRepoWindow(true)} terminals={phone} />
  );
  const newTask = <NewTask state={state} from={at ?? last.from} focus={focus} starts={starts} />;
  return (
    <SizesContext.Provider value={sizes}>
      <WorkError.Provider value={!!work.error}>
      <WorkContext.Provider value={work.data}><Machine.Provider value={computer.data}>
      <div className={`app${order.dragging ? " dragging" : ""}${phone ? " phone" : ""}`}>
        <header className="top">
          <div className="half">
            <span className="logo"><Logo />{!phone && "switchboard"}</span>
            {!phone && <span className="q">×</span>}
            <Switcher all={all} current={current} open={() => setRepoWindow(true)} />
            {!phone && (
              <nav className="seg" aria-label="View">
                <a href={home || "#/needs"} aria-current={bench ? "page" : undefined}>Workbench</a>
                <a href="#/track" aria-current={track ? "page" : undefined}>Track</a>
                <a href="#/stats" aria-current={stats ? "page" : undefined}>Stats</a>
                <a href="#/agents" aria-current={agents ? "page" : undefined}>Agents</a>
                <a href="#/terminals" aria-current={terminals ? "page" : undefined}>Terminals</a>
              </nav>
            )}
          </div>
          {!phone && <button className="tb jump" onClick={() => setFinding(true)}><span className="el">Find a task, file, pull request or issue</span><kbd>{MAC ? "\u2318K" : "Ctrl K"}</kbd></button>}
          <div className="half end">
            {phone && <button className="tb" aria-label="Find" onClick={() => setFinding(true)}><Icon name="find" /></button>}
            {!left && !phone && (
              <>
                <button className="tb" onClick={() => setLeft(true)}>Needs you <span className="cnt">{count}</span></button>
                <button className="tb" onClick={() => { setLeft(true); setTimeout(() => document.getElementById("new-task")?.focus()); }}>New task</button>
              </>
            )}
            <HerdrNote state={all} away={Boolean(error)} phone={phone} />
            {!phone && (
              <>
                <button className="tb" aria-pressed={left} aria-label="Show or hide the left side" title="Left side" onClick={() => setLeft(!left)}><Icon name="left" /></button>
                {beside
                  ? <button className="tb" aria-pressed={shown} aria-label="Show or hide the agent" title="Agent" onClick={() => showPanel(!shown)}><Icon name="right" /></button>
                  : <span className="hold" />}
              </>
            )}
            <ComputerButton onOpen={setComputerOpen} />
            <Limits />
            <Feedback />
            <Notifications repo={current} now={state.now} starts={starts} />
            <Popup label={<Icon name="settings" />} title="Settings" at="set">
              {() => <Settings {...look} resetSizes={phone ? undefined : sizes.reset} />}
            </Popup>
          </div>
        </header>
        {!phone && (
          <div className="cols" style={{ gridTemplateColumns: `${left ? `${sizes.sizes.left}px ` : ""}minmax(0, 1fr)` }}>
            {left && (
              <div className="side" style={{ gridTemplateRows: `minmax(112px, ${high ? `${high}px` : "min(372px, 41%)"}) minmax(200px, 1fr) auto` }}>
                {needsCard}{tasksCard}{newTask}
                <Edge of="left" side="right" label="Width of the left side" />
              </div>
            )}
            {right()}
          </div>
        )}
        {phone && (
          <>
            <div className="cols">{onList === "needs" ? needsCard : onList === "activity" ? tasksCard : onList === "new" ? newTask : right()}</div>
            <nav className="ptabs" aria-label="Parts of the page">
              <a href="#/needs" aria-current={onList === "needs" ? "page" : undefined}>Needs you{count > 0 && <span className="cnt">{count}</span>}</a>
              <a href="#/activity" aria-current={onList === "activity" ? "page" : undefined}>Tasks</a>
              <a href="#/track" aria-current={onList === "track" ? "page" : undefined}>Track</a>
              <a href="#/activity?new=1" aria-current={onList === "new" ? "page" : undefined}>New task</a>
            </nav>
          </>
        )}
        {asked.view === "read" && <Reader repo={asked.get("repo") || current.id} path={asked.get("path")} back={asked.get("back")} agent={asked.get("agent")} line={Number(asked.get("line")) || null} now={state.now} />}
        {loose && <LoosePull repo={loose.r} url={loose.p.url} title={loose.p.title} onClose={() => go(phone ? up.current : home || "#/needs")} />}
        {repoWindow && <OpenRepo onClose={() => setRepoWindow(false)} />}
        {finding && <Find state={state} back={(asked.view === "read" ? under.hash : where.hash).replace(/^#\//, "")} onClose={() => setFinding(false)} />}
      </div>
      </Machine.Provider></WorkContext.Provider>
      </WorkError.Provider>
    </SizesContext.Provider>
  );
}

/** The opened tab goes along to a task that has not been opened before, but not a decision. */
function keepTab(where: Where): Tab | undefined {
  if (where.view === "agent" || (where.view === "terminal" && where.get("task"))) return "agent";
  const tab = where.get("tab") as Tab;
  return tab && tab !== "decision" ? tab : undefined;
}
