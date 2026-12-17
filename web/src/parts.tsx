import { Entry, Link as QLink, PRName, Stage, ago, enc, pullHref, safeUrl, taskHref, taskName } from "./api";

export const ACTIVITY = {
  "needs you": { text: "Needs you", color: "var(--amber)" },
  working: { text: "Working", color: "var(--green)" },
  stuck: { text: "Stuck", color: "var(--red)" },
  idle: { text: "Idle", color: "var(--grey)" },
  finished: { text: "Finished", color: "var(--grey)" },
};

export function ActivityPill({ activity, asking }: { activity: keyof typeof ACTIVITY; asking: number }) {
  if (activity === "needs you") return <span className="pill amber">Needs you {asking}</span>;
  return <span className="pill" style={{ color: ACTIVITY[activity].color }}>{ACTIVITY[activity].text}</span>;
}

export function StageTag({ stage }: { stage: Stage | null | undefined }) {
  return stage ? <span className={`stage ${stage.toLowerCase().replace(" ", "-")}`}>{stage}</span> : null;
}

export const setWhen = (now: number, at: number | null | undefined, assumed: boolean | undefined) =>
  assumed ? "stage assumed" : at ? `set ${ago(now, at)}` : null;

export const entryText = (x: Entry) =>
  `${x.kind === "question" ? "Asked you: " : x.kind === "asked" ? "You asked: " : ""}${x.text || "Stage changed"}`;

export const clip = (text: string, max: number) => (text.length > max ? `${text.slice(0, max).trimEnd()}...` : text);

/** `at` is any time the agent was alive: names are used again. `task` saves the page from looking it up. */
export const agentHref = (repo: string, name: string, at?: number | null, show?: "terminal", task?: string) =>
  `#/agent?repo=${enc(repo)}&name=${enc(name)}${at ? `&at=${at}` : ""}${show ? `&show=${show}` : ""}${task ? `&task=${enc(task)}` : ""}`;

export function AgentLink({ repo, name, at }: { repo: string; name: string; at?: number | null }) {
  return <a href={agentHref(repo, name, at)} className="mono">{name}</a>;
}

export function TaskLink({ repo, task }: { repo: string; task: { id: string; title: string | null } }) {
  return <a href={taskHref(repo, task.id)} className="strong">{taskName(task)}</a>;
}

export function PullLink({ repo, pr }: { repo: string; pr: PRName }) {
  return (
    <span className="wrap">
      <a href={pullHref(repo, pr.url)} className="strong">{pr.title || `Pull request ${pr.number}`}</a>{" "}
      <a href={safeUrl(pr.url) || "#"} target="_blank" rel="noopener noreferrer" className="small">GitHub</a>
    </span>
  );
}

export function NotThere({ what }: { what: string }) {
  return (
    <main className="empty">
      <h2>{what}</h2>
      <a href="#/activity">Go to Activity</a>
    </main>
  );
}

export function readerHref(repo: string, path: string, back: string): string {
  return `#/read?repo=${enc(repo)}&path=${enc(path)}&back=${enc(back)}`;
}

export function LinkItem({ link, repo, back }: { link: QLink; repo: string; back: string }) {
  if (link.kind === "file") {
    const short = link.target.split("/").slice(-2).join("/");
    if (!link.target.toLowerCase().endsWith(".md")) {
      return (
        <span>
          {link.title} <span className="mono small wrap">{link.target}</span>
        </span>
      );
    }
    return (
      <a href={readerHref(repo, link.target, back)} className="file-link">
        {link.title || short} {link.title && <span className="mono small muted">{short}</span>}
      </a>
    );
  }
  const href = safeUrl(link.target);
  if (!href) return <span className="mono small">{link.target}</span>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {link.title || href}
    </a>
  );
}
