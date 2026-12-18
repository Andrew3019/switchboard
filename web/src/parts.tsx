import { TextareaHTMLAttributes, RefObject, useLayoutEffect, useRef } from "react";
import { Entry, Link as QLink, PRName, TaskPR, ago, enc, safeUrl } from "./api";
import { Icon } from "./marks";
import { findPaths, pathHref } from "./markdown";

export const setWhen = (now: number, at: number | null | undefined, assumed: boolean | undefined) =>
  at && !assumed ? `set ${ago(now, at)}` : null;

export const entryText = (x: Entry) =>
  `${x.kind === "question" ? "Asked you: " : x.kind === "asked" ? "You asked: " : ""}${x.text || "Stage changed"}`;

export const clip = (text: string, max: number) => (text.length > max ? `${text.slice(0, max).trimEnd()}...` : text);

export const pullName = (p: PRName) => p.title || `Pull request ${p.number}`;

/** `at` is any time the agent was alive: names are used again. `task` saves the page from looking it up. */
export const agentHref = (repo: string, name: string, at?: number | null, show?: "terminal", task?: string, pr?: string | null) =>
  `#/agent?repo=${enc(repo)}&name=${enc(name)}${at ? `&at=${at}` : ""}${show ? `&show=${show}` : ""}${task ? `&task=${enc(task)}` : ""}${pr ? `&pr=${enc(pr)}` : ""}`;

export const terminalHref = (t: { id: string; repo: string | null }, task?: string, pr?: string | null) =>
  `#/terminal?repo=${enc(t.repo || "")}&id=${enc(t.id)}${task ? `&task=${enc(task)}` : ""}${pr ? `&pr=${enc(pr)}` : ""}`;

export function AgentLink({ repo, name, at, task }: { repo: string; name: string; at?: number | null; task?: string }) {
  return <a href={agentHref(repo, name, at, undefined, task)} className="m lnk">{name}</a>;
}

export const Outside = ({ href, className, label, children }: {
  href: string; className?: string; label?: string; children?: React.ReactNode;
}) => (
  <a href={safeUrl(href) || "#"} target="_blank" rel="noopener noreferrer" className={className} aria-label={label}>
    {children}<Icon name="out" />
  </a>
);

export function NotThere({ what }: { what: string }) {
  return (
    <section className="card quiet">
      <h3>{what}</h3>
      <p>Pick a task on the left.</p>
    </section>
  );
}

export const readerHref = (repo: string, path: string, back: string, agent?: string | null, line?: number | null) =>
  `#/read?repo=${enc(repo)}&path=${enc(path)}&back=${enc(back)}${agent ? `&agent=${enc(agent)}` : ""}${line ? `&line=${line}` : ""}`;

/** Plain text with every file path in it made a link to the file pop-up. */
export function Paths({ text, agent }: { text: string; agent?: string }) {
  const out: React.ReactNode[] = [];
  let from = 0;
  for (const [start, end, path, line] of findPaths(text)) {
    out.push(text.slice(from, start), <a key={start} href={pathHref(path, line)} data-path={path} data-line={line ?? undefined} data-agent={agent}>{text.slice(start, end)}</a>);
    from = end;
  }
  out.push(text.slice(from));
  return <>{out}</>;
}

/** A link from an agent, opened where it can be read. `back` is the address under the window. */
export function LinkItem({ link, repo, back, className }: { link: QLink; repo: string; back: string; className?: string }) {
  if (link.kind === "file") {
    const short = link.target.split("/").slice(-2).join("/");
    return <a href={readerHref(repo, link.target, back)} className={className} title={link.target}>{link.title || short}</a>;
  }
  return safeUrl(link.target)
    ? <Outside href={link.target} className={className}>{link.title || link.target} </Outside>
    : <span className="m wrap">{link.target}</span>;
}

/** A text box that grows with what is typed, up to eight lines. Command or Control and Enter sends. */
export function Grow({ box, send, ...rest }: TextareaHTMLAttributes<HTMLTextAreaElement> & { box?: RefObject<HTMLTextAreaElement>; send?: () => void }) {
  const own = useRef<HTMLTextAreaElement>(null);
  const ref = box ?? own;
  useLayoutEffect(() => {
    const el = ref.current!;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + 2}px`;
  }, [rest.value]);
  return (
    <textarea
      ref={ref}
      rows={2}
      className="grow"
      {...rest}
      onKeyDown={(e) => {
        if (!send || e.key !== "Enter" || !(e.metaKey || e.ctrlKey)) return;
        e.preventDefault();
        if (!e.repeat) send();
      }}
    />
  );
}

export const typed = (x: { by: string | null }) => (x.by ? `${x.by} wrote` : "You typed");

const ORDER = ["Clarifying", "Investigating", "Building", "In review", "Merge ready", "Merging", "Done"];

/** Furthest behind first, then merged and closed ones. */
export function inOrder(prs: TaskPR[]): TaskPR[] {
  const rank = (p: TaskPR) => (p.state !== "open" ? 10 : p.stage ? ORDER.indexOf(p.stage) : 9);
  return [...prs].sort((a, b) => rank(a) - rank(b) || (b.ended_at ?? 0) - (a.ended_at ?? 0));
}

