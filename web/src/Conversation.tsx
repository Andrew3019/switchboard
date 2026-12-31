import { Fragment, ReactNode, memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AgentFull, Talk, enc, getJSON, plural } from "./api";
import { Commenter, Sent, starting } from "./comments";
import { saveQuote } from "./Later";
import { render } from "./markdown";
import { agentHref, clip } from "./parts";

const POLL_MS = 2000;
const NEAR_BOTTOM = 40;
const ABOVE = 16;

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

const RAN = ["Bash", "CommandExecution"];
const CHANGED = ["Edit", "MultiEdit", "Write", "NotebookEdit", "FileChange"];
const SEARCHED = ["Grep", "Glob", "WebSearch"];
const FOLD_FROM = 3;

/** What a run of steps did, such as "Ran 5 commands, read 3 files". */
function runLine(steps: Talk[]): string {
  const of = (tools: string[]) => steps.filter((x) => tools.includes(x.tool!));
  const files = (tools: string[]) => new Set(of(tools).map((x) => x.input?.file_path ?? x.input?.notebook_path ?? x.id)).size;
  const searches = of(SEARCHED).length;
  const others = steps.length - of([...RAN, ...CHANGED, ...SEARCHED, "Read"]).length;
  const said = [
    of(RAN).length && `ran ${plural(of(RAN).length, "command")}`,
    files(["Read"]) && `read ${plural(files(["Read"]), "file")}`,
    files(CHANGED) && `changed ${plural(files(CHANGED), "file")}`,
    searches && `searched ${plural(searches, "time")}`,
    others && `took ${others} other ${others === 1 ? "step" : "steps"}`,
  ].filter(Boolean).join(", ");
  return said.charAt(0).toUpperCase() + said.slice(1);
}

/** The entries in order, with steps that follow each other in one list. */
function inRuns(entries: Talk[]): Talk[][] {
  const runs: Talk[][] = [];
  for (const x of entries) {
    const last = runs[runs.length - 1];
    if (x.kind === "step" && last?.[0].kind === "step") last.push(x);
    else runs.push([x]);
  }
  return runs;
}

const svg = (shape: string) =>
  `<svg class="i" viewBox="0 0 16 16" aria-hidden="true">${shape}</svg>`;
const COPY = svg('<rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/><path d="M10.5 5.5v-2a1 1 0 0 0-1-1h-6a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2"/>');
const COPIED = svg('<path d="m3.5 8.5 3 3 6-7"/>');
const FAILED = svg('<path d="m4 4 8 8M12 4l-8 8"/>');

/** An agent's message, with a button that copies it and one on each block of code in it. */
function Said({ text, entry }: { text: string; entry: string }) {
  const html = useMemo(() => {
    const doc = render(text);
    doc.querySelectorAll("pre").forEach((pre) => {
      const block = doc.createElement("div");
      block.className = "code";
      pre.replaceWith(block);
      const button = doc.createElement("button");
      button.className = "copy";
      button.title = "Copy code";
      button.innerHTML = COPY;
      block.append(pre, button);
    });
    return doc.body.innerHTML;
  }, [text]);
  return (
    <div
      className="said"
      data-on={`your message ${starting(text)}`}
      data-entry={entry}
      onClick={async (e) => {
        const button = (e.target as HTMLElement).closest<HTMLElement>(".copy");
        if (!button) return;
        const code = button.closest(".code")?.querySelector("pre")?.textContent?.replace(/\n$/, "");
        const ok = await navigator.clipboard.writeText(code ?? text).then(() => true, () => false);
        const was = button.dataset.was ??= button.title;
        button.innerHTML = ok ? COPIED : FAILED;
        button.title = ok ? "Copied" : "Not copied";
        setTimeout(() => {
          button.innerHTML = COPY;
          button.title = was;
        }, 1500);
      }}
    >
      <div className="md" dangerouslySetInnerHTML={{ __html: html }} />
      <button className="copy" title="Copy message" dangerouslySetInnerHTML={{ __html: COPY }} />
    </div>
  );
}

function Fold({ line, failed, on, entry, children }: { line: string; failed?: string; on?: string; entry?: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="tool" data-on={on?.replace(/"/g, "'")} data-entry={entry} onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary><span className="wrap">{line}</span>{failed && <span className="bad">{failed}</span>}</summary>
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
  if (x.kind === "agent") return <Said text={x.text || ""} entry={x.id} />;
  if (x.kind === "user") {
    const from = x.from === null ? "You, in the terminal" : x.from === "human" ? null : <a href={agentHref(repo, x.from!, x.at, undefined, task)} className="m lnk">{x.from}</a>;
    const mine = x.from === "human" || x.from === null;
    return (
      <div className={`me${mine ? "" : " not-you"}`} data-on={`${mine ? "my message" : `message from ${x.from}`} ${starting(x.text || "")}`} data-entry={x.id}>
        {from && <span className="q who">{from}</span>}
        <Sent text={x.text || ""} agent={me} />
      </div>
    );
  }
  if (x.kind === "step") {
    const input = x.input || {};
    const only = Object.keys(input).length === 1;
    return (
      <Fold line={stepLine(x.tool!, input)} failed={result?.failed ? "failed" : undefined} on={`your step: ${stepLine(x.tool!, input)}`} entry={result?.id ?? x.id}>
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
    return x.text ? <Fold line={x.title!} on={`the note: ${x.title}`} entry={x.id}><pre>{x.text}</pre></Fold> : <div className="q">{x.title}</div>;
  }
  return (
    <div className="q">
      {me} saved something this page cannot draw: {x.title}.{" "}
      {terminal && <button className="lk" onClick={terminal}>See the terminal</button>}
    </div>
  );
});

function selectedIn(el: HTMLElement): boolean {
  const selection = document.getSelection();
  return Boolean(selection && !selection.isCollapsed && el.contains(selection.anchorNode));
}

/** What the agent has saved, newest at the bottom, and what you sent that it has not read. A new message from the agent is shown from its top, unless text is selected. */
export function Conversation({
  repo, agent, terminal, broken, task, side, session, say = "",
}: {
  repo: string;
  agent: AgentFull;
  /** The entry to open at, in place of the newest. */
  say?: string;
  task?: string;
  terminal: (() => void) | null;
  /** Called when there is no conversation to show. */
  broken?: () => void;
  /** Where to read the side chat of this agent, and the name of its message box. */
  side?: { url: string; id: string };
  /** An earlier conversation of this agent to show in place of the current one. */
  session?: string;
}) {
  const base = side?.url ?? `/api/agent/${enc(repo)}/${enc(agent.name)}/conversation?at=${agent.created_at}${session ? `&session=${enc(session)}` : ""}`;
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [misses, setMisses] = useState(0);
  const [loading, setLoading] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const [root, setRoot] = useState<HTMLDivElement | null>(null);
  useLayoutEffect(() => setRoot(box.current), [!page]);
  const follow = useRef(!say);
  const shown = useRef(false);
  const kept = useRef<number | null>(null);
  const seen = useRef<string | null>(null);
  const sent = useRef(0);
  const atMessage = useRef(false);
  const placed = useRef({ top: 0, height: 0 });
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
        const got = await getJSON<Page>(had?.file ? `${base}&since=${had.end}` : say ? `${base}&around=${say.split(".")[0]}` : base);
        if (!alive) return;
        setError(null);
        if (!had?.file) setPage(got);
        else if (got.file !== had.file) setPage(await getJSON<Page>(base));
        else if (got.end !== had.end) {
          setPage((was) => was && { ...was, entries: [...was.entries, ...got.entries], end: got.end });
        }
      } catch (e) {
        if (alive) {
          setError((e as Error).message);
          setMisses((n) => n + 1);
        }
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

  const cannot = page ? !page.file : misses > 1;
  useEffect(() => {
    if (cannot) broken?.();
  }, [cannot, !broken]);

  const entries = page?.entries ?? [];
  const results = useMemo(() => new Map(entries.filter((x) => x.kind === "result").map((x) => [x.step, x])), [entries]);
  const arrived = useMemo(() => new Set(entries.map((x) => x.message)), [entries]);
  const waiting = agent.waiting.filter((m) => !arrived.has(m.id));

  const place = (el: HTMLElement) => {
    el.style.overflowAnchor = "none";
    const message = atMessage.current && [...el.querySelectorAll(".said")].pop();
    el.scrollTop = message ? el.scrollTop + message.getBoundingClientRect().top - el.getBoundingClientRect().top - ABOVE : el.scrollHeight;
    placed.current = { top: el.scrollTop, height: el.scrollHeight };
  };
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const sized = new ResizeObserver(() => follow.current && place(el));
    sized.observe(el);
    return () => sized.disconnect();
  }, [!page]);

  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    const from = seen.current === null ? entries.length : seen.current === "" ? 0 : entries.findIndex((x) => x.id === seen.current) + 1;
    const fresh = seen.current && !from ? [] : entries.slice(from);
    const latest = fresh.filter((x) => x.kind === "agent" || (x.kind === "user" && (x.from === "human" || x.from === null))).pop();
    if (latest) atMessage.current = latest.kind === "agent";
    else if ((seen.current && !from) || waiting.length > sent.current) atMessage.current = false;
    seen.current = entries[entries.length - 1]?.id ?? "";
    sent.current = waiting.length;
    const target = say && !shown.current && el.querySelector(".found-here");
    if (target) {
      shown.current = true;
      el.scrollTop += target.getBoundingClientRect().top - el.getBoundingClientRect().top - el.clientHeight / 3;
    } else if (kept.current !== null) {
      el.scrollTop += el.scrollHeight - kept.current;
      kept.current = null;
    } else if (follow.current && selectedIn(el)) placed.current.height = el.scrollHeight;
    else if (follow.current) place(el);
  }, [entries, waiting.length, agent.herdr, error]);

  const line = (x: Talk) => x.id === say
    ? <div key={x.id} className="found-here"><Line x={x} repo={repo} me={agent.name} terminal={open} task={task} /></div>
    : <Line key={x.id} x={x} result={results.get(x.step)} repo={repo} me={agent.name} terminal={open} task={task} />;
  const runs = useMemo(() => inRuns(entries.filter((x) => x.kind !== "result")), [entries]);
  const stillFollows = (clicked: boolean) => {
    const el = box.current;
    if (!el) return;
    if (follow.current && el.scrollTop === placed.current.top && !(clicked && el.scrollHeight !== placed.current.height)) return;
    atMessage.current = false;
    follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM;
    el.style.overflowAnchor = follow.current ? "none" : "";
  };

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
      aria-label={side ? "Side chat messages" : `Conversation with ${agent.name}`}
      onScroll={() => stillFollows(false)}
      onClick={() => requestAnimationFrame(() => stillFollows(true))}
    >
      {error && <div className="bad">Cannot read what is new: {error}</div>}
      {!page.file && !side && <div className="q">There is no saved conversation for this agent{agent.closed ? "" : " yet"}.</div>}
      {page.start ? <button className="lk earlier" disabled={loading} onClick={earlier}>Show earlier</button> : null}
      {runs.map((run, i) => {
        if (run.length < FOLD_FROM) return <Fragment key={run[0].id}>{run.map(line)}</Fragment>;
        const last = run[run.length - 1];
        const going = (agent.herdr === "working" || agent.menu) && i === runs.length - 1 && !results.has(last.step);
        const over = going ? run.slice(0, -1) : run;
        const failed = over.filter((x) => results.get(x.step)?.failed).length;
        return (
          <Fragment key={run[0].id}>
            <Fold line={runLine(over)} failed={failed ? `${failed} failed` : undefined}><div className="run">{over.map(line)}</div></Fold>
            {going && line(last)}
          </Fragment>
        );
      })}
      {waiting.map((m) => (
        <div key={m.id} className="me" data-on={`my message ${starting(m.text)}`}>
          <Sent text={m.text} agent={agent.name} />
          <span className="q who">{agent.menu ? <>Waiting. Answer the menu first. {open && <button className="lk" onClick={open}>Open the terminal</button>}</> : "Not read yet"}</span>
        </div>
      ))}
      {agent.herdr === "working" && <div className="q">Working</div>}
      <Commenter
        id={side?.id ?? `${repo} ${agent.name}`}
        agent={agent.name}
        root={root}
        find={(range) => {
          const on = range.startContainer.parentElement!.closest<HTMLElement>("[data-on]")?.dataset.on;
          return on ? { on } : null;
        }}
        later={side?.id === "" ? undefined : ({ range, quote, source, why }) => saveQuote(repo, {
          agent: agent.name, at: agent.created_at, quote, why, on: "on" in source ? source.on : "",
          entry: range.endContainer.parentElement!.closest<HTMLElement>("[data-entry]")?.dataset.entry ?? null,
          session: session ?? null, side: Boolean(side),
        })}
      />
    </div>
  );
}
