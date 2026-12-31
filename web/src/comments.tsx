import { RefObject, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Icon } from "./marks";
import { Grow, GrowWithPictures, Paths, Pictures, withoutPictures } from "./parts";

/** Where selected text is from: lines of a file, or `on`, which names a part of the conversation to the agent. */
export type Source = { file: string; lines: string } | { on: string };
type Comment = { source: Source; quote: string; text: string };

const BLOCK = /(?:\n\n)?<comment (?:file="([^\n]*?)"(?: lines="([\d-]+)")?|on="([^\n]*?)")>\n((?:>[^\n]*\n)+)\n([\s\S]*?)\n<\/comment>(?:\n\n)?/g;

/** A message as text, comment, text and so on. It starts and ends with text, which may be empty. */
export function parse(message: string): (string | Comment)[] {
  const parts: (string | Comment)[] = [];
  let from = 0;
  for (const m of message.matchAll(BLOCK)) {
    parts.push(message.slice(from, m.index), {
      source: m[1] === undefined ? { on: m[3] } : { file: m[1], lines: m[2] ?? "" },
      quote: m[4].slice(0, -1).split("\n").map((l) => l.replace(/^> ?/, "")).join("\n"),
      text: m[5],
    });
    from = m.index! + m[0].length;
  }
  return [...parts, message.slice(from)];
}

function write(part: string | Comment): string {
  if (typeof part === "string") return part;
  const { source: s, quote, text } = part;
  const where = "on" in s ? `on="${s.on}"` : `file="${s.file}"${s.lines && ` lines="${s.lines}"`}`;
  return `<comment ${where}>\n${quote.split("\n").map((l) => `> ${l}`).join("\n")}\n\n${text.replace(/^<\/comment>/gm, " $&")}\n</comment>`;
}

const join = (parts: (string | Comment)[]) => parts.map(write).join("\n\n");

/** The message as it is sent, without the empty text around comments. */
export const tidy = (message: string) => parse(message).map((p) => write(p).trim()).filter(Boolean).join("\n\n");

/** The first words of a message, to name it by. */
export function starting(message: string): string {
  const said = parse(message).map((p) => (typeof p === "string" ? p : p.text).trim()).find(Boolean) ?? "";
  return `starting '${said.replace(/"/g, "'").split(/\s+/).slice(0, 8).join(" ")}'`;
}

function label(s: Source, agent: string): string {
  if ("file" in s) return `${s.file.split("/").slice(-2).join("/")}${s.lines && `, ${s.lines.includes("-") ? "lines" : "line"} ${s.lines.replace("-", " to ")}`}`;
  if (s.on.startsWith("your message")) return `${agent}'s message`;
  return s.on.startsWith("my message") ? "Your message" : s.on.charAt(0).toUpperCase() + s.on.slice(1);
}

function Block({ c, agent, drop, children }: { c: Comment; agent: string; drop?: () => void; children: React.ReactNode }) {
  return (
    <div className="cmt">
      <div className="q from">
        <span className="el" title={"file" in c.source ? c.source.file : c.source.on}>{label(c.source, agent)}</span>
        {drop && <><span className="sp" /><button onClick={drop} aria-label="Remove this comment" title="Remove"><Icon name="close" /></button></>}
      </div>
      <div className={`quote${"file" in c.source ? " m" : ""}`}>{c.quote}</div>
      {children}
    </div>
  );
}

/** A message that was sent, with its comments drawn as blocks. */
export function Sent({ text, agent }: { text: string; agent: string }) {
  return (
    <>
      {parse(text).map((p, i) => typeof p !== "string" ? <Block key={i} c={p} agent={agent}><Paths text={p.text} /></Block>
        : p.trim() && <div key={i}><Paths text={withoutPictures(p)} /><Pictures text={p} /></div>)}
    </>
  );
}

const boxes = new Map<string, (c: Comment) => void>();

/** The message box of an agent, with comments between the text. `id` names the agent to `Commenter`. */
export function Composer({ id, agent, box, value, onChange, send, label: name }: {
  id: string; agent: string; box: RefObject<HTMLTextAreaElement>; value: string; onChange: (text: string) => void; send: () => void; label: string;
}) {
  const parts = parse(value);
  const all = useRef<HTMLDivElement>(null);
  const cursor = useRef({ part: Infinity, at: Infinity });
  const [added, setAdded] = useState<number | null>(null);
  const add = useRef((_: Comment) => {});
  add.current = (c) => {
    const { part, at } = cursor.current;
    const i = Math.min(part, parts.length - 1);
    const text = parts[i] as string;
    onChange(join([...parts.slice(0, i), text.slice(0, at).trimEnd(), c, text.slice(at).trimStart(), ...parts.slice(i + 1)]));
    cursor.current = { part: i + 2, at: 0 };
    setAdded(i + 2);
  };
  useEffect(() => {
    const mine = (c: Comment) => add.current(c);
    boxes.set(id, mine);
    return () => {
      if (boxes.get(id) === mine) boxes.delete(id);
    };
  }, [id]);
  useEffect(() => {
    if (added === null) return;
    const next = all.current!.querySelector<HTMLTextAreaElement>(`[data-part="${added}"]`);
    next?.focus();
    next?.setSelectionRange(0, 0);
    setAdded(null);
  }, [added]);
  const set = (i: number, part: string | Comment) => onChange(join(parts.map((p, n) => (n === i ? part : p))));
  const drop = (i: number) => {
    cursor.current = { part: Infinity, at: Infinity };
    onChange(join([...parts.slice(0, i - 1), [parts[i - 1], parts[i + 1]].filter(Boolean).join("\n"), ...parts.slice(i + 2)]));
  };
  const mixed = parts.length > 1;
  return (
    <div ref={all} className={mixed ? "mix scr" : undefined}>
      {parts.map((p, i) => {
        if (typeof p !== "string") {
          return (
            <Block key={i} c={p} agent={agent} drop={() => drop(i)}>
              <Grow rows={1} aria-label="Your comment" value={p.text} onChange={(e) => set(i, { ...p, text: e.target.value })} send={send} />
            </Block>
          );
        }
        const last = i === parts.length - 1;
        const mark = (e: { currentTarget: HTMLTextAreaElement }) => { cursor.current = { part: i, at: e.currentTarget.selectionStart }; };
        return (
          <GrowWithPictures
            key={i}
            box={last ? box : undefined}
            data-part={i}
            rows={mixed ? 1 : 2}
            className={p || last ? "grow" : "grow gap"}
            value={p}
            aria-label={name}
            placeholder={mixed ? undefined : name}
            onChange={(e) => set(i, e.target.value)}
            onSelect={mark}
            onBlur={mark}
            send={send}
          />
        );
      })}
    </div>
  );
}

/** The text nodes of `root` that hold part of the selection, first and last, with where it starts and ends in them. */
function picked(root: HTMLElement, range: Range): Range | null {
  const walk = root.ownerDocument.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const inside = root.ownerDocument.createRange();
  let found = false;
  while (walk.nextNode()) {
    const node = walk.currentNode as Text;
    if (!range.intersectsNode(node)) continue;
    const from = node === range.startContainer ? range.startOffset : 0;
    const to = node === range.endContainer ? range.endOffset : node.length;
    if (!node.data.slice(from, to).trim()) continue;
    if (!found) inside.setStart(node, from);
    inside.setEnd(node, to);
    found = true;
  }
  return found ? inside : null;
}

type Pick = { source: Source; quote: string; range: Range; x: number; y: number };

/** Offers a comment on the text selected in `root`, for the message box named `id`, and `later` to save it. `root` may be a frame that has loaded. */
export function Commenter({ id, agent, root, find, onAdd, later }: {
  id: string; agent: string; root: HTMLElement | null; find: (range: Range, quote: string) => Source | null; onAdd?: () => void;
  /** Save the text for later. -> why not, or null. */
  later?: (picked: { range: Range; quote: string; source: Source; why: string }) => Promise<string | null>;
}) {
  const [pick, setPick] = useState<Pick | null>(null);
  const [text, setText] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const pop = useRef<HTMLDivElement>(null);
  const latest = useRef({ find, text, later });
  latest.current = { find, text, later };
  const close = () => {
    setPick(null);
    setText(null);
    setSaving(false);
    setError(null);
  };
  useEffect(() => {
    const frame = root instanceof HTMLIFrameElement ? root : null;
    if (!root || (frame && !frame.contentDocument)) return;
    const doc = frame ? frame.contentDocument! : document;
    const body = frame ? doc.body : root;
    const spot = (range: Range) => {
      const end = [...range.getClientRects()].pop();
      const off = frame?.getBoundingClientRect();
      return end && { x: end.right + (off?.left ?? 0), y: end.bottom + (off?.top ?? 0) };
    };
    const look = (e: Event) => {
      if (pop.current?.contains(e.target as Node)) return;
      setTimeout(() => {
        const selection = doc.getSelection();
        if (latest.current.text !== null || !(boxes.has(id) || latest.current.later)) return;
        if (!selection || selection.isCollapsed || !selection.rangeCount) return setPick(null);
        const range = picked(body, selection.getRangeAt(0));
        if (!range) return setPick(null);
        selection.removeAllRanges();
        selection.addRange(range);
        const quote = selection.toString().replace(/^(?:[^\S\n]*\n)+/, "").trimEnd();
        const source = latest.current.find(range, quote);
        const at = spot(range);
        setPick(source && at ? { source, quote, range, ...at } : null);
      });
    };
    const key = (e: Event) => (e as KeyboardEvent).key === "Shift" && look(e);
    const leave = (e: Event) => {
      if (!pop.current?.contains(e.target as Node) && !latest.current.text?.trim()) close();
    };
    const moved = () => {
      if (latest.current.text !== null) return;
      const view = (frame ?? root.closest(".scr") ?? root).getBoundingClientRect();
      setPick((was) => {
        const at = was && spot(was.range);
        return at && at.y > view.top && at.y <= view.bottom ? { ...was, ...at } : null;
      });
    };
    const docs = [...new Set([document, doc])];
    doc.addEventListener("pointerup", look);
    doc.addEventListener("keyup", key);
    docs.forEach((d) => {
      d.addEventListener("pointerdown", leave, true);
      d.addEventListener("scroll", moved, true);
    });
    return () => {
      doc.removeEventListener("pointerup", look);
      doc.removeEventListener("keyup", key);
      docs.forEach((d) => {
        d.removeEventListener("pointerdown", leave, true);
        d.removeEventListener("scroll", moved, true);
      });
    };
  }, [root, id]);
  const writing = text !== null;
  useLayoutEffect(() => {
    const el = pop.current;
    if (!el || !pick) return;
    el.popover = "manual";
    if (!el.matches(":popover-open")) el.showPopover();
    el.style.left = `${Math.max(8, Math.min(pick.x - el.offsetWidth / 2, window.innerWidth - el.offsetWidth - 8))}px`;
    el.style.top = `${Math.max(8, Math.min(pick.y + 6, window.innerHeight - el.offsetHeight - 8))}px`;
    if (writing) el.querySelector("textarea")!.focus();
  }, [pick, writing]);
  if (!pick) return null;
  const add = () => {
    const put = boxes.get(id);
    if (!text?.trim() || !put) return;
    put({ source: pick.source, quote: pick.quote, text: text.trim() });
    close();
    onAdd?.();
  };
  const save = async () => {
    const failed = await later!({ range: pick.range, quote: pick.quote, source: pick.source, why: text!.trim() });
    setError(failed);
    if (failed) return;
    pick.range.startContainer.ownerDocument!.getSelection()?.removeAllRanges();
    close();
  };
  const offer = (kind: "comment" | "later") => {
    setSaving(kind === "later");
    setText("");
  };
  return (
    <div
      ref={pop}
      className="cpop"
      onKeyDown={(e) => {
        if (e.key !== "Escape") return;
        e.preventDefault();
        e.stopPropagation();
        close();
      }}
    >
      {writing && saving ? (
        <>
          <Grow aria-label="Why" placeholder="Why, if you want to say" value={text} onChange={(e) => setText(e.target.value)} send={save} />
          {error && <span className="bad" role="alert">{error}</span>}
          <div className="bs"><button className="b y" onClick={save}>Save for later</button><button className="b g" onClick={close}>Cancel</button></div>
        </>
      ) : writing ? (
        <>
          <span className="q el">{label(pick.source, agent)}</span>
          <Grow aria-label="Your comment" placeholder="Comment" value={text} onChange={(e) => setText(e.target.value)} send={add} />
          <div className="bs"><button className="b y" disabled={!text.trim()} onClick={add}>Add to message</button><button className="b g" onClick={close}>Cancel</button></div>
        </>
      ) : (
        <div className="pair">
          {boxes.has(id) && <button className="b" onClick={() => offer("comment")}>Comment</button>}
          {later && <button className="b" onClick={() => offer("later")}>Later</button>}
        </div>
      )}
    </div>
  );
}
