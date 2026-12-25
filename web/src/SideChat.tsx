import { CSSProperties, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AgentFull, post } from "./api";
import { Composer, tidy } from "./comments";
import { Conversation } from "./Conversation";
import { useDraft, usePoll } from "./hooks";
import { Icon } from "./marks";
import { Edge, SizesContext } from "./sizes";

type State = { copied_at: number | null; working: boolean; error: string | null; waiting: AgentFull["waiting"] };

const time = (at: number) => new Date(at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

/** A chat with a copy of the agent, beside its conversation. Closing it deletes the copy. */
export function SideChat({ url, repo, agent, onClosed }: { url: string; repo: string; agent: AgentFull; onClosed: () => Promise<void> }) {
  const { data, load } = usePoll<State>(`${url}/side?at=${agent.created_at}`, 1500);
  const [text, setText] = useDraft(`sb:side-chat:${repo}:${agent.name}:${agent.created_at}`);
  const [busy, setBusy] = useState(false);
  const { side } = useContext(SizesContext).sizes;
  const [failed, setFailed] = useState<string | null>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const id = `${repo} ${agent.name} side chat`;
  useEffect(() => box.current?.focus(), []);
  const copy = useMemo<AgentFull>(
    () => ({ ...agent, waiting: data?.waiting ?? [], herdr: data?.working ? "working" : "idle", menu: false }),
    [agent, data],
  );
  const ready = !busy && !data?.working && Boolean(tidy(text));
  async function send() {
    if (!ready) return;
    setBusy(true);
    const r = await post(`${url}/side-send`, { at: agent.created_at, text: tidy(text) });
    if (r.ok) setText("");
    setFailed(r.ok ? null : r.error || "It was not sent.");
    await load();
    setBusy(false);
  }
  async function close() {
    setBusy(true);
    const r = await post(`${url}/side-close`, { at: agent.created_at });
    if (r.ok) {
      setText("");
      return onClosed();
    }
    setFailed(r.error || "It could not be closed.");
    setBusy(false);
  }
  const wrong = failed || data?.error;
  return (
    <aside className="side-chat" aria-label="Side chat" style={side ? { "--chat-w": `${side}px` } as CSSProperties : undefined}>
      <Edge of="side" side="left" label="Width of the side chat" />
      <div className="ch">
        Side chat
        <span className="sp" />
        <button className="ex" disabled={busy} onClick={close} aria-label="Close and delete the side chat" title="Close and delete the side chat"><Icon name="close" /></button>
      </div>
      <p className="q small">
        {data?.copied_at ? `A copy of ${agent.name} from ${time(data.copied_at)}.` : `Your first message copies ${agent.name} as it is then.`} It works in the same folder.
      </p>
      <Conversation repo={repo} agent={copy} terminal={null} side={{ url: `${url}/side-talk?at=${agent.created_at}`, id }} />
      <div className="cmp">
        {wrong && <p className="bad small" role="alert">{wrong}</p>}
        <Composer id={id} agent={agent.name} box={box} value={text} onChange={setText} send={send} label="Message the side chat" />
        <div className="bs fixed"><button className="b p" disabled={!ready} onClick={send}>Send</button></div>
      </div>
    </aside>
  );
}
