import { createContext, useContext, useState } from "react";
import { ago, plural, post, span } from "./api";
import { agentHref } from "./parts";
import { Popup } from "./Window";

type Program = { name: string; memory: number; processor: number | null; processes: number };
type Process = Program & {
  repo: string; pid: number; start: number; agent: string; closed_at: number; started: number;
  app: boolean; port: number | null; folder: string | null;
};
export type Computer = {
  name: string; at: number; memory_total: number; memory_used: number; pressure: string; processor: number; cores: number;
  disk?: { free: number; total: number }; worktrees?: { count: number; bytes: number };
  swap?: { used: number; total: number; in_rate: number | null; out_rate: number | null };
  history: [number, number | null, number | null][];
  agents?: (Program & { repo: string | null; state: string; runs: string; pane: string })[];
  others?: Program[]; rest?: { processor: number | null; biggest: string }; left?: Process[];
};

export const Machine = createContext<Computer | null>(null);
export const percent = (v?: number | null) => v == null ? "" : Math.round(v) + "%";
export const memory = (v?: number | null) => v == null ? "" : v >= 2 ** 30 ? (v / 2 ** 30).toFixed(1) + " GB" : Math.round(v / 2 ** 20) + " MB";

const keyOf = (p: Process) => p.pid + "-" + p.start;

/** What closed agents left running, with ticks to stop several together. The top tick skips apps such as Docker. */
export function LeftRunning({ repo }: { repo?: string }) {
  const m = useContext(Machine);
  const [ticked, setTicked] = useState<string[]>([]);
  const [stopping, setStopping] = useState<string[]>([]);
  const [stopped, setStopped] = useState<string[]>([]);
  const [message, setMessage] = useState("");
  const left = m?.left?.filter(p => (!repo || p.repo === repo) && !stopped.includes(keyOf(p))) ?? [];
  const usual = left.filter(p => !p.app);
  const chosen = left.filter(p => ticked.includes(keyOf(p)));
  const all = usual.length > 0 && usual.every(p => chosen.includes(p));
  const total = (list: Process[]) => memory(list.reduce((s, p) => s + p.memory, 0));
  const busy = stopping.length > 0;
  const stop = async () => {
    setStopping(chosen.map(keyOf));
    setMessage("");
    const result = await post("/api/computer/local/process/stop", { programs: chosen.map(p => [p.pid, p.start]) });
    setStopping([]);
    setTicked([]);
    if (result.ok) setStopped([...stopped, ...chosen.map(keyOf)]);
    setMessage(result.ok ? "Stopped " + chosen.length : result.error || "Could not stop");
  };
  if (!left.length) return message ? <p className="q left-running" role="status">{message}</p> : null;
  return <section className="left-running"><h4>Left running by closed agents</h4>
    <label className="lf">
      <input type="checkbox" checked={all} disabled={busy || !usual.length} ref={el => { if (el) el.indeterminate = chosen.length > 0 && !all; }}
        onChange={() => setTicked(all ? [] : usual.map(keyOf))} />
      <b>{plural(left.length, "program")}</b><b>{total(left)}</b><span className="q">Running</span>
    </label>
    {left.map(p => <label className="lf" key={keyOf(p)}>
      <input type="checkbox" checked={chosen.includes(p)} disabled={busy}
        onChange={() => setTicked(chosen.includes(p) ? ticked.filter(k => k !== keyOf(p)) : [...ticked, keyOf(p)])} />
      <span>{p.name}{p.port && <> <a className="lk" href={"http://localhost:" + p.port} target="_blank" rel="noreferrer">localhost:{p.port}</a></>}
        <span className="q">{p.app ? "Opened by " + p.agent : [p.folder, "from " + p.agent].filter(Boolean).join(", ")}, closed {ago(Date.now() / 1000, p.closed_at)}</span>
      </span>
      <span>{memory(p.memory)}</span>
      <span className="q">{stopping.includes(keyOf(p)) ? "Stopping" : span(Date.now() / 1000 - p.started)}</span>
    </label>)}
    <div className="bs"><button className="b del" disabled={busy || !chosen.length} onClick={stop}>
      {busy ? "Stopping" : chosen.length ? `Stop ${chosen.length}, frees ${total(chosen)}` : "Stop selected"}
    </button><span className="q" role="status">{message}</span></div>
  </section>;
}

function Spark({ m, index, tone }: { m: Computer; index: 1 | 2; tone: string }) {
  const runs: number[][] = [];
  let last = 0;
  for (const p of m.history) {
    const value = p[index];
    if (value == null) { last = 0; continue; }
    if (!runs.length || !last || p[0] - last > 60) runs.push([]);
    runs[runs.length - 1].push(100 - (m.at - p[0]) / 36, 23 - value * .22);
    last = p[0];
  }
  return <svg className={"spk " + tone} viewBox="0 0 100 24" preserveAspectRatio="none" aria-hidden="true">
    {runs.map((run, i) => <g key={i}>
      <polygon opacity=".14" points={run[0] + ",24 " + run.join(" ") + " " + run[run.length - 2] + ",24"} />
      <polyline className="l" vectorEffect="non-scaling-stroke" points={run.join(" ")} />
    </g>)}
  </svg>;
}

function ProgramRow({ p, max, sub, href, close }: { p: Program; max: number; sub?: string; href?: string; close?: () => void }) {
  const content = <>
    <span className="el" title={sub}><span className={href ? "m" : ""}>{p.name}</span><span className="q sub el">{sub}</span></span>
    <span className="sg">{max > 0 && p.memory != null && <i className="k0" style={{ width: p.memory / max * 100 + "%" }} />}</span>
    <span>{memory(p.memory)}</span><span>{percent(p.processor)}</span>
  </>;
  return href ? <a className="mr1" href={href} onClick={close}>{content}</a> : <div className="mr1">{content}</div>;
}

const chip = <g className="chip1"><rect x="6" y="6" width="12" height="12" rx="2.5" /><path d="M9.5 6V3M14.5 6V3M9.5 21v-3M14.5 21v-3M6 9.5H3M6 14.5H3M21 9.5h-3M21 14.5h-3" /></g>;

function Details({ m, tone, close }: { m: Computer; tone: string; close: () => void }) {
  const { swap, disk, worktrees, agents, others, rest } = m;
  const rate = swap?.in_rate == null || swap.out_rate == null ? null : (swap.in_rate + swap.out_rate) / 2 ** 20;
  return <>
    <section className="ug">
      <div className="uh"><svg width="18" height="18" viewBox="0 0 24 24">{chip}</svg><b>{m.name}</b>
        <span className="q">{[memory(m.memory_total), m.cores && plural(m.cores, "core")].filter(Boolean).join(", ")}</span>
        <span className="sp" />{m.pressure && <span className={"prs1 " + tone}>Memory pressure {m.pressure}</span>}
      </div>
      <div className="mm">
        {m.memory_used != null && <span><span className="q">Memory used</span><b>{percent(m.memory_used)}</b><Spark m={m} index={1} tone={tone} /></span>}
        {m.processor != null && <span><span className="q">Processor</span><b>{percent(m.processor)}</b><Spark m={m} index={2} tone="cp" /></span>}
      </div>
      <div className="m4">
        {swap && <span><span className="q">Swap used</span>{memory(swap.used)} of {memory(swap.total)}</span>}
        {rate != null && <span><span className="q">Swap now</span>{rate < 1 ? "Not moving" : rate.toFixed(1) + " MB/s"}</span>}
        {disk && <span><span className="q">Disk free</span>{Math.round(disk.free / 1e9)} of {Math.round(disk.total / 1e9)} GB</span>}
        {worktrees && <span><span className="q">Worktrees</span>{worktrees.count}, {memory(worktrees.bytes)}</span>}
      </div>
    </section>
    {agents && <section className="ug mt1">
      {agents.length === 0 ? <p className="q">No agents are open.</p> : <div className="mr1 mh1"><span><b>Agents</b> <span className="q">{agents.length}, with everything they run</span></span><span />
        <b>{memory(agents.reduce((s, a) => s + a.memory, 0))}</b>
        <b>{agents.every(a => a.processor != null) && percent(agents.reduce((s, a) => s + a.processor!, 0))}</b>
      </div>}
      {agents.map(a => <ProgramRow key={a.pane + a.name} p={a} max={agents[0].memory} close={close}
        href={a.repo ? agentHref(a.repo, a.name) : undefined} sub={[a.state, a.runs && "running " + a.runs].filter(Boolean).join(", ")} />)}
    </section>}
    {others && <section className="ug mt1">
      <div className="mr1 mh1"><span><b>Everything else</b> <span className="q">biggest first</span></span></div>
      {others.map(p => <ProgramRow key={p.name} p={p} max={others[0].memory} sub={p.processes > 1 ? p.processes + " processes" : ""} />)}
      {rest && m.name === "This Mac" && <div className="mr1"><span>macOS and the rest<span className="q sub">{rest.biggest && rest.biggest + " is the biggest"}</span></span><span /><span /><span>{percent(rest.processor)}</span></div>}
    </section>}
    <LeftRunning />
    <div className="uk q"><a className="lk" href="#/stats" onClick={close}>Open Stats</a><span className="sp" />Lines show the last hour. {m.at && "Read " + ago(Date.now() / 1000, m.at)}</div>
  </>;
}

export function ComputerButton({ onOpen }: { onOpen: (open: boolean) => void }) {
  const m = useContext(Machine);
  const tone = m?.pressure === "Critical" ? "hi" : m?.pressure === "Warning" ? "wn" : "";
  return <Popup className="tb us" at="use macp" onOpen={onOpen}
    title={[m?.name || "This computer", m?.pressure, percent(m?.memory_used)].filter(Boolean).join(". ")}
    label={<span className={"u1 " + tone}>
      <svg className={"rg " + tone} width="28" height="28" aria-hidden="true">
        <circle className="r0" cx="14" cy="14" r="12" />
        {m?.memory_used != null && <circle transform="rotate(-90 14 14)" className="r2" cx="14" cy="14" r="12" pathLength="100" strokeDasharray={m.memory_used + " 100"} />}
        <g transform="translate(5 5) scale(.75)">{chip}</g>
      </svg><b>{percent(m?.memory_used)}</b>
    </span>}>
    {close => m ? <Details m={m} tone={tone} close={close} /> : <a href="#/stats" onClick={close}>Open Stats</a>}
  </Popup>;
}
