import { useEffect, useState } from "react";
import { State, plural, post } from "./api";
import { useStored } from "./hooks";
import { Glyph } from "./marks";
import { Dialog } from "./Window";

const SAID = { lost: "", waiting: "Waiting", "coming back": "Coming back", back: "Back", failed: "Not back" };

function Stopped({ onClose }: { onClose: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <Dialog
      title="herdr has stopped"
      onClose={onClose}
      foot={
        <>
          <button
            className="b p"
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              const r = await post("/api/herdr/-/-/start");
              setError(r.error || null);
              setTimeout(() => setBusy(false), 10000);
            }}
          >
            {busy ? "Starting" : "Start herdr"}
          </button>
          <button className="b" onClick={onClose}>Not now</button>
        </>
      }
    >
      <p>It runs the agents and terminals. You can still read everything, and nothing starts by itself.</p>
      {error && <p className="bad" role="alert">{error}</p>}
    </Dialog>
  );
}

function BringBack({ state, onClose }: { state: State; onClose: () => void }) {
  const { agents } = state.herdr;
  const repos = [...new Set(agents.map((a) => a.repo))];
  const name = (id: string) => state.repos.find((r) => r.id === id)?.name || id;
  const going = agents.some((a) => a.state === "waiting" || a.state === "coming back");
  const lost = agents.some((a) => a.state === "lost");
  const asked = agents.some((a) => a.state !== "lost");
  const title = !agents.length ? "herdr was restarted" : asked ? "Bringing agents back" : "Bring your agents back?";
  return (
    <Dialog
      title={title}
      onClose={onClose}
      foot={
        <>
          {lost && <button className="b p" disabled={going} onClick={() => post("/api/herdr/-/-/bring-back")}>Bring them back</button>}
          <button className={`b${lost ? "" : " p"}`} disabled={going} onClick={onClose}>{lost ? "Not now" : going ? "Working" : "Done"}</button>
        </>
      }
    >
      {!asked && agents.length > 0 && (
        <>
          <p>herdr is running again. {plural(agents.length, "agent")} {agents.length === 1 ? "was" : "were"} open.</p>
          <ul className="what">{repos.map((r) => <li key={r}>{name(r)}: {agents.filter((a) => a.repo === r).length}</li>)}</ul>
        </>
      )}
      {asked && agents.map((a) => (
        <div key={`${a.repo} ${a.name}`} className="agr still">
          <Glyph mark={a.state === "failed" ? "stuck" : a.state === "back" ? "working" : "idle"} />
          <span className="m el">{a.name}</span>
          <span className="sp" />
          <span className={a.error ? "bad wrap" : "q"}>{a.error || SAID[a.state]}</span>
        </div>
      ))}
      <p className="q">Terminals came back empty, so what ran in them has stopped.</p>
    </Dialog>
  );
}

/** What every view says about herdr: a red note in the top bar, and a window when there is something to do. */
export function HerdrNote({ state, away, phone }: { state: State; away: boolean; phone: boolean }) {
  const { running, boot, agents, inside } = state.herdr;
  const [notNow, setNotNow] = useStored<number | null>("sb:not-now", null);
  const [seen, setSeen] = useStored<number | null>("sb:herdr-seen", null);
  const [warned, setWarned] = useStored("sb:inside-seen", false);
  const [open, setOpen] = useState<"stopped" | "inside" | null>(null);
  useEffect(() => {
    if (seen === null && boot) setSeen(boot);
  }, [seen, boot]);
  useEffect(() => {
    if (inside && !warned) setOpen("inside");
    if (!running) setOpen("stopped");
    else setOpen((was) => (was === "stopped" ? null : was));
  }, [running, inside]);
  const restarted = running && notNow !== boot && (agents.length > 0 || (seen !== null && seen !== boot));
  return (
    <>
      {away && <span className="note-bad" role="status"><Glyph mark="stuck" /> sb web is not answering</span>}
      {!running && <button className="tb note-bad" onClick={() => setOpen("stopped")}><Glyph mark="stuck" /> herdr{!phone && " stopped"}</button>}
      {running && inside && <button className="tb note-bad" onClick={() => setOpen("inside")}><Glyph mark="stuck" /> {phone ? "herdr" : "Inside herdr"}</button>}
      {open === "stopped" && <Stopped onClose={() => setOpen(null)} />}
      {open === "inside" && (
        <Dialog title="sb web runs inside herdr" onClose={() => { setWarned(true); setOpen(null); }}>
          <p>This page stops when herdr does. Start sb web from another terminal app.</p>
        </Dialog>
      )}
      {restarted && open === null && <BringBack state={state} onClose={() => { setNotNow(boot); setSeen(boot); }} />}
    </>
  );
}
