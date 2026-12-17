import { useEffect, useState } from "react";
import { State, plural, post } from "./api";
import { useStored } from "./hooks";

const SAID = { lost: "", waiting: "waiting", "coming back": "coming back", back: "back", failed: "not back" };

/** What every page says about herdr: that it is not running, or what its last stop took out. */
export function HerdrBanner({ state }: { state: State }) {
  const { running, boot, agents, inside } = state.herdr;
  const [notNow, setNotNow] = useStored<number | null>("sb:not-now", null);
  const [seen, setSeen] = useStored<number | null>("sb:herdr-seen", null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (seen === null && boot) setSeen(boot);
  }, [seen, boot]);
  const [starting, setStarting] = useState(false);
  const name = (id: string) => state.repos.find((r) => r.id === id)?.name || id;
  const warning = inside && (
    <div className="banner">sb web was started inside herdr, so this page stops when herdr does. Start it from another terminal app.</div>
  );
  if (!running) {
    return (
      <>
        {warning}
        <div className="banner row" role="status">
          <span>herdr is not running, so no agent or terminal is running.</span>
          <button
            className="btn small-btn"
            disabled={starting}
            onClick={async () => {
              setStarting(true);
              const r = await post("/api/herdr/-/-/start");
              setError(r.error || null);
              setTimeout(() => setStarting(false), 10000);
            }}
          >
            {starting ? "Starting…" : "Start herdr"}
          </button>
          {error && <span>{error}</span>}
        </div>
      </>
    );
  }
  if (notNow === boot || (!agents.length && (seen === null || seen === boot))) return warning || null;
  const repos = [...new Set(agents.map((a) => a.repo))];
  const going = agents.some((a) => a.state === "waiting" || a.state === "coming back");
  const lost = agents.some((a) => a.state === "lost");
  const asked = agents.some((a) => a.state !== "lost" && a.state !== "failed");
  return (
    <>
      {warning}
      <div className="banner calm" role="status">
        <div className="strong">
          herdr was restarted.{agents.length > 0 && ` ${plural(agents.length, "agent")} ${agents.length === 1 ? "was" : "were"} open.`}
        </div>
        <div>
          {repos.length > 0 && `${repos.map((r) => `${name(r)} ${agents.filter((a) => a.repo === r).length}`).join(", ")}. `}
          Terminals came back empty, so anything that ran in them has to be started again.
        </div>
        {(asked || agents.some((a) => a.error)) && (
          <ul>
            {agents.filter((a) => a.state !== "lost").map((a) => (
              <li key={`${a.repo}-${a.name}`}><span className="mono">{a.name}</span> {SAID[a.state]}{a.error ? `: ${a.error}` : ""}</li>
            ))}
          </ul>
        )}
        <div className="row">
          {lost && <button className="btn small-btn primary" disabled={going} onClick={() => post("/api/herdr/-/-/bring-back")}>Bring them back</button>}
          {!going && <button className="btn small-btn" onClick={() => {
              setNotNow(boot);
              setSeen(boot);
            }}>{lost ? "Not now" : "Done"}</button>}
        </div>
      </div>
    </>
  );
}
