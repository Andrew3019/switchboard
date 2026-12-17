import { useEffect, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { enc, safeUrl } from "./api";

const MIN_COLS = 80;
const WHEEL_PIXELS = 24;
const REFUSED_FOR_MS = 3000;

type How = "connecting" | "open" | "elsewhere" | "down" | "gone";

/** One herdr terminal, held only while this tab is showing. `typed` is put in once it is open. */
export default function Screen({
  kind, repo, id, agent, take, typed, onTyped, onLeave,
}: {
  kind: "agent" | "terminal";
  repo: string;
  id: string;
  agent: boolean;
  take: boolean;
  typed?: string;
  onTyped?: () => void;
  onLeave: () => void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const use = useRef<() => void>(() => {});
  const isAgent = useRef(agent);
  isAgent.current = agent;
  const toType = useRef(typed);
  toType.current = typed;
  const wasTyped = useRef(onTyped);
  wasTyped.current = onTyped;
  const [how, setHow] = useState<How>("connecting");
  const [why, setWhy] = useState("");
  const [dropped, setDropped] = useState(false);

  useEffect(() => {
    const el = box.current!;
    const term = new Terminal({
      fontFamily: 'Menlo, "IBM Plex Mono", monospace',
      fontSize: 13,
      scrollback: 0,
      theme: { background: "#17201c", foreground: "#dfe6e1" },
      linkHandler: {
        activate: (_, target) => {
          const href = safeUrl(target);
          if (href) window.open(href, "_blank", "noopener,noreferrer");
        },
      },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(el);
    const screen = el.querySelector<HTMLElement>(".xterm-screen")!;
    el.style.minWidth = `${Math.ceil((screen.clientWidth / term.cols) * MIN_COLS) + 24}px`;
    fit.fit();

    let ws: WebSocket | null = null;
    let open = false;
    let retry = 0;
    let left = 0;
    let wheel = 0;

    const send = (message: object) => {
      if (!open) return setDropped(true);
      ws!.send(JSON.stringify(message));
      setDropped(false);
    };

    const resize = ({ cols, rows }: { cols: number; rows: number }) =>
      ws!.send(JSON.stringify({ type: "resize", cols, rows }));

    function connect(take: boolean) {
      clearTimeout(retry);
      const { cols, rows } = term;
      const at = `cols=${cols}&rows=${rows}${take ? "&take=1" : ""}`;
      const mine = new WebSocket(`ws://${window.location.host}/api/screen/${kind}/${enc(repo || "-")}/${enc(id)}?${at}`);
      ws = mine;
      mine.binaryType = "arraybuffer";
      let reason = "";
      let gone = false;
      mine.onmessage = (e) => {
        if (ws !== mine) return;
        if (typeof e.data === "string") {
          const said = JSON.parse(e.data);
          reason = said.reason;
          gone = !!said.gone;
          return;
        }
        if (!open) {
          open = true;
          term.reset();
          if (!isAgent.current) term.write("\x1b[?1h");
          setHow("open");
          if (term.cols !== cols || term.rows !== rows) resize(term);
          if (toType.current) {
            const text = toType.current;
            send(text.includes("\n") ? { type: "paste", text } : { type: "input", text });
            wasTyped.current?.();
          }
          term.focus();
        }
        term.write(new Uint8Array(e.data));
      };
      mine.onclose = () => {
        if (ws !== mine) return;
        const held = /already has an attached client/.test(reason);
        if (open) left = Date.now();
        open = false;
        if (/taken over/.test(reason) || (held && Date.now() - left > REFUSED_FOR_MS)) return setHow("elsewhere");
        setWhy(reason);
        setHow(gone ? "gone" : "down");
        retry = window.setTimeout(() => connect(false), gone ? 3000 : 700);
      };
    }

    function release() {
      clearTimeout(retry);
      const was = ws;
      ws = null;
      open = false;
      left = Date.now();
      was?.close();
    }

    use.current = () => {
      release();
      connect(true);
    };
    const shown = () => {
      if (document.visibilityState === "hidden") return release();
      setHow("connecting");
      connect(false);
    };
    const pasted = (e: ClipboardEvent) => {
      e.preventDefault();
      e.stopPropagation();
      const text = e.clipboardData?.getData("text/plain");
      if (text) send({ type: "paste", text });
    };
    const copied = () => {
      if (term.hasSelection()) navigator.clipboard.writeText(term.getSelection());
    };

    term.onData((text) => send({ type: "input", text }));
    term.onBinary((text) => send({ type: "input", text }));
    term.onResize((size) => open && resize(size));
    term.attachCustomKeyEventHandler((e) => {
      if (!isAgent.current || e.key !== "Enter" || !e.shiftKey) return true;
      e.preventDefault();
      if (e.type === "keydown") send({ type: "input", text: "\x1b\r" });
      return false;
    });
    term.attachCustomWheelEventHandler((e) => {
      e.preventDefault();
      wheel += e.deltaMode === WheelEvent.DOM_DELTA_LINE ? e.deltaY * WHEEL_PIXELS : e.deltaY;
      const lines = Math.trunc(wheel / WHEEL_PIXELS);
      if (!lines || !open) return false;
      wheel -= lines * WHEEL_PIXELS;
      if (!isAgent.current) {
        for (let i = 0; i < Math.abs(lines); i++) send({ type: "scroll", direction: lines < 0 ? "up" : "down", lines: 1 });
        return false;
      }
      const r = screen.getBoundingClientRect();
      const col = Math.ceil(((e.clientX - r.left) / r.width) * term.cols);
      const row = Math.ceil(((e.clientY - r.top) / r.height) * term.rows);
      send({ type: "input", text: `\x1b[<${lines < 0 ? 64 : 65};${col};${row}M`.repeat(Math.abs(lines)) });
      return false;
    });
    el.addEventListener("paste", pasted, true);
    screen.addEventListener("mouseup", copied);
    document.addEventListener("visibilitychange", shown);
    const sized = new ResizeObserver(() => fit.fit());
    sized.observe(el.parentElement!);
    if (document.visibilityState === "visible") connect(true);
    return () => {
      sized.disconnect();
      document.removeEventListener("visibilitychange", shown);
      release();
      term.dispose();
    };
  }, [kind, repo, id]);

  return (
    <div className="screen">
      {how === "elsewhere" && (
        <div className="screen-say">
          <span>Open in another tab.</span>
          <button className="btn small-btn" onClick={() => use.current()}>Use it here</button>
        </div>
      )}
      {(how === "down" || how === "gone" || dropped) && (
        <div className="screen-say" role="status">
          {how === "gone" ? why : how === "down" ? "The connection dropped. Reconnecting." : ""}
          {dropped && " What you typed while it was down was not sent."}
        </div>
      )}
      <div className="screen-scroll">
        <div ref={box} className={`screen-box${how === "open" ? "" : " off"}`} />
      </div>
    </div>
  );
}
