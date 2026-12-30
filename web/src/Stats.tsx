import { createContext, useContext, useState } from "react";
import { State, FullTask, plural, pullHref, taskHref, taskName } from "./api";
import { LeftRunning, Machine, memory, percent } from "./Computer";
import { agentHref, pullName } from "./parts";

type Value = number | null;
type Day = { seconds: Value; cost: Value; tokens: Value; missing: string[]; saved: Value; unsaved: string[] };
type Agent = {
  name: string; at: number; repo: string; task: string | null; closed: boolean; state: string;
  tool: string | null; context: Value; recent: Value; days: Record<string, Day>;
};
type Lines = number[][];
type Change = { reason?: string; exclude?: boolean; url: string | null; lines: Lines | null; merged: string | null };
export type Work = {
  agents: Agent[]; starts: number[]; days: string[]; loading: boolean;
  lines: Record<string, Record<string, Change[]>>; waits: Record<string, [string, number, number][]>;
};
export const WorkContext = createContext<Work | null>(null);
export const WorkError = createContext(false);

function Reading() {
  return <p className="q">{useContext(WorkError) ? "Could not read stats. Retrying…" : "Reading stats…"}</p>;
}
const kinds = ["Code and docs", "Tests", "Generated"];
const sum = (values: Value[]) => values.reduce<Value>((s, n) => n == null ? s : (s ?? 0) + n, null);
const number = (n: number) => n.toLocaleString();
const short = Intl.NumberFormat("en", { notation: "compact" });
const compact = (n: Value) => n == null ? "" : short.format(n);
const price = (n: Value) => n == null ? "" : "$" + n.toFixed(n >= 100 ? 0 : 2);
const duration = (s: Value) => {
  if (s == null) return "";
  const minutes = Math.floor(s / 60);
  return [minutes >= 60 && Math.floor(minutes / 60) + " h", minutes % 60 && minutes % 60 + " min", !minutes && Math.floor(s) + " s"].filter(Boolean).join(" ");
};
const total = (rows: Change[], col = 0) => sum(rows.map(r => r.lines && r.lines.reduce((s, v) => s + v[col], 0)));
const diff = (rows: Change[]) => total(rows) == null ? "" : "+" + number(total(rows)!) + " −" + number(total(rows, 1)!);
const breakdown = (rows: Change[]) => kinds.map((_, i) => sum(rows.map(r => r.lines && r.lines[i][0])));
const key = (a: Agent) => [a.repo, a.name, a.at].join("/");
const reason = (rows: Change[]) => [...new Set(rows.map(r => r.reason).filter(Boolean))].join(". ") || undefined;
const changes = (work: Work, repo: string) => Object.values(work.lines[repo] ?? {}).flat();

function usage(agents: Agent[], days: string[]) {
  const values = agents.flatMap(a => days.map(d => a.days[d]).filter(Boolean));
  return {
    seconds: sum(values.map(v => v.seconds)), tokens: sum(values.map(v => v.tokens)),
    cost: sum(values.map(v => v.cost)), missing: [...new Set(values.flatMap(v => v.missing))],
  };
}

function summary(work: Work, days: string[], repo?: string, task?: string) {
  const agents = work.agents.filter(a => !repo || (a.repo === repo && a.task === task));
  const start = work.starts[work.starts.length - days.length];
  const waits = Object.entries(work.waits).flatMap(([id, rows]) => repo && id !== repo ? [] :
    rows.filter(([t, , end]) => (!task || t === task) && end > start).map(([, begin, end]) => end - Math.max(start, begin)));
  const lines = repo && task ? (work.lines[repo]?.[task] ?? []).filter(r => !r.merged || days.includes(r.merged))
    : Object.keys(work.lines).flatMap(id => changes(work, id)).filter(r => !r.exclude && r.merged && days.includes(r.merged));
  const counted = lines.filter(r => !r.exclude);
  return { ...usage(agents, days), agents, lines, counted, added: total(counted), waited: sum(waits), waits };
}

function Missing({ models }: { models: string[] }) {
  return models.length ? <p className="q">API cost excludes models without prices: {models.join(", ")}</p> : null;
}

/** What keeping idle agents' caches warm has saved, less what it cost. */
export function Saved({ agents, days }: { agents: Agent[]; days: string[] }) {
  const values = agents.flatMap(a => days.map(d => a.days[d]).filter(Boolean));
  const saved = sum(values.map(v => v.saved));
  const unsaved = [...new Set(values.flatMap(v => v.unsaved))];
  return <>
    <p className="q">{saved == null ? "Nothing saved yet."
      : saved < 0 ? `Cost ${price(-saved)} more than it saved in the last 30 days, at API prices.`
      : `Saved ${price(saved)} in the last 30 days at API prices, after its own cost.`}</p>
    {!!unsaved.length && <p className="q">Not counted, no price: {unsaved.join(", ")}</p>}
  </>;
}

export function LimitStats({ tool }: { tool: string }) {
  const w = useContext(WorkContext);
  if (!w) return null;
  const agents = w.agents.filter(a => a.tool === tool);
  const top = agents.filter(a => a.recent).sort((a, b) => b.recent! - a.recent!).slice(0, 3);
  const u = usage(agents, w.days.slice(-7));
  if (!top.length && u.cost == null && !u.missing.length) return null;
  return <div className="ub">
    {!!top.length && <span className="q">Most new tokens in the last 5 hours</span>}
    {top.map(a => <span key={key(a)}><a href={agentHref(a.repo, a.name, a.at)} className="m el">{a.name}</a><b>{compact(a.recent)}</b></span>)}
    {u.cost != null && <><span>Last 7 days at API prices<b>{price(u.cost)}</b></span><small>At list prices, not a bill</small></>}
    <Missing models={u.missing} />
  </div>;
}

export function AgentLine({ repo, name, at }: { repo: string; name: string; at: number }) {
  const w = useContext(WorkContext);
  const machine = useContext(Machine);
  const a = w?.agents.find(a => a.repo === repo && a.name === name && a.at === at);
  if (!w || !a) return null;
  const u = usage([a], w.days);
  const p = !a.closed && machine?.agents?.find(p => p.repo === repo && p.name === name);
  const items = [p && memory(p.memory), a.context != null && compact(a.context) + " context", u.tokens != null && compact(u.tokens) + " tokens", price(u.cost), duration(u.seconds)].filter(Boolean);
  return items.length ? <div className="al q" title={"Last 30 days. At list prices, not a bill" + (u.missing.length ? ". Excludes " + u.missing.join(", ") : "")}>{items.join(" · ")}</div> : null;
}

export function PullLines({ repo, url }: { repo: string; url: string }) {
  const w = useContext(WorkContext);
  const rows = w ? changes(w, repo).filter(r => r.url === url) : [];
  return <span className="q" title={reason(rows)}>{diff(rows)}</span>;
}

export function TrackWork({ repo, task }: { repo: string; task: string }) {
  const w = useContext(WorkContext);
  const x = w && summary(w, w.days, repo, task);
  return <span className="wk" title={x && reason(x.lines) || "Lines and time worked in the last 30 days"}>{x && <>{diff(x.counted)}<span className="q">{duration(x.seconds)}</span></>}</span>;
}

function Tiles({ x, task }: { x: ReturnType<typeof summary>; task?: boolean }) {
  const sorted = [...x.waits].sort((a, b) => a - b);
  const middle = sorted.length / 2;
  const typical = sorted.length ? (sorted[Math.floor(middle)] + sorted[Math.ceil(middle) - 1]) / 2 : null;
  const unavailable = x.counted.filter(r => r.url && !r.lines).length;
  const loading = useContext(WorkContext)?.loading;
  const tiles = [
    [task ? "Lines" : "Merged lines", diff(x.counted), loading ? "" : plural(x.counted.filter(r => r.url).length, "pull request")],
    ["Agents worked", duration(x.seconds), task ? plural(x.agents.length, "agent") : "Added up over all agents"],
    ["New tokens", compact(x.tokens), "Not counting re-reads"],
    ["API cost", price(x.cost), "At list prices, not a bill"],
    ["Waited on you", duration(task ? x.waited : typical), task ? "From question to answer" : "Median of " + plural(sorted.length, "question")],
  ];
  return <><div className="tls">{tiles.map(([label, value, sub]) => <div className="tl1" key={label} title={label === "Lines" ? reason(x.lines) : undefined}>
    <span className="q">{label}</span><b>{value}</b><span className="q">{sub}</span>
  </div>)}</div>
    {!!unavailable && <p className="q">Line totals omit {plural(unavailable, "pull request")} with unavailable counts.</p>}
    <Missing models={x.missing} /></>;
}

function Agents({ agents, days, state }: { agents: Agent[]; days: string[]; state?: State }) {
  const machine = useContext(Machine);
  const rows = agents.map(a => ({ a, p: a.closed ? undefined : machine?.agents?.find(p => p.repo === a.repo && p.name === a.name) }));
  if (state) rows.sort((a, b) => (b.p?.memory ?? 0) - (a.p?.memory ?? 0));
  if (!rows.length) return <p className="q">{state ? "No agents are open." : "No agents in this task."}</p>;
  return <div className="tw"><table className="tb1">
    <thead><tr><th>Agent</th><th>Now</th>{["Worked", "Tokens", "API cost", "Context", "Memory", "Processor"].map(n => <th key={n} className="r">{n}</th>)}</tr></thead>
    <tbody>{rows.map(({ a, p }) => {
      const u = usage([a], days);
      const task = state?.repos.find(r => r.id === a.repo)?.tasks.find(t => t.id === a.task);
      return <tr key={key(a)} className={a.closed ? "off" : ""}>
        <td><a className="lk2 m" href={agentHref(a.repo, a.name, a.at, undefined, a.task ?? undefined)}>{a.name}</a>
          <span className="q sub el">{[a.tool === "claude" ? "Claude" : a.tool === "codex" ? "Codex" : "", task && taskName(task)].filter(Boolean).join(" · ")}</span></td>
        <td>{a.state}<span className="q sub m el">{p?.runs}</span></td>
        {[duration(u.seconds), compact(u.tokens), price(u.cost), compact(a.context), memory(p?.memory), percent(p?.processor)].map((v, i) => <td key={i} className="r">{v}</td>)}
      </tr>;
    })}</tbody>
  </table></div>;
}

const Legend = () => <span className="ky">{kinds.map((k, i) => <span key={k}><i className={"k" + i} />{k}</span>)}</span>;

export function TaskStats({ repo, task }: { repo: string; task: FullTask }) {
  const w = useContext(WorkContext);
  if (!w || (w.loading && !w.agents.length)) return <Reading />;
  const x = summary(w, w.days, repo, task.id);
  const max = Math.max(1, ...x.lines.map(r => total([r]) ?? 0));
  return <div className="sta">
    <Tiles x={x} task />
    <h4>Lines added <Legend /></h4>
    {x.lines.map((r, index) => {
      const pr = task.prs.find(p => p.url === r.url);
      return <div key={index} className="ln" title={r.reason}>
        {r.url ? <a className="lk2 el" href={pullHref(repo, r.url)}>{pr ? pullName(pr) : r.url}</a> : <span>Not in a pull request yet</span>}
        <span className="sg" title={r.lines?.map(([a, d], i) => kinds[i] + " +" + a + " −" + d).join(", ")}>
          {breakdown([r]).map((n, i) => n ? <i key={i} className={"k" + i} style={{ width: n / max * 100 + "%" }} /> : null)}
        </span><span className="r">{diff([r])}</span>
      </div>;
    })}
    <h4>Agents</h4><Agents agents={x.agents} days={w.days} />
    <Notes loading={w.loading} />
  </div>;
}

function Notes({ loading }: { loading: boolean }) {
  return <p className="q nt1">{loading && "Reading stats… "}Work goes back 30 days because Claude Code deletes older conversations. Totals include only available records. Generated files include lock files, builds and files marked as generated. Agent memory includes child processes. API cost uses public list prices, not a bill.</p>;
}

function Chart({ days, data, fmt }: { days: string[]; data: Value[][]; fmt: (n: number) => string }) {
  const peak = Math.max(0, ...data.map(d => sum(d) ?? 0));
  const step = 10 ** Math.floor(Math.log10(peak || 1));
  const max = Math.ceil(peak / step) * step;
  const style = { gridTemplateColumns: "repeat(" + days.length + ", minmax(0, 1fr))" };
  return <div className="cc">
    <div className="cy">{max > 0 && [max, max / 2, 0].map(n => <span key={n}>{fmt(n)}</span>)}</div>
    <div className="cp1" style={style}>{days.map((day, i) => {
      const v = data[i];
      const n = sum(v);
      const label = day + (n == null ? "" : ": " + fmt(n));
      return <div className="cd" key={day} tabIndex={0} aria-label={label}>
        <span className="cs" style={{ height: max ? (n ?? 0) / max * 100 + "%" : 0 }}>
          {v.map((part, j) => part ? <i key={j} className={"k" + j} style={{ flex: part }} /> : null)}
        </span>
        <span className="ct">{label}{v.length > 1 && v.map((part, j) => part == null ? null : <span key={j}>{kinds[j]} {fmt(part)}</span>)}</span>
      </div>;
    })}</div>
    <div className="cx" style={style}>{days.map((day, i) => <span key={day}>{days.length > 7 ? i % 5 ? "" : day.slice(-2) :
      new Date(day + "T12:00:00").toLocaleDateString(undefined, { weekday: "short" })}</span>)}</div>
  </div>;
}

const columns = { title: "Task", stage: "Stage", added: "Lines", seconds: "Worked", tokens: "Tokens", cost: "API cost", waited: "Waited on you" };
type Column = keyof typeof columns;

function TaskTable({ state, work, days }: { state: State; work: Work; days: string[] }) {
  const [sort, setSort] = useState<Column>("added");
  const [asc, setAsc] = useState(false);
  const rows = state.repos.flatMap(r => r.tasks.map(t => ({
    repo: r.id, id: t.id, finished: t.finished, title: taskName(t), stage: t.stage?.stage ?? "", ...summary(work, days, r.id, t.id),
  }))).filter(x => !x.finished || x.seconds != null || x.tokens != null || x.waited != null || x.lines.length);
  const unassigned = work.agents.filter(a => !a.task);
  const rest = usage(unassigned, days);
  const waits = Object.values(work.waits).flat().filter(([t, , end]) => !t && end > work.starts[work.days.length - days.length])
    .map(([, start, end]) => end - Math.max(start, work.starts[work.days.length - days.length]));
  if (rest.tokens != null || rest.seconds != null || waits.length) rows.push({
    repo: "", id: "", finished: false, title: "Not in a task", stage: "", ...rest, agents: unassigned,
    lines: [], counted: [], added: null, waited: sum(waits), waits,
  });
  rows.sort((a, b) => {
    const l = a[sort], r = b[sort];
    if (l == null || r == null) return Number(l == null) - Number(r == null);
    return (asc ? 1 : -1) * (typeof l === "number" ? l - Number(r) : l.localeCompare(String(r)));
  });
  return <div className="tw"><table className="tb1"><thead><tr>
    {(Object.keys(columns) as Column[]).map((k, i) => <th key={k} className={i > 1 ? "r" : ""} aria-sort={k === sort ? asc ? "ascending" : "descending" : "none"}>
      <button onClick={() => { setSort(k); setAsc(k === sort ? !asc : i < 2); }}>{columns[k]}{sort === k && (asc ? " ▴" : " ▾")}</button>
    </th>)}
  </tr></thead><tbody>{rows.map(x => <tr key={x.repo + "/" + x.id} title={reason(x.lines)}>
    <td>{x.id ? <a className="lk2 el" title={x.title} href={taskHref(x.repo, x.id, "stats")}>{x.title}</a> : x.title}</td><td>{x.stage}</td>
    {[diff(x.counted), duration(x.seconds), compact(x.tokens), price(x.cost), duration(x.waited)].map((v, i) => <td key={i} className="r">{v}</td>)}
  </tr>)}</tbody></table></div>;
}

export function StatsView({ state }: { state: State }) {
  const [period, setPeriod] = useState(7);
  const [cost, setCost] = useState(false);
  const repo = state.repos[0].id;
  const agents = useContext(Machine)?.agents?.filter(a => a.repo === repo);
  const all = useContext(WorkContext);
  const work = all && {
    ...all, agents: all.agents.filter(a => a.repo === repo),
    waits: { [repo]: all.waits[repo] ?? [] }, lines: { [repo]: all.lines[repo] ?? {} },
  };
  const days = work?.days.slice(-period) ?? [];
  const x = work && summary(work, days);
  const unmatched = work?.agents.filter(a => a.closed && !a.tool && a.at >= work.starts[work.starts.length - period]).length;
  return <div className="right plain">
    <header className="hdr"><div className="l1"><h3>Stats</h3><span className="sp" />
      <div className="seg">{[1, 7, 30].map(n => <button key={n} aria-pressed={period === n} onClick={() => setPeriod(n)}>{n === 1 ? "Today" : n + " days"}</button>)}</div>
    </div></header>
    <section className="card"><div className="scr"><div className="sta stv">
      {work && x && !(work.loading && !work.agents.length) ? <>
        <Tiles x={x} />
        {!!unmatched && <p className="q">Totals omit {plural(unmatched, "closed agent")} without a saved conversation.</p>}
        <div className="two1">
          <div><h4>Merged lines added <Legend /></h4>
            <Chart days={days} data={days.map(d => breakdown(x.lines.filter(r => r.merged === d)))} fmt={compact} /></div>
          <div><h4>{cost ? "API cost" : "New tokens"}<span className="sp" /><span className="seg sm1">
            <button aria-pressed={!cost} onClick={() => setCost(false)}>Tokens</button><button aria-pressed={cost} onClick={() => setCost(true)}>API cost</button>
          </span></h4>
            <Chart days={days} data={days.map(d => [usage(x.agents, [d])[cost ? "cost" : "tokens"]])} fmt={cost ? price : compact} /></div>
        </div>
        <h4>Tasks <span className="q">Lines include work in progress</span></h4><TaskTable state={state} work={work} days={days} />
        <h4>Open agents {!!agents?.length && <span className="q">{memory(sum(agents.map(a => a.memory)))} of memory together</span>}</h4><Agents agents={work.agents.filter(a => !a.closed)} days={days} state={state} />

      </> : <Reading />}
      <LeftRunning repo={repo} />
      {work && <Notes loading={work.loading} />}
    </div></div></section>
  </div>;
}
