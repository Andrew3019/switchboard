import { ReactNode, Suspense, lazy, useContext, useEffect, useRef, useState } from "react";
import { FullTask, GitHubRead, Pull, Question, RepoState, State, Term, ago, enc, plural, post, pullHref, taskHref, taskName } from "./api";
import { AgentBody, AgentPanel, Changes, Sel, useAgentView } from "./Agent";
import { MergeView, Opened, PullAct, QuestionView, lateCommits, short, mergingSay } from "./Decide";
import { useEscape, usePoll, useStored } from "./hooks";
import { ACTIVITY, Glyph, Icon, Mark, StageBar } from "./marks";
import { openBoxes } from "./markdown";
import { NEXT, Need, asksMerge, questionHref, shownByPull } from "./Needs";
import { NotThere, Outside, agentHref, inOrder, pullName, setWhen, terminalHref, typed } from "./parts";
import { GitHubAge, LoosePull, PullRow, PullSummary } from "./Pull";
import { Where, go } from "./route";
import { Edge, OVERLAY, PHONE, SizesContext, useWidth } from "./sizes";
import { TaskStats } from "./Stats";
import { TABS, Tab } from "./Tasks";
import { CloseTask, MoveTask, Rename } from "./TaskWindows";
import { FreeAgent } from "./Terminals";
import { Timeline } from "./Timeline";
import { Popup } from "./Window";

const Files = lazy(() => import("./Files"));
const PAGE = 50;
const QUESTION = /^q-(.+)-(\d+)$/;

/** The question an address from before this page had tabs points at. */
export const questionAt = (at: string) => {
  const m = at.match(QUESTION);
  return m && { repo: m[1], id: Number(m[2]) };
};

const replace = (hash: string) => window.location.replace(hash);

/** Read a task, pull request, agent or terminal address, and show its task. */
export function Workbench(props: {
  state: State; where: Where; rows: Need[]; panel: boolean; setPanel: (open: boolean) => void; back: string; up: string;
  onTab: (task: string, tab: Tab | "") => void;
}) {
  const { state, where } = props;
  const { view, get } = where;
  const repo = get("repo");
  const inRepo = state.repos.find((r) => r.id === repo);
  const url = view === "pr" ? get("url") : get("pr");
  const pull = usePoll<{ now: number; pull: Pull }>(url ? `/api/pr/${enc(repo)}?url=${enc(url)}` : null, 2000);
  const gh = usePoll<GitHubRead>(url ? `/api/pr/${enc(repo)}/github?url=${enc(url)}` : null, 30000);
  const name = view === "agent" ? get("name") : "";
  const at = Number(get("at")) || null;
  const look = name && !get("task") ? `/api/agent/${enc(repo)}/${enc(name)}${at ? `?at=${at}` : ""}` : null;
  const found = usePoll<{ task: { id: string } | null }>(look, 5000);
  const listed = url && inRepo?.tasks.find((t) => t.prs.some((p) => p.url === url));
  const id = view === "task" ? get("id") : get("task") || (listed ? listed.id : pull.data?.pull.task?.id) || found.data?.task?.id;

  if (!inRepo) return <NotThere what="That repo is not here." />;
  if (url && !id) {
    if (pull.missing || (gh.data?.missing && pull.data)) return <NotThere what="There is no such pull request." />;
    if (!pull.data) return <Waiting error={pull.error} />;
    return (
      <>
        <Waiting error={null} />
        <LoosePull repo={inRepo} url={url} title="Pull request" onClose={() => go(props.back)} />
      </>
    );
  }
  if (!id && name && found.data) return <FreeAgent key={`${repo} ${name}`} where={where} state={state} />;
  if (!id) return found.missing ? <NotThere what="There is no such agent." /> : <Waiting error={found.error} />;
  return (
    <TaskView
      key={`${repo} ${id}`}
      {...props}
      repo={inRepo}
      id={id}
      url={url}
      pull={pull.data?.pull ?? null}
      read={gh.data}
      reload={() => Promise.all([pull.load(), gh.load()])}
    />
  );
}

const Waiting = ({ error }: { error: Error | null }) => (
  <section className="card quiet"><p>{error ? `This cannot be read: ${error.message}` : "Loading"}</p></section>
);

/** When this task was last looked at, which changes as the page is left and not before. */
function useSeen(key: string, now: number): number | null {
  const [seen] = useState(() => Number(localStorage.getItem(key)) || null);
  const latest = useRef(now);
  latest.current = now;
  useEffect(() => {
    const leave = () => localStorage.setItem(key, String(latest.current));
    window.addEventListener("pagehide", leave);
    return () => {
      window.removeEventListener("pagehide", leave);
      leave();
    };
  }, [key]);
  return seen;
}

function TaskView({ state, where, rows, panel, setPanel, up, onTab, repo, id, url, pull, read, reload }: {
  state: State; where: Where; rows: Need[]; panel: boolean; setPanel: (open: boolean) => void; up: string;
  onTab: (task: string, tab: Tab | "") => void;
  repo: RepoState; id: string; url: string; pull: Pull | null; read: GitHubRead | null; reload: () => Promise<unknown>;
}) {
  const { get } = where;
  const width = useWidth();
  const phone = width < PHONE;
  const { sizes } = useContext(SizesContext);
  const path = `/api/task/${enc(repo.id)}/${enc(id)}`;
  const [entries, setEntries] = useState(PAGE);
  const { data, error, missing, load } = usePoll<{ now: number; task: FullTask }>(`${path}?entries=${entries}`, 2000, path);
  const task = data?.task;
  const now = data?.now ?? state.now;
  const seen = useSeen(`sb:seen:${repo.id}:${id}`, now);

  const inAgent = where.view === "agent" || where.view === "terminal";
  const old = questionAt(get("at"));
  const tab: Tab | "" = inAgent ? "agent" : where.view === "task" && old ? "decision" : TABS.find((x) => x === get("tab")) ?? "";
  useEffect(() => onTab(id, tab), [id, tab]);
  const here = (to?: Tab) => (url ? pullHref(repo.id, url, to) : taskHref(repo.id, id, to));

  const scope = url || "task";
  const [kept, setKept] = useStored<{ scope: string; sel: Sel; main?: boolean } | null>(`sb:agent:${repo.id}:${id}`, null);
  const [sels, setSels] = useState<Record<string, Sel>>(kept ? { [kept.scope]: kept.sel, ...(!kept.main && { task: kept.sel }) } : {});
  const [restored] = useState(kept);
  const terminal = restored && "terminal" in restored.sel ? restored.sel.terminal : null;
  const terms = usePoll<{ terminals: Term[] }>(terminal && "/api/terminals", 5000);
  const lost = Boolean(terminal && terms.data && !terms.data.terminals.some((t) => t.id === terminal));
  useEffect(() => {
    if (!lost) return;
    setSels((was) => Object.fromEntries(Object.entries(was).filter(([, s]) => !("terminal" in s && s.terminal === terminal))));
    setKept((was) => (was && "terminal" in was.sel && was.sel.terminal === terminal ? null : was));
  }, [lost]);
  const asked: Sel | null = where.view === "agent" ? { agent: get("name"), at: Number(get("at")) || null }
    : where.view === "terminal" ? { terminal: get("id") } : null;
  const opener = task && (url ? pull?.agent && { agent: pull.agent.name, at: pull.agent.created_at } : null);
  const main = task && (task.nodes.find((n) => n.name === task.mains[0] && !n.closed)
    ?? [...task.nodes].sort((a, b) => (b.last_activity ?? 0) - (a.last_activity ?? 0))[0]);
  const first: Sel | null = opener || (main ? { agent: main.name, at: main.created_at } : null);
  const sel = asked ?? sels[scope] ?? first;
  const ready = Boolean(task && (!url || pull));
  const choose = (next: Sel) => {
    setSels((was) => ({ ...was, [scope]: next }));
    if (!task) return;
    const isMain = task.mains.length === 1 && "agent" in next && next.agent === task.mains[0];
    setKept(isMain && !url ? null : { scope, sel: next, main: isMain });
  };
  useEffect(() => {
    if (ready && sel && !sels[scope]) setSels((was) => ({ ...was, [scope]: sel }));
    if (asked) choose(asked);
  }, [ready, scope, where.hash]);

  const { view, setView, pickView, broken } = useAgentView(where);
  const [changes, setChanges] = useState<Changes | null>(null);
  const [said, setSaid] = useState<{ scope: string; text: string } | null>(null);
  const [gone, setGone] = useState<number[]>([]);
  const known = useRef(new Map<number, Question>());

  const selHref = (s: Sel | null) => !s ? here("agent")
    : "terminal" in s ? terminalHref({ id: s.terminal, repo: repo.id }, id, url) : agentHref(repo.id, s.agent, s.at, undefined, id, url);
  const onSel = (next: Sel) => {
    setChanges(null);
    choose(next);
    if (tab === "agent") go(selHref(next));
  };

  task?.questions.forEach((q) => known.current.set(q.id, q));
  const open = (task?.questions ?? []).filter((q) => !gone.includes(q.id)).sort((a, b) => a.created_at - b.created_at || a.id - b.id);
  const asks = open.filter((q) => !shownByPull(q, task?.prs ?? []));
  const merges = (task?.prs ?? []).filter(asksMerge);
  const at = old ? old.id : Number(get("q")) || null;
  const aQuestion = (q: number) => taskHref(repo.id, id, "decision", q);

  useEffect(() => {
    if (task && task.id !== id) return replace(taskHref(repo.id, task.id));
    if (!task || url || tab !== "decision" || at) return;
    replace(asks[0] ? aQuestion(asks[0].id) : merges[0] ? pullHref(repo.id, merges[0].url, "decision") : here());
  }, [Boolean(task), task?.id, url, tab, at]);

  useEscape(() => {
    if (tab) go(here());
    else if (!phone && width <= OVERLAY && panel) setPanel(false);
  });

  const g = read?.github ?? null;
  const row = url ? task?.prs.find((p) => p.url === url) : undefined;
  const pullTitle = g?.title || pull?.title || row?.title || "Pull request";

  if (missing) return <NotThere what="There is no such task." />;
  if (!task || task.id !== id) return <Waiting error={error} />;

  const is = g?.state ?? pull?.state ?? row?.state;
  const ours = !url || !pull || pull.ours;
  const act: PullAct = async (verb, body) => {
    const r = await post(`/api/task/${enc(repo.id)}/pr/${verb}`, { url, ...body });
    await Promise.all([reload(), load()]);
    return r.ok ? null : r.error || "It failed.";
  };
  const askChanges = () => {
    if (!pull) return;
    const held = pull.merging ?? pull.approval;
    const choices = pull.choices ?? [];
    const to = held && choices.includes(held.to) ? held.to : pull.to ?? "";
    if (to) choose({ agent: to, at: null });
    setView("conversation");
    setChanges({ url, title: pullTitle, to, choices, takesBack: Boolean(held), pick: !to });
    setPanel(true);
    go(phone ? (to ? agentHref(repo.id, to, null, undefined, id, url) : here("agent")) : here());
  };
  const body: Omit<Parameters<typeof AgentBody>[0], "repo" | "name" | "at" | "full" | "asksHere"> = {
    view, setView: pickView, broken, say: get("say") || undefined,
    changes: changes?.url === url ? changes : null, endChanges: () => setChanges(null),
    pickTo: (to) => setChanges((was) => was && { ...was, to }),
    sendChanges: async (text, to) => {
      const failed = await act("changes", { text, to });
      if (!failed) setSaid({ scope, text: "Your request was sent." });
      return failed;
    },
  };
  const agent = (full: boolean) => (
    <AgentPanel repo={repo.id} task={task} now={now} sel={sel} onSel={onSel} running={state.herdr.running} body={body} full={full} expand={full ? undefined : selHref(sel)} phone={phone} />
  );

  const nFiles = task.issues.length + task.files.length;
  const canMerge = url ? ours && is === "open" && !(g?.draft ?? row?.draft) : asks.length + merges.length > 0;
  const count = url ? (pull?.stage === "Merge ready" && is === "open" ? 1 : 0) : asks.length + merges.length;
  const tabs: [Tab | "", string, ReactNode, boolean?, string?][] = [
    ["", "Overview", null],
    ...(!ours ? [] : [["decision", url ? "Merge" : "Decision", count ? <span className="cnt">{count}</span> : null, !canMerge,
      !url && !asks.length && merges[0] ? pullHref(repo.id, merges[0].url, "decision") : undefined] as [Tab, string, ReactNode, boolean, string?]]),
    ["pulls", url ? "Pull request" : "Pull requests", !url && task.prs.length ? <span className="n">{task.prs.length}</span> : null],
    ...(ours ? [["timeline", "Timeline", null] as [Tab, string, ReactNode]] : []),
    ["files", "Files", nFiles ? <span className="n">{nFiles}</span> : null],
    ...(ours ? [["agent", "Agent", null, false, selHref(sel)] as [Tab, string, ReactNode, boolean, string]] : []),
    ...(!url ? [["stats", "Stats", null] as [Tab, string, ReactNode]] : []),
  ];
  const stage = url ? (!ours || is === "closed" ? null : is === "merged" ? "Done" : pull?.stage ?? row?.stage) : task.stage?.stage;
  const set = url ? (is === "open" ? setWhen(now, pull?.stage_at, pull?.stage_assumed) : is ? `${is === "merged" ? "merged" : "closed"} ${ago(now, g?.ended_at ?? pull?.ended_at)}` : null)
    : setWhen(now, task.stage?.at, task.stage?.assumed);
  const late = pull ? lateCommits(pull, g) : 0;
  const pollMenus = task.nodes.filter((n) => n.menu && !n.closed);

  const header = (
    <header className="hdr">
      <div className="l1">
        {phone && <a className="ex" href={up} aria-label="Back to the list"><Icon name="back" /></a>}
        {url && <><a className="up el" href={taskHref(repo.id, id)}>{taskName(task)}</a><span className="up slash">/</span></>}
        <h3 className="el" title={url ? pullTitle : taskName(task)}>{url ? pullTitle : taskName(task)}</h3>
        {url && is === "closed" ? <span className="q">Closed, not merged</span> : !phone && <StageBar stage={stage} assumed={url ? pull?.stage_assumed : task.stage?.assumed} />}
        {url && !ours && <span className="q">Opened by somebody else, linked for reference</span>}
        {late > 0 ? <span className="bad small">{plural(late, "commit")} since</span> : set && <span className="q aside">{set}</span>}
        {!url && !phone && (
          <>
            <span className="acw"><Glyph mark={ACTIVITY[task.activity].mark} />{ACTIVITY[task.activity].say}</span>
            <span className="q el">{(task.stage?.counts.length ?? 0) > 1 && task.stage!.counts.map((c) => `${c.n} ${c.stage.toLowerCase()}`).join(", ")}</span>
          </>
        )}
        <span className="sp" />
        {url && <Outside href={url} className="tb" label="Open on GitHub">{phone ? "" : "GitHub "}</Outside>}
        <TaskMenu repo={repo} task={task} sel={sel} running={state.herdr.running} />
      </div>
      {phone && stage && (
        <div className="stand">
          <StageBar stage={stage} assumed={url ? pull?.stage_assumed : task.stage?.assumed} />
          {set && <span className="q">{set}</span>}
        </div>
      )}
      <nav className="tabs" aria-label="Parts of this task">
        {tabs.map(([key, label, n, off, href]) => off
          ? <span key={key} className="off" aria-disabled="true">{label}{n}</span>
          : <a key={key} href={href ?? here(key || undefined)} aria-current={tab === key ? "page" : undefined}>{label}{n}</a>)}
        <span className="sp" />
        {tab && !phone && <a className="tb" href={here()}><Icon name="shrink" />Back to overview <kbd>Esc</kbd></a>}
      </nav>
    </header>
  );

  const after = (text: string, q: number) => {
    setGone((was) => [...was, q]);
    const next = asks.find((x) => x.id !== q);
    setSaid({ scope: "task", text });
    load();
    replace(next ? aQuestion(next.id) : taskHref(repo.id, id));
  };
  const back = where.hash.replace(/^#\//, "");
  const prList = (wide: boolean) => task.prs.length
    ? inOrder(task.prs).map((p) => <PullRow key={p.url} repo={repo.id} p={p} now={now} wide={wide} />)
    : <p className="q nothing">No pull request yet.{task.stage?.stage && ` The work is at ${task.stage.stage}.`}</p>;
  const pullBody = pull ? <PullSummary pull={pull} read={read} /> : <p className="q">Loading</p>;
  const timeline = url ? (
    pull?.timeline ? <Timeline items={pull.timeline} repo={repo.id} task={id} now={now} seen={null} /> : <p className="q">Nothing yet</p>
  ) : (
    <>
      <Timeline items={task.timeline} repo={repo.id} task={id} now={now} seen={seen} older={task.older > 0 && <button className="lk older" onClick={() => setEntries(entries + PAGE)}>Show older <span className="q">{task.older} more</span></button>} />
    </>
  );

  const full = () => {
    if (tab === "stats") return <Opened wide><TaskStats repo={repo.id} task={task} /></Opened>;
    if (tab === "agent") return agent(true);
    if (tab === "pulls") return <Opened wide>{url ? <><div className="bs from"><GitHubAge read={read} now={now} /></div>{pullBody}</> : prList(true)}</Opened>;
    if (tab === "timeline") return <Opened>{timeline}</Opened>;
    if (tab === "files") return <Suspense fallback={<Waiting error={null} />}><Files repo={repo.id} task={task} back={back} /></Suspense>;
    if (url) return pull ? <MergeView key={url} repo={repo.id} pull={pull} read={read} now={now} title={pullTitle} act={act} changes={askChanges} onDone={() => go(here())} /> : <Waiting error={null} />;
    const q = at ? open.find((x) => x.id === at) ?? known.current.get(at) : undefined;
    if (!at) return <Waiting error={null} />;
    if (!q) return <NotThere what="That question is closed." />;
    return (
      <QuestionView
        key={q.id}
        q={q}
        repo={repo.id}
        now={now}
        back={back}
        closed={!open.some((x) => x.id === q.id)}
        others={{ n: asks.findIndex((x) => x.id === q.id) + 1, of: asks.map((x) => ({ id: x.id, href: aQuestion(x.id) })) }}
        onSent={(text) => after(text, q.id)}
      />
    );
  };

  const next = rows.find((n) => n.task !== `${repo.id} ${id}`);
  const nextLink = next && !phone && <a className="b p" href={next.href}>Next: {NEXT[next.kind]}</a>;
  const ask = (mark: Mark, title: string, detail: string | undefined, href: string) => (
    <a className="bar ask" href={href}>
      <Glyph mark={mark} /><b>{title}</b><span className="el q">{detail}</span><span className="sp" /><span className="go">Open</span>
    </a>
  );
  const tell = (text: ReactNode, extra?: ReactNode) => (
    <div className="bar"><span className="el q">{text}</span>{extra}<span className="sp" />{nextLink}</div>
  );
  const bar = () => {
    if (url) {
      if (!pull) return tell("Loading");
      if (!pull.ours) return tell("Opened by somebody else. Nothing to decide here.");
      if (is !== "open") return tell(is === "merged" ? `Merged ${ago(now, g?.ended_at ?? pull.ended_at)}.` : "Closed without merging.");
      const held = pull.merging;
      const landed = asks.filter((q) => pull.questions.some((x) => x.id === q.id));
      if (pull.stage === "Merge ready" && !g?.draft) {
        const boxes = openBoxes(g?.comment?.text ?? "").length;
        return ask("merge", `Ready for your merge${landed.length ? `, ${plural(landed.length, "decision")} needed` : ""}`, said?.scope === url ? said.text : late ? `${plural(late, "commit")} since it was marked Merge ready` : boxes ? `${plural(boxes, "box").replace("boxs", "boxes")} not ticked on GitHub` : undefined, here("decision"));
      }
      if (landed.length) return ask("you", `${plural(landed.length, "decision")} needed`, landed[0].body, aQuestion(landed[0].id));
      if (held) {
        return tell(
          <><b className="good">sb is merging {short(held.head)}.</b> {mergingSay(g)}</>,
          <button className="tb" onClick={async () => setSaid({ scope, text: (await act("take-back", { head: held.head })) ?? "The merge was stopped." })}>Stop the merge</button>,
        );
      }
      if (said?.scope === url) return tell(said.text);
      return tell(g?.draft ? "A draft, so it cannot be merged yet." : `${pull.stage ? `At ${pull.stage}. ` : ""}Nobody has asked for this merge yet.`, !g?.draft && <a className="b" href={here("decision")}>Open merge</a>);
    }
    const done = said?.scope === "task" ? said.text : "";
    const mergeSay = `${done && `${done} `}${merges.length > 1 ? `${merges.length} ready for your merge` : "Ready for your merge"}`;
    if (asks[0]) return ask("you", `${plural(asks.length, "decision")} needed${merges.length ? `, ${merges.length} to merge` : ""}`, asks[0].body, aQuestion(asks[0].id));
    if (merges[0]) return ask("merge", mergeSay, pullName(merges[0]), pullHref(repo.id, merges[0].url, "decision"));
    if (pollMenus[0]) return ask("you", "Waiting in its terminal", pollMenus[0].name, agentHref(repo.id, pollMenus[0].name, pollMenus[0].created_at, "conversation", id));
    const still = task.activity === "stuck" && task.nodes.find((n) => !n.closed && (n.gone || n.derived === "stalled"));
    if (still) return ask("stuck", "Agent is stuck", `${still.name}, ${still.gone ? "its pane is gone" : `last active ${ago(now, still.last_activity)}`}`, agentHref(repo.id, still.name, still.created_at, "conversation", id));
    if (done) return tell(<b className="good">{done}</b>);
    return tell(task.finished ? `Finished ${ago(now, task.finished_at)}.` : "No decision needed here.");
  };

  const pullsHead = (
    <>
      {url ? "Pull request" : "Pull requests"}
      <span className="sp" />
      {url ? <GitHubAge read={read} now={now} /> : task.unchecked && <span className="bad small">Not checked. GitHub has not answered</span>}
    </>
  );
  const overview = () => {
    if (phone) {
      return (
        <div className="mid" style={{ gridTemplateRows: "minmax(0, 1fr) 56px" }}>
          <section className="card"><div className="scr">
            <div className="ch">{pullsHead}</div><div className="pad">{url ? pullBody : prList(false)}</div>
            {ours && <><div className="ch ruled">Timeline</div><div className="pad">{timeline}</div></>}
          </div></section>
          {bar()}
        </div>
      );
    }
    const over = width <= OVERLAY;
    const beside = panel && ours;
    const top = url ? (sizes.pull ? `${sizes.pull}px` : "58%") : `${sizes.pulls}px`;
    return (
      <div className="bench" style={{ gridTemplateColumns: `minmax(0, 1fr)${beside && !over ? ` ${sizes.agent}px` : ""}` }}>
        <div className="mid" style={{ gridTemplateRows: `${ours ? `minmax(90px, ${top}) ` : ""}minmax(120px, 1fr) 56px` }}>
          <section className="card">
            <div className="ch">{pullsHead}<a className="ex" href={here("pulls")} aria-label="Expand pull requests" title="Expand pull requests"><Icon name="expand" /></a></div>
            <div className="scr"><div className="pad">{url ? pullBody : prList(false)}</div></div>
            {ours && <Edge of={url ? "pull" : "pulls"} side="bottom" label="Height of pull requests" />}
          </section>
          {ours && (
            <section className="card">
              <div className="ch">Timeline<span className="sp" /><a className="ex" href={here("timeline")} aria-label="Expand the timeline" title="Expand the timeline"><Icon name="expand" /></a></div>
              <div className="scr"><div className="pad">{timeline}</div></div>
            </section>
          )}
          {bar()}
        </div>
        {beside && (over ? <div className="lay" style={{ width: sizes.agent }}>{agent(false)}</div> : agent(false))}
      </div>
    );
  };
  return <div className="right">{header}{tab ? full() : overview()}</div>;
}

function TaskMenu({ repo, task, sel, running }: { repo: RepoState; task: FullTask; sel: Sel | null; running: boolean }) {
  const [win, setWin] = useState<"name" | "move" | "close" | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  const node = sel && "agent" in sel ? task.nodes.find((n) => n.name === sel.agent && !n.closed) : undefined;
  const close = () => setWin(null);
  return (
    <>
      {said && <span className="q" role="status">{said}</span>}
      <Popup label={<Icon name="more" />} title="Rename, move or close this task" at="mn">
        {(shut) => (
          <>
            <button onClick={() => { setWin("name"); shut(); }}>Rename</button>
            <button onClick={() => { setWin("move"); shut(); }}>Move into another task</button>
            <button
              disabled={!node || !running}
              title="Moves focus inside herdr. It cannot bring the herdr window to the front"
              onClick={async () => {
                shut();
                const r = await post(`/api/agent/${enc(repo.id)}/${enc(node!.name)}/focus`);
                setSaid(r.ok ? "Focused in herdr" : r.error || "That did not work");
                setTimeout(() => setSaid(null), 4000);
              }}
            >
              Focus in herdr
            </button>
            {!task.finished && <button className="bad" onClick={() => { setWin("close"); shut(); }}>Close task</button>}
          </>
        )}
      </Popup>
      {win === "name" && (
        <Rename
          what="task"
          name={task.title || ""}
          save={async (title) => {
            const r = await post(`/api/task/${enc(repo.id)}/${enc(task.id)}/rename`, { title });
            return r.ok ? null : r.error || "It was not renamed.";
          }}
          onClose={close}
        />
      )}
      {win === "move" && <MoveTask repo={repo} task={task} onClose={close} />}
      {win === "close" && <CloseTask repo={repo.id} task={task} onClose={close} />}
    </>
  );
}

/** A question that belongs to no task, such as one about the text in New task. */
export function LooseQuestion({ state, repo, id, rows, back }: { state: State; repo: string; id: number; rows: Need[]; back: string }) {
  const inRepo = state.repos.find((r) => r.id === repo);
  const live = inRepo?.questions.find((q) => q.id === id);
  const known = useRef<Question>();
  const [said, setSaid] = useState<string | null>(null);
  if (live) known.current = live;
  useEffect(() => {
    if (live?.task_id) replace(questionHref(repo, live));
  }, [live?.task_id]);
  const q = known.current;
  const next = rows.find((n) => !n.key.endsWith(` ${repo} ${id}`));
  if (said || !q) {
    return (
      <section className="card quiet">
        <h3>{said ?? "That question is closed."}</h3>
        {said && q?.request && <p>{said.startsWith("Answer") ? "What it started shows above the New task box." : "Nothing was started."}</p>}
        <p className="bs">
          {next && <a className="b p" href={next.href}>Next: {NEXT[next.kind]}</a>}
          <a className="b" href={back}>Back</a>
        </p>
      </section>
    );
  }
  const request = q.request && inRepo?.requests.find((x) => x.question?.id === id);
  return (
    <div className="right alone">
      <header className="hdr"><div className="l1"><h3 className="el">{q.request ? "Your new task" : q.asker}</h3><span className="q el">{request ? `${typed(request)}: ${request.text}` : inRepo?.name}</span></div></header>
      <QuestionView key={id} q={q} repo={repo} now={state.now} back={`needs?at=${enc(`q-${repo}-${id}`)}`} closed={!live} onSent={setSaid} />
    </div>
  );
}

