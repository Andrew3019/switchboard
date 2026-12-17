import { ReactNode } from "react";
import { Entry, plural, pullHref } from "./api";
import { render } from "./markdown";
import { AgentLink, entryText, pullName } from "./parts";

const clock = (at: number) =>
  new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

function day(at: number, now: number): string {
  const key = (s: number) => new Date(s * 1000).toDateString();
  if (key(at) === key(now)) return "Today";
  if (key(at) === key(now - 86400)) return "Yesterday";
  return new Date(at * 1000).toLocaleDateString([], { weekday: "long", day: "numeric", month: "long", year: "numeric" });
}

function Line({ x, repo, task }: { x: Entry; repo: string; task?: string }) {
  return (
    <>
      <span className="w" title={new Date(x.at * 1000).toLocaleString()}>{clock(x.at)}</span>
      <div className={`x${x.kind === "question" && !x.answer ? " ask" : x.stage ? " stg" : ""}`}>
        {x.named && x.agent && <><AgentLink repo={repo} name={x.agent} at={x.at} task={task} />: </>}
        {entryText(x)} {x.stage && <b>{x.stage}</b>}
        {x.answer && <div className="ans">You answered: {x.answer}</div>}
        {x.more && <div className="more md" dangerouslySetInnerHTML={{ __html: render(x.more).body.innerHTML }} />}
        {x.pr && <a className="q lnk" href={pullHref(repo, x.pr.url)}>{pullName(x.pr)}</a>}
      </div>
    </>
  );
}

/** Entries newest first, by day, with a line where `seen` falls. `whole` says none are left out. */
export function Timeline({ entries, repo, task, now, seen, whole }: {
  entries: Entry[]; repo: string; task?: string; now: number; seen: number | null; whole: boolean;
}) {
  const days = [...new Set(entries.map((x) => day(x.at, now)))];
  const key = (x: Entry) => `${x.id}-${x.kind}-${x.text}-${x.pr?.url}`;
  const mark = seen && (
    <div key="seen" className="seen">You last looked {day(seen, now) === "Today" ? "" : `${day(seen, now)} `}at {clock(seen)}</div>
  );
  const first = seen && entries.find((x) => !x.helper && x.at <= seen);
  return (
    <div className="tl">
      {days.map((d) => {
        const own = entries.filter((x) => !x.helper && day(x.at, now) === d);
        const helpers = entries.filter((x) => x.helper && day(x.at, now) === d);
        return (
          <section key={d} className="tl-day">
            <h4>{d}</h4>
            {own.flatMap((x): ReactNode[] => [x === first && mark, <Line key={key(x)} x={x} repo={repo} task={task} />])}
            {helpers.length > 0 && (
              <details className="helpers">
                <summary className="x">{plural(helpers.length, "helper report")}, folded</summary>
                <div className="tl-day">{helpers.map((x) => <Line key={key(x)} x={x} repo={repo} task={task} />)}</div>
              </details>
            )}
          </section>
        );
      })}
      {!first && whole && mark}
    </div>
  );
}
