import { useState } from "react";
import { enc, getJSON, post } from "./api";

export function AgentActions({ repo, name, small }: { repo: string; name: string; small?: boolean }) {
  const [msg, setMsg] = useState<string | null>(null);
  const [log, setLog] = useState<string | null>(null);
  return (
    <>
      {!small && <span className="push" />}
      <button
        className={small ? "btn small-btn" : "btn"}
        title="Moves focus inside herdr. It cannot bring the terminal window to the front."
        onClick={async () => {
          const r = await post(`/api/agent/${enc(repo)}/${enc(name)}/focus`);
          setMsg(r.ok ? "Focused in herdr." : r.error || "focus failed");
        }}
      >
        Focus in herdr
      </button>
      <button
        className={small ? "btn small-btn" : "btn"}
        onClick={async () => {
          if (log !== null) return setLog(null);
          try {
            const t = await getJSON<{ text: string }>(`/api/agent/${enc(repo)}/${enc(name)}/transcript`);
            setLog(t.text || "(empty)");
          } catch (e) {
            setLog(`No transcript: ${(e as Error).message}`);
          }
        }}
      >
        {log !== null ? "Hide transcript" : "Transcript"}
      </button>
      {msg && <div className="small muted full">{msg}</div>}
      {log !== null && <pre className="transcript full">{log}</pre>}
    </>
  );
}
