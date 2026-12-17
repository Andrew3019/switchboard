import { useEffect, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import "@xterm/xterm/css/xterm.css";
import { enc, safeUrl } from "./api";

const MIN_COLS = 80;
const WHEEL_PIXELS = 24;
const REFUSED_FOR_MS = 3000;

const BELOW_CURSOR = 6;
const LEAVES = "Control `";

type How = "connecting" | "open" | "elsewhere" | "down" | "gone";

const colours = () => {
  const of = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();
  return { background: of("tbg"), foreground: of("tink"), cursor: of("tink"), selectionBackground: of("tsel") };
};

/**
 * One herdr terminal. It only shows the screen until it is clicked or `take` is set, and is held only
 * while this tab is showing. `typed` is put in once it is open.
 */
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
  const typeIn = useRef<() => void>(() => {});
  const leave = useRef(onLeave);
  leave.current = onLeave;
  const [held, setHeld] = useState(take || Boolean(typed));
  useEffect(() => {
    if (take || typed) setHeld(true);
    if (typed) typeIn.current();
  }, [take, typed]);
  const [how, setHow] = useState<How>("connecting");
  const [why, setWhy] = useState("");
  const [dropped, setDropped] = useState(false);

  useEffect(() => {
    const el = box.current!;
    const term = new Terminal({
      fontFamily: 'Menlo, "Geist Mono", monospace',
      fontSize: 13,
      scrollback: 0,
      disableStdin: !held,
      cursorInactiveStyle: held ? "outline" : "none",
      theme: colours(),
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
    if (held) {
      el.style.minWidth = `${Math.ceil((screen.clientWidth / term.cols) * MIN_COLS) + 24}px`;
      fit.fit();
    }

    let ws: WebSocket | null = null;
    let open = false;
    let retry = 0;
    let left = 0;
    let wheel = 0;

    let put = 0;
    const follow = () => {
      const view = el.parentElement;
      if (!view || view.scrollTop !== put) return;
      view.scrollTop = ((term.buffer.active.cursorY + BELOW_CURSOR) * screen.clientHeight) / term.rows - view.clientHeight;
      put = view.scrollTop;
    };

    const send = (message: object) => {
      if (!open) return setDropped(true);
      ws!.send(JSON.stringify(message));
      setDropped(false);
    };

    typeIn.current = () => {
      const text = toType.current;
      if (!open || !held || !text) return;
      send(text.includes("\n") ? { type: "paste", text } : { type: "input", text });
      wasTyped.current?.();
      term.focus();
    };

    const resize = ({ cols, rows }: { cols: number; rows: number }) =>
      ws!.send(JSON.stringify({ type: "resize", cols, rows }));

    function connect(over: boolean) {
      clearTimeout(retry);
      const { cols, rows } = term;
      const at = held ? `cols=${cols}&rows=${rows}${over ? "&take=1" : ""}` : "watch=1";
      const mine = new WebSocket(`ws://${window.location.host}/api/screen/${kind}/${enc(repo || "-")}/${enc(id)}?${at}`);
      ws = mine;
      mine.binaryType = "arraybuffer";
      let reason = "";
      let gone = false;
      mine.onmessage = (e) => {
        if (ws !== mine) return;
        if (typeof e.data === "string") {
          const said = JSON.parse(e.data);
          if (said.type === "size") return term.resize(said.cols, said.rows);
          reason = said.reason;
          gone = !!said.gone;
          return;
        }
        if (!open) {
          open = true;
          term.reset();
          setHow("open");
          if (!held) return term.write(new Uint8Array(e.data), follow);
          if (!isAgent.current) term.write("\x1b[?1h");
          if (term.cols !== cols || term.rows !== rows) resize(term);
          typeIn.current();
          term.focus();
        }
        term.write(new Uint8Array(e.data), held ? undefined : follow);
      };
      mine.onclose = () => {
        if (ws !== mine) return;
        const busy = /already has an attached client/.test(reason);
        if (open) left = Date.now();
        open = false;
        if (reason === "resized") return connect(false);
        if (/taken over/.test(reason) || (busy && Date.now() - left > REFUSED_FOR_MS)) return setHow("elsewhere");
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

    const painted = new MutationObserver(() => (term.options.theme = colours()));
    painted.observe(document.documentElement, { attributes: true, attributeFilter: ["style"] });
    if (!held) {
      term.textarea!.tabIndex = -1;
      document.addEventListener("visibilitychange", shown);
      if (document.visibilityState === "visible") connect(false);
      return () => {
        painted.disconnect();
        document.removeEventListener("visibilitychange", shown);
        release();
        term.dispose();
      };
    }
    term.onData((text) => send({ type: "input", text }));
    term.onBinary((text) => send({ type: "input", text }));
    term.onResize((size) => open && resize(size));
    term.attachCustomKeyEventHandler((e) => {
      if (e.ctrlKey && e.code === "Backquote") {
        e.preventDefault();
        if (e.type === "keydown") leave.current();
        return false;
      }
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
      painted.disconnect();
      sized.disconnect();
      document.removeEventListener("visibilitychange", shown);
      release();
      term.dispose();
    };
  }, [kind, repo, id, held]);

  return (
    <div className={`screen${held ? " held" : ""}`}>
      {how === "elsewhere" && (
        <div className="screen-say">
          <span>Open in another tab.</span>
          <button className="b" onClick={() => use.current()}>Use it here</button>
        </div>
      )}
      {(how === "down" || how === "gone" || dropped) && (
        <div className="screen-say" role="status">
          {how === "gone" ? why : how === "down" ? "The connection dropped. Reconnecting." : ""}
          {dropped && " What you typed while it was down was not sent."}
        </div>
      )}
      <div
        className="screen-scroll"
        role={held ? undefined : "button"}
        tabIndex={held ? undefined : 0}
        aria-label={held ? undefined : "Terminal, only shown. Press Enter to type in it"}
        onClick={() => setHeld(true)}
        onKeyDown={(e) => {
          if (held || e.key !== "Enter") return;
          e.preventDefault();
          setHeld(true);
        }}
      >
        <div ref={box} className={`screen-box${how === "open" ? "" : " off"}`} />
      </div>
      <div className="tleave">
        {held ? <><kbd>{LEAVES}</kbd> leaves the terminal</> : "Only shown. Click it, or press Enter on it, to type"}
      </div>
    </div>
  );
}
