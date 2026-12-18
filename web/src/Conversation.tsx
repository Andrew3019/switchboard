import { ReactNode, memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AgentFull, Talk, enc, getJSON } from "./api";
import { render } from "./markdown";
import { Paths, agentHref, clip } from "./parts";

const POLL_MS = 2000;
const NEAR_BOTTOM = 40;

type Page = { file: string | null; entries: Talk[]; start: number | null; end: number };

const VERBS: Record<string, string> = {
  Read: "Read", Edit: "Changed", MultiEdit: "Changed", Write: "Wrote", NotebookEdit: "Changed",
  Bash: "Ran", CommandExecution: "Ran", Grep: "Searched for", Glob: "Looked for",
  WebFetch: "Opened", WebSearch: "Searched the web for", FileChange: "Changed", Skill: "Used the skill",
};
const ABOUT = ["file_path", "notebook_path", "command", "pattern", "url", "query", "skill", "description"];

function stepLine(tool: string, input: Record<string, string>): string {
  const key = ABOUT.find((k) => input[k]);
  const what = key ? (key.endsWith("_path") ? input[key].split("/").slice(-2).join("/") : input[key]) : "";
  return `${VERBS[tool] || tool} ${clip(what.split("\n")[0], 110)}`.trim();
}

function Fold({ line, failed, children }: { line: string; failed?: boolean; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="tool" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary><span className="wrap">{line}</span>{failed && <span className="bad">failed</span>}</summary>
      {open && children}
    </details>
  );
}

const Line = memo(function Line({
  x, result, repo, me, terminal, task,
}: {
  x: Talk;
  result?: Talk;
  repo: string;
  task?: string;
  me: string;
  terminal: (() => void) | null;
}) {
  const html = useMemo(() => (x.kind === "agent" ? render(x.text || "").body.innerHTML : ""), [x]);
  if (x.kind === "agent") return <div className="md" dangerouslySetInnerHTML={{ __html: html }} />;
  if (x.kind === "user") {
    const from = x.from === null ? "You, in the terminal" : x.from === "human" ? null : <a href={agentHref(repo, x.from!, x.at, undefined, task)} className="m lnk">{x.from}</a>;
    return <div className={`me${x.from === "human" || x.from === null ? "" : " not-you"}`}>{from && <span className="q who">{from}</span>}<Paths text={x.text || ""} /></div>;
  }
  if (x.kind === "step") {
    const input = x.input || {};
    const only = Object.keys(input).length === 1;
    return (
      <Fold line={stepLine(x.tool!, input)} failed={result?.failed}>
        {Object.entries(input).map(([k, v]) => (
          <div key={k}>
            {!only && <span className="q">{k.replace(/_/g, " ")}</span>}
            <pre>{v}</pre>
          </div>
        ))}
        <span className="q">What came out</span>
        <pre>{result ? result.text || "(nothing)" : "It has not finished."}</pre>
      </Fold>
    );
  }
  if (x.kind === "note") {
    return x.text ? <Fold line={x.title!}><pre>{x.text}</pre></Fold> : <div className="q">{x.title}</div>;
  }
  return (
    <div className="q">
      {me} saved something this page cannot draw: {x.title}.{" "}
      {terminal && <button className="lk" onClick={terminal}>See the terminal</button>}
    </div>
  );
});

/** What the agent has saved, newest at the bottom, and what you sent that it has not read. */
export function Conversation({
  repo, agent, terminal, task,
}: {
  repo: string;
  agent: AgentFull;
  task?: string;
  terminal: (() => void) | null;
}) {
  const base = `/api/agent/${enc(repo)}/${enc(agent.name)}/conversation?at=${agent.created_at}`;
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const kept = useRef<number | null>(null);
  const now = useRef<Page | null>(null);
  now.current = page;
  const show = useRef(terminal);
  show.current = terminal;
  const open = useMemo(() => (terminal ? () => show.current?.() : null), [!terminal]);

  useEffect(() => {
    let alive = true;
    let busy = false;
    const load = async () => {
      if (busy || document.visibilityState === "hidden") return;
      busy = true;
      try {
        const had = now.current;
        const got = await getJSON<Page>(had?.file ? `${base}&since=${had.end}` : base);
        if (!alive) return;
        setError(null);
        if (!had?.file) setPage(got);
        else if (got.file !== had.file) setPage(await getJSON<Page>(base));
        else if (got.end !== had.end) {
          setPage((was) => was && { ...was, entries: [...was.entries, ...got.entries], end: got.end });
        }
      } catch (e) {
        if (alive) setError((e as Error).message);
      } finally {
        busy = false;
      }
    };
    load();
    const t = setInterval(load, POLL_MS);
    document.addEventListener("visibilitychange", load);
    return () => {
      alive = false;
      clearInterval(t);
      document.removeEventListener("visibilitychange", load);
    };
  }, [base]);

  const entries = page?.entries ?? [];
  const results = useMemo(() => new Map(entries.filter((x) => x.kind === "result").map((x) => [x.step, x])), [entries]);
  const arrived = useMemo(() => new Set(entries.map((x) => x.message)), [entries]);
  const waiting = agent.waiting.filter((m) => !arrived.has(m.id));

  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    if (kept.current !== null) {
      el.scrollTop += el.scrollHeight - kept.current;
      kept.current = null;
    } else if (follow.current) el.scrollTop = el.scrollHeight;
  }, [entries, waiting.length, agent.herdr]);

  async function earlier() {
    setLoading(true);
    try {
      const got = await getJSON<Page>(`${base}&before=${page!.start}`);
      kept.current = box.current!.scrollHeight;
      setPage((was) => was && { ...was, entries: [...got.entries, ...was.entries], start: got.start });
    } catch (e) {
      setError((e as Error).message);
    }
    setLoading(false);
  }

  if (!page) return <div className="cv scr q">{error ? `Cannot read the conversation: ${error}` : "Loading"}</div>;
  return (
    <div
      ref={box}
      className="cv scr"
      data-agent={agent.name}
      tabIndex={0}
      aria-label={`Conversation with ${agent.name}`}
      onScroll={(e) => {
        const el = e.currentTarget;
        follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM;
      }}
    >
      {error && <div className="bad">Cannot read what is new: {error}</div>}
      {!page.file && <div className="q">There is no saved conversation for this agent{agent.closed ? "" : " yet"}.</div>}
      {page.start ? <button className="lk earlier" disabled={loading} onClick={earlier}>Show earlier</button> : null}
      {entries.filter((x) => x.kind !== "result").map((x) => (
        <Line key={x.id} x={x} result={results.get(x.step)} repo={repo} me={agent.name} terminal={open} task={task} />
      ))}
      {waiting.map((m) => (
        <div key={m.id} className="me">
          {m.text}
          <span className="q who">{agent.menu ? <>Waiting. Answer the menu first. {open && <button className="lk" onClick={open}>Open the terminal</button>}</> : "Not read yet"}</span>
        </div>
      ))}
      {agent.herdr === "working" && <div className="q">Working</div>}
    </div>
  );
}
