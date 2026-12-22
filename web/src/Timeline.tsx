import { CSSProperties, ReactNode, useLayoutEffect, useRef, useState } from "react";
import { BranchBox, Row, TimelineItem, pullHref } from "./api";
import { render } from "./markdown";
import { AgentLink, Paths, pullName } from "./parts";

const clock = (at: number) =>
  new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

function day(at: number, now: number): string {
  const key = (s: number) => new Date(s * 1000).toDateString();
  if (key(at) === key(now)) return "Today";
  if (key(at) === key(now - 86400)) return "Yesterday";
  return new Date(at * 1000).toLocaleDateString([], { weekday: "long", day: "numeric", month: "long", year: "numeric" });
}

const time = (at: number, now: number) => (day(at, now) === "Today" ? clock(at) : `${new Date(at * 1000).toLocaleDateString([], { day: "numeric", month: "short" })}, ${clock(at)}`);

const colour = (stage: Row["stage"]) => (stage ? `var(--at-${stage.toLowerCase().replace(" ", "-")})` : "var(--ink3)");

/** Text held to two lines, with a button for the rest when there is more. `end` shows either way. */
function Clamp({ children, end }: { children: ReactNode; end?: ReactNode }) {
  const box = useRef<HTMLDivElement>(null);
  const [long, setLong] = useState(false);
  const [open, setOpen] = useState(false);
  useLayoutEffect(() => {
    const el = box.current!;
    const see = new ResizeObserver(() => { if (!open) setLong(el.scrollHeight > el.clientHeight + 1); });
    see.observe(el);
    return () => see.disconnect();
  }, [open]);
  return (
    <>
      <div ref={box} className={open ? undefined : "two"}>{children}{end}</div>
      {long && <button className="lk" aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "Show less" : "Show all"}</button>}
      {long && !open && end}
    </>
  );
}

function said(x: Row, by: ReactNode): ReactNode {
  if (x.kind === "made") return <><b>Branch created</b> <span className="m">{x.text}</span></>;
  if (x.kind === "created") return <><b>Task created</b>{x.text && ` · ${x.text}`}</>;
  return (
    <>
      {x.now && <b style={{ color: colour(x.stage) }}>{x.stage}</b>}
      {x.now && x.model && ` (${x.model})`}
      {x.now && (x.text || by) && " · "}
      {by}
      {x.kind === "question" && <b>Asked you: </b>}
      {x.kind === "asked" && <b>You asked: </b>}
      {x.text && <Paths text={x.text} />}
    </>
  );
}

function Line({ x, repo, task, last }: { x: Row; repo: string; task?: string; last: boolean }) {
  const full = x.now || x.kind === "made" || x.kind === "created";
  const by = x.agent === "human" ? "you" : x.agent;
  return (
    <div className="tl-row">
      <span className="w" title={new Date(x.at * 1000).toLocaleString()}>{clock(x.at)}</span>
      <div data-agent={x.agent && x.agent !== "human" ? x.agent : undefined} className={`x${x.state === "waiting" ? " ask" : full ? " full" : ""}${x.helper ? " help" : ""}${last ? " end" : ""}`} style={{ "--c": colour(x.stage) } as CSSProperties}>
        <Clamp end={x.state && x.state !== "waiting" && <span className="q"> {x.state === "answered" ? "Answered" : "Withdrawn"}</span>}>
          {said(x, x.agent && <><AgentLink repo={repo} name={x.agent} at={x.at} task={task} />{x.text && ": "}</>)}
        </Clamp>
        {x.kind === "created" && <div className="q"><Clamp>{by && `By ${by}, `}{new Date(x.at * 1000).toLocaleDateString([], { day: "numeric", month: "short" })}.{x.more && ` "${x.more}"`}</Clamp></div>}
        {x.kind !== "created" && x.more && <div className="more"><Clamp><div className="md" dangerouslySetInnerHTML={{ __html: render(x.more).body.innerHTML }} /></Clamp></div>}
        {x.pr && <a className="q lnk" href={pullHref(repo, x.pr.url)}>{pullName(x.pr)}</a>}
      </div>
    </div>
  );
}

type Shared = { repo: string; task?: string; now: number; mark?: ReactNode; seen: number | null };

const rowKey = (x: Row) => `${x.id}-${x.kind}-${x.text}`;

/** Entries newest first, by day, with `mark` between what came after `seen` and what came before. */
function Rows({ rows, seen, mark, ...rest }: Shared & { rows: Row[] }) {
  const fresh = rows.filter((x) => seen !== null && x.at > seen).length;
  return (
    <>
      {rows.map((x, n) => (
        <div key={rowKey(x)}>
          {n > 0 && n === fresh && mark}
          {(n === 0 || day(x.at, rest.now) !== day(rows[n - 1].at, rest.now)) && <h4>{day(x.at, rest.now)}</h4>}
          <Line x={x} last={n === rows.length - 1} repo={rest.repo} task={rest.task} />
        </div>
      ))}
      {fresh > 0 && fresh === rows.length && mark}
    </>
  );
}

function Branch({ box, ...rest }: Shared & { box: BranchBox }) {
  const { pr } = box;
  const merged = pr?.state === "merged" && box.stage === "Done";
  const [open, setOpen] = useState<boolean | null>(null);
  const when = pr && pr.state !== "open" && pr.ended_at
    ? `${pr.state === "merged" ? "merged" : "closed"} ${time(pr.ended_at, rest.now)}`
    : `${box.made ? "branch created" : "first entry"} ${time(box.at, rest.now)}`;
  return (
    <section className="tl-box">
      <button className="tl-head" aria-expanded={open ?? !merged} onClick={() => setOpen(!(open ?? !merged))}>
        <span className="tw" aria-hidden="true">{open ?? !merged ? "▾" : "▸"}</span>
        <span><b>{box.title}</b><span className="q">{pr ? `Pull request ${pr.number}` : "No pull request"} · {when}</span></span>
        <b style={{ color: colour(box.stage) }}>{box.stage ?? (pr?.state === "closed" ? "Closed, not merged" : "")}</b>
      </button>
      {(open ?? !merged) && <div className="tl-in"><Rows rows={box.rows} {...rest} /></div>}
    </section>
  );
}

/** A task's branches and what belongs to none, newest first, with `older` above how the task began. */
export function Timeline({ items, repo, task, now, seen, older }: {
  items: TimelineItem[]; repo: string; task?: string; now: number; seen: number | null; older?: ReactNode;
}) {
  const mark = seen && (
    <div className="seen">You last looked {day(seen, now) === "Today" ? "" : `${day(seen, now)} `}at {clock(seen)}</div>
  );
  const shared = { repo, task, now, seen, mark };
  const created = items.find((x): x is Row => x.kind === "created");
  const groups: (BranchBox | Row[])[] = [];
  for (const x of items) {
    const last = groups[groups.length - 1];
    if (x.kind === "branch") groups.push(x);
    else if (x.kind !== "created") Array.isArray(last) ? last.push(x) : groups.push([x]);
  }
  const fresh = items.some((x) => (x.kind === "branch" ? x.rows : [x]).some((r) => seen !== null && r.at > seen));
  return (
    <div className="tl">
      {!fresh && mark}
      {groups.map((x) => Array.isArray(x)
        ? <div key={rowKey(x[0])} className="tl-loose"><Rows rows={x} {...shared} /></div>
        : <Branch key={`${x.kind}-${x.branch}`} box={x} {...shared} />)}
      {older}
      {created && <div className="tl-loose"><Line x={created} last repo={repo} task={task} /></div>}
    </div>
  );
}
