import { TextareaHTMLAttributes, RefObject, useLayoutEffect, useRef, useState } from "react";
import { Entry, Link as QLink, PRName, Result, TaskPR, ago, enc, post, safeUrl } from "./api";
import { Icon } from "./marks";
import { findPaths, pathHref } from "./markdown";

export const setWhen = (now: number, at: number | null | undefined, assumed: boolean | undefined) =>
  at && !assumed ? `set ${ago(now, at)}` : null;

export const entryText = (x: Entry) =>
  `${x.kind === "question" ? "Asked you: " : x.kind === "asked" ? "You asked: " : ""}${x.text || "Stage changed"}`;

export const clip = (text: string, max: number) => (text.length > max ? `${text.slice(0, max).trimEnd()}...` : text);

export const pullName = (p: PRName) => p.title || `Pull request ${p.number}`;

/** `at` is any time the agent was alive: names are used again. `task` saves the page from looking it up. */
export const agentHref = (repo: string, name: string, at?: number | null, show?: "conversation", task?: string, pr?: string | null, say?: string) =>
  `#/agent?repo=${enc(repo)}&name=${enc(name)}${at ? `&at=${at}` : ""}${show ? `&show=${show}` : ""}${task ? `&task=${enc(task)}` : ""}${pr ? `&pr=${enc(pr)}` : ""}${say ? `&say=${enc(say)}` : ""}`;

export const terminalHref = (t: { id: string; repo: string | null }, task?: string, pr?: string | null) =>
  `#/terminal?repo=${enc(t.repo || "")}&id=${enc(t.id)}${task ? `&task=${enc(task)}` : ""}${pr ? `&pr=${enc(pr)}` : ""}`;

export function AgentLink({ repo, name, at, task }: { repo: string; name: string; at?: number | null; task?: string }) {
  return <a href={agentHref(repo, name, at, undefined, task)} className="m lnk">{name}</a>;
}

export const Outside = ({ href, className, label, children }: {
  href: string; className?: string; label?: string; children?: React.ReactNode;
}) => (
  <a href={safeUrl(href) || "#"} target="_blank" rel="noopener noreferrer" className={className} aria-label={label}>
    {children}<Icon name="out" />
  </a>
);

export function NotThere({ what }: { what: string }) {
  return (
    <section className="card quiet">
      <h3>{what}</h3>
      <p>Pick a task on the left.</p>
    </section>
  );
}

export const readerHref = (repo: string, path: string, back: string, agent?: string | null, line?: number | null) =>
  `#/read?repo=${enc(repo)}&path=${enc(path)}&back=${enc(back)}${agent ? `&agent=${enc(agent)}` : ""}${line ? `&line=${line}` : ""}`;

/** Plain text with every file path in it made a link to the file pop-up. */
export function Paths({ text, agent }: { text: string; agent?: string }) {
  const out: React.ReactNode[] = [];
  let from = 0;
  for (const [start, end, path, line] of findPaths(text)) {
    out.push(text.slice(from, start), <a key={start} href={pathHref(path, line)} data-path={path} data-line={line ?? undefined} data-agent={agent}>{text.slice(start, end)}</a>);
    from = end;
  }
  out.push(text.slice(from));
  return <>{out}</>;
}

/** A link from an agent, opened where it can be read. `back` is the address under the window. */
export function LinkItem({ link, repo, back, className }: { link: QLink; repo: string; back: string; className?: string }) {
  if (link.kind === "file") {
    const short = link.target.split("/").slice(-2).join("/");
    return <a href={readerHref(repo, link.target, back)} className={className} title={link.target}>{link.title || short}</a>;
  }
  return safeUrl(link.target)
    ? <Outside href={link.target} className={className}>{link.title || link.target} </Outside>
    : <span className="m wrap">{link.target}</span>;
}

const LARGEST = 10_000_000;
const PICTURE = /\[picture (?:[^\]\n]*\/)?([0-9a-f]{16}\.(?:png|jpg|gif|webp))\]/g;

/** The pictures a text names, small. A click opens one in a new tab. */
export function Pictures({ text, drop }: { text: string; drop?: (mark: string) => void }) {
  const found = [...new Map([...text.matchAll(PICTURE)].map((m) => [m[1], m[0]]))];
  if (!found.length) return null;
  return (
    <div className="pics">
      {found.map(([name, mark]) => (
        <span key={name}>
          <a href={`/api/picture?name=${name}`} target="_blank" rel="noopener noreferrer"><img src={`/api/picture?name=${name}`} alt="Picture" /></a>
          {drop && <button onClick={() => drop(mark)} aria-label="Take this picture out" title="Take it out"><Icon name="close" /></button>}
        </span>
      ))}
    </div>
  );
}

export const withoutPictures = (text: string) => text.replace(PICTURE, "").trim();

const readAs64 = (file: File) => new Promise<string>((done, failed) => {
  const reader = new FileReader();
  reader.onload = () => done((reader.result as string).split(",")[1] ?? "");
  reader.onerror = () => failed(reader.error);
  reader.readAsDataURL(file);
});

/** Change a text box as if it was typed, so its `onChange` runs. */
function put(el: HTMLTextAreaElement, text: string) {
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(el, text);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

/** A text box that also takes pictures, pasted or dropped. Each is saved on this computer, and its name goes in the text. */
export function GrowWithPictures(props: Parameters<typeof Grow>[0]) {
  const own = useRef<HTMLTextAreaElement>(null);
  const box = props.box ?? own;
  const [said, setSaid] = useState<{ bad: boolean; text: string } | null>(null);
  async function add(files: File[]) {
    setSaid({ bad: false, text: "Adding the picture" });
    for (const file of files) {
      if (file.size > LARGEST) return setSaid({ bad: true, text: "That picture is over 10 MB." });
      const r = await readAs64(file).then((data) => post("/api/picture/-/-/save", { data }), (e) => ({ ok: false, error: String(e) }) as Result);
      const el = box.current;
      if (!el) return;
      if (!r.ok) return setSaid({ bad: true, text: r.error || "The picture was not added." });
      const at = el.selectionStart;
      const before = el.value.slice(0, at);
      const mark = `${before && !/\s$/.test(before) ? " " : ""}[picture ${r.name}] `;
      put(el, before + mark + el.value.slice(el.selectionEnd));
      el.setSelectionRange(at + mark.length, at + mark.length);
    }
    setSaid(null);
  }
  const pictures = (from: DataTransfer) => [...from.files].filter((f) => f.type.startsWith("image/"));
  return (
    <div className="gp">
      <Grow
        {...props}
        box={box}
        onPaste={(e) => {
          const files = pictures(e.clipboardData);
          const copiedCells = e.clipboardData.types.includes("text/html") && e.clipboardData.getData("text/plain");
          if (!files.length || copiedCells) return;
          e.preventDefault();
          add(files);
        }}
        onDragOver={(e) => e.dataTransfer.types.includes("Files") && e.preventDefault()}
        onDrop={(e) => {
          if (!e.dataTransfer.files.length) return;
          e.preventDefault();
          const files = pictures(e.dataTransfer);
          if (files.length) add(files);
          else setSaid({ bad: true, text: "Only pictures can be dropped here." });
        }}
      />
      <Pictures text={String(props.value)} drop={(mark) => box.current && put(box.current, box.current.value.replace(mark, "").replace(/ {2,}/g, " ").trimStart())} />
      {said && <span className={`small ${said.bad ? "bad" : "q"}`} role="status">{said.text}</span>}
    </div>
  );
}

/** A text box that grows with what is typed, up to eight lines. Command or Control and Enter sends. */
export function Grow({ box, send, ...rest }: TextareaHTMLAttributes<HTMLTextAreaElement> & { box?: RefObject<HTMLTextAreaElement>; send?: () => void }) {
  const own = useRef<HTMLTextAreaElement>(null);
  const ref = box ?? own;
  useLayoutEffect(() => {
    const el = ref.current!;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + 2}px`;
  }, [rest.value, rest.rows, rest.className]);
  return (
    <textarea
      ref={ref}
      rows={2}
      className="grow"
      {...rest}
      onKeyDown={(e) => {
        if (!send || e.key !== "Enter" || !(e.metaKey || e.ctrlKey)) return;
        e.preventDefault();
        if (!e.repeat) send();
      }}
    />
  );
}

export const typed = (x: { by: string | null }) => (x.by ? `${x.by} wrote` : "You typed");

const ORDER = ["Clarifying", "Investigating", "Building", "In review", "Merge ready", "Merging", "Done"];

/** Furthest behind first, then merged and closed ones. */
export function inOrder(prs: TaskPR[]): TaskPR[] {
  const rank = (p: TaskPR) => (p.state !== "open" ? 10 : p.stage ? ORDER.indexOf(p.stage) : 9);
  return [...prs].sort((a, b) => rank(a) - rank(b) || (b.ended_at ?? 0) - (a.ended_at ?? 0));
}

