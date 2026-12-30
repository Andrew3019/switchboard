import { useState } from "react";
import { AgentFull, HandoffLine, LinePick, Refresh, enc, plural, post, thousands } from "./api";
import { CloseEffects, Preview } from "./Agent";
import { useStored } from "./hooks";
import { Grow, Paths } from "./parts";

type Do = "start" | "send" | "fresh" | "again" | "check" | "resend" | "cancel";
type Picked = { own: string; pick: LinePick; text?: string; shown?: Preview };

/** One button of the refresh at a time, and what went wrong with the last one. */
function useRefresh(url: string, after: () => void) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function go(what: Do, picks?: object) {
    setBusy(true);
    const r = await post(`${url}/refresh`, { do: what, picks });
    await after();
    setBusy(false);
    setError(r.ok ? null : (r.error || "That did not work.").replace(/^sb: /, ""));
    return r.ok;
  }
  return { busy, error, go };
}

/** How full the agent's conversation is, the refresh button, and the way to its earlier conversations. */
export function ContextLine({ url, agent, live, past, setPast, after }: {
  url: string; agent: AgentFull; live: boolean; past: string | null; setPast: (id: string | null) => void; after: () => void;
}) {
  const { busy, error, go } = useRefresh(url, after);
  const c = agent.context;
  const going = agent.refresh && agent.refresh.state !== "failed";
  const at = agent.earlier.findIndex((x) => x.id === past);
  const before = at < 0 ? agent.earlier[agent.earlier.length - 1] : agent.earlier[at - 1];
  const button = live && agent.can_refresh && !going;
  if (!c && !button && !agent.earlier.length) return null;
  const warn = c?.warn && !going;
  return (
    <div className={`fill${warn ? " full" : ""}`}>
      {warn && <b>Context is filling up</b>}
      {c && <span className="mtr" aria-hidden="true"><i style={{ width: `${Math.min(100, (c.tokens / c.limit) * 100)}%` }} /></span>}
      {c && (
        <span className="q" title={c.estimate ? "It was started before the limit was set, so the limit is an estimate" : undefined}>
          {thousands(c.tokens)} of {c.estimate && "about "}{thousands(c.limit)} tokens. Compacted {plural(c.compactions, "time")}.
        </span>
      )}
      <span className="sp" />
      {past && <button className="lk" onClick={() => setPast(null)}>Back to the current conversation</button>}
      {before && <button className="lk" onClick={() => setPast(before.id)}>Earlier conversation</button>}
      {button && <button className={warn ? "b y" : "tb"} disabled={busy} onClick={() => go("start")}>Refresh context</button>}
      {error && <p className="bad small" role="alert">{error}</p>}
    </div>
  );
}

const SAYS: Record<Refresh["state"], string> = {
  writing: "The agent is writing its handoff. You check it before anything is emptied.",
  review: "Check what the fresh conversation will be told.",
  swapping: "Starting it fresh.",
  waiting: "It has a fresh context and waits for your reply. Messages from others are held until then.",
  unconfirmed: "Its fresh start is not confirmed. Messages to it are held.",
  failed: "The refresh stopped.",
};

/** The refresh of an agent's context, from asking for the handoff to the first reply. */
export function RefreshPanel({ url, repo, agent, refresh: r, after }: {
  url: string; repo: string; agent: AgentFull; refresh: Refresh; after: () => void;
}) {
  const { busy, error, go } = useRefresh(url, after);
  const [picked, setPicked] = useStored<Record<string, Picked>>(`sb:refresh:${repo}:${agent.name}:${agent.created_at}`, {});
  const mine = (x: HandoffLine): Picked | null => (picked[x.id]?.own === x.own ? picked[x.id] : x.pick && { own: x.own, pick: x.pick });
  const set = (x: HandoffLine, next: Omit<Picked, "own">) => setPicked((was) => ({ ...was, [x.id]: { ...next, own: x.own } }));
  const picks = r.lines.map(mine);
  const count = (pick: LinePick) => picks.filter((p) => p?.pick === pick).length;
  const sending = count("change") + count("close") > 0;
  const undone = r.lines.some((_, i) => !picks[i] || (picks[i]!.pick === "change" && !picks[i]!.text?.trim()) || (picks[i]!.pick === "close" && !picks[i]!.shown));
  const off = busy || undone || r.closing.length > 0 || (!sending && r.blockers.length > 0);
  const submit = async () => {
    const lines = Object.fromEntries(r.lines.map((x, i) => [x.id, { pick: picks[i]!.pick, text: picks[i]!.text, shown: picks[i]!.shown }]));
    if (await go(sending ? "send" : "fresh", { round: r.round, lines })) setPicked({});
  };
  const added = r.lines.filter((x) => x.kind === "fact" || x.kind === "question");
  const told = added.filter((x) => mine(x)?.pick !== "no").map(called).join(", ");
  const sections = [...new Set(r.lines.filter((x) => !added.includes(x)).map((x) => x.section))];
  const row = (x: HandoffLine) => <Row key={x.id} x={x} repo={repo} agent={agent.name} now={mine(x)} set={(next) => set(x, next)} />;
  const cancel = <button className="b" disabled={busy} onClick={() => go("cancel").then((ok) => ok && setPicked({}))}>Cancel</button>;
  const says = r.preparing ? "Collecting what you told it." : r.closing.length ? `Closing ${r.closing.join(", ")}${r.stopped ? " stopped half way" : ""}.` : r.stopped ? "It ended its turn without handing in its handoff." : SAYS[r.state];
  return (
    <section className="rf" aria-label="Refresh context">
      <p><b>{says}</b></p>
      {r.outdated && (
        <p className="bad">
          Out of date: the agent did something after it handed this in.{" "}
          <button className="lk" disabled={busy} onClick={() => go("again")}>Ask it to update</button>
        </p>
      )}
      {r.error && <p className="bad">{r.error}</p>}
      {r.state === "review" && (
        <div className="scr">
          {sections.map((s) => (
            <div key={s}>
              <h4>{s}</h4>
              {r.lines.filter((x) => x.section === s).map(row)}
            </div>
          ))}
          {added.length > 0 && (
            <details className="tool" open={added.some((x) => x.mark) || undefined}>
              <summary>{told ? `Switchboard also tells it ${told}` : "Switchboard adds nothing"}</summary>
              {added.map(row)}
            </details>
          )}
          {r.removed.length > 0 && (
            <div>
              <h4>Taken out by the agent</h4>
              {r.removed.map((x) => <div key={x.text} className="ln no"><span>{x.text}</span>{x.pick === "no" && <span className="q">You picked No</span>}</div>)}
            </div>
          )}
        </div>
      )}
      {r.state === "review" && !sending && r.blockers.map((b) => <p key={b} className="bad small">Start is off. {b}</p>)}
      {r.state === "unconfirmed" && r.cleared && r.resume && <p className="small">Its conversation is empty. To go back to the old one, type <span className="m">{r.resume}</span> in its terminal.</p>}
      {error && <p className="bad small" role="alert">{error}</p>}
      {!["swapping", "waiting", "failed"].includes(r.state) && (
        <div className="bs">
          {r.state === "review" && <button className="b p" disabled={off} onClick={submit}>{sending ? "Send to the agent" : "Start fresh"}</button>}
          {r.stopped && <button className="b p" disabled={busy} onClick={() => go("again")}>{r.closing.length ? "Try again" : "Ask again"}</button>}
          {r.state === "unconfirmed" && <button className="b p" disabled={busy} onClick={() => go(r.cleared ? "resend" : "check")}>{r.cleared ? "Send again" : "Check again"}</button>}
          {cancel}
          {r.state === "review" && (
            <span className="q">
              {count("yes") + count("change")} of {plural(r.lines.length, "line")} will be passed on.
              {count("change") > 0 && ` ${count("change")} to rewrite.`}{count("close") > 0 && ` ${count("close")} to close.`}
            </span>
          )}
        </div>
      )}
    </section>
  );
}

const CALLED: Record<string, string> = { task: "its task", words: "your first words", mail: "who wrote to it", preset: "preset", question: "question", pr: "pull request" };
const called = (x: HandoffLine) => {
  const [kind, ...rest] = x.id.split(":");
  return [CALLED[kind], ...rest].join(" ");
};

const LABELS: Record<LinePick, string> = { yes: "Yes", change: "Change", no: "No", close: "No and close" };
const CHOICES: Record<HandoffLine["kind"], LinePick[]> = {
  item: ["yes", "change", "no"], fact: ["yes", "change", "no"], question: ["yes", "change"], child: ["yes", "change", "no", "close"],
};

function Row({ x, repo, agent, now, set }: { x: HandoffLine; repo: string; agent: string; now: Picked | null; set: (next: Omit<Picked, "own">) => void }) {
  const [error, setError] = useState<string | null>(null);
  async function pick(to: LinePick) {
    setError(null);
    if (to !== "close") return set({ pick: to, text: now?.text ?? (to === "change" ? x.own : undefined) });
    const r = await post(`/api/agent/${enc(repo)}/${enc(x.id.slice("child:".length))}/preview`);
    const shown = r.result as Preview | undefined;
    if (!r.ok) return setError(r.error || "The check failed.");
    if (!shown!.closes) return setError(`It cannot be closed: ${shown!.still.join("; ")}`);
    set({ pick: "close", shown });
  }
  const dropped = now?.pick === "no" || now?.pick === "close";
  return (
    <div className={`ln${dropped ? " no" : ""}`}>
      <div>
        {(now?.pick !== "change" || x.kind === "child") && <span className="t"><Paths text={x.text} agent={agent} /></span>}
        {now?.pick === "change" && <Grow aria-label={`What this line should say: ${x.text}`} value={now.text ?? ""} onChange={(e) => set({ pick: "change", text: e.target.value })} />}
        {x.mark && <span className="q">{x.mark === "new" ? "New" : `Changed. It said: ${x.was}`}</span>}
        {x.asked && <span className="q">You wrote: {x.asked}</span>}
        {x.refused && <p className="bad small">It was not closed. {x.refused}</p>}
        {error && <p className="bad small" role="alert">{error}</p>}
        {now?.pick === "close" && now.shown && <CloseEffects p={now.shown} />}
      </div>
      <span className="seg" role="group" aria-label={`Pass on: ${x.text}`}>
        {CHOICES[x.kind].map((p) => <button key={p} aria-pressed={now?.pick === p} onClick={() => pick(p)}>{LABELS[p]}</button>)}
      </span>
    </div>
  );
}
