import { ReactNode } from "react";
import { Entry, plural } from "./api";
import { AgentLink, PullLink, StageTag, entryText } from "./parts";

const clock = (at: number) =>
  new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

function day(at: number, now: number): string {
  const key = (s: number) => new Date(s * 1000).toDateString();
  if (key(at) === key(now)) return "Today";
  if (key(at) === key(now - 86400)) return "Yesterday";
  return new Date(at * 1000).toLocaleDateString([], { weekday: "long", day: "numeric", month: "long", year: "numeric" });
}

function EntryLine({ x, repo }: { x: Entry; repo: string }) {
  return (
    <div className="entry">
      <span className="small muted" title={new Date(x.at * 1000).toLocaleString()}>{clock(x.at)}</span>
      <div className="wrap">
        {x.named && x.agent && <><AgentLink repo={repo} name={x.agent} at={x.at} />: </>}
        {x.kind === "asked" ? <span className="said">{entryText(x)}</span> : entryText(x)} <StageTag stage={x.stage} />
        {x.pr && <span className="small"> <PullLink repo={repo} pr={x.pr} /></span>}
        {x.answer && <div className="muted">You answered: {x.answer}</div>}
        {x.more && <div className="more muted">{x.more}</div>}
      </div>
    </div>
  );
}

/** Entries newest first, by day, with a line where `seen` falls. `whole` says none are left out. */
export function Timeline({
  entries, repo, now, seen, whole,
}: {
  entries: Entry[];
  repo: string;
  now: number;
  seen: number | null;
  whole: boolean;
}) {
  const days = [...new Set(entries.map((x) => day(x.at, now)))];
  const key = (x: Entry) => `${x.id}-${x.kind}-${x.text}-${x.pr?.url}`;
  const mark = seen && (
    <div key="seen" className="seen">
      You last looked {day(seen, now) === "Today" ? "" : `${day(seen, now)} `}at {clock(seen)}
    </div>
  );
  const first = seen && entries.find((x) => !x.helper && x.at <= seen);
  return (
    <>
      {days.map((d) => {
        const own = entries.filter((x) => !x.helper && day(x.at, now) === d);
        const helpers = entries.filter((x) => x.helper && day(x.at, now) === d);
        return (
          <section key={d} className="day">
            <h3 className="lbl">{d}</h3>
            {own.flatMap((x): ReactNode[] => [x === first && mark, <EntryLine key={key(x)} x={x} repo={repo} />])}
            {helpers.length > 0 && (
              <details className="helpers">
                <summary>{plural(helpers.length, "helper report")}</summary>
                {helpers.map((x) => <EntryLine key={key(x)} x={x} repo={repo} />)}
              </details>
            )}
          </section>
        );
      })}
      {!first && whole && mark}
    </>
  );
}
