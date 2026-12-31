import { useEffect, useMemo, useRef, useState } from "react";
import { HttpError, ago, enc, getJSON, plural } from "./api";
import { Commenter, Source } from "./comments";
import { saveQuote } from "./Later";
import { render } from "./markdown";
import { readerHref } from "./parts";
import { go } from "./route";
import { Dialog } from "./Window";

type File = { path: string; kind: "md" | "html" | "text" | "image" | "binary" | "big"; text?: string; mtime: number; size: number };

function resolvePath(base: string, rel: string): string {
  const parts = (rel.startsWith("/") ? rel : `${base.slice(0, base.lastIndexOf("/"))}/${rel}`).split("/");
  const out: string[] = [];
  for (const s of parts) {
    if (s === "..") out.pop();
    else if (s && s !== ".") out.push(s);
  }
  return "/" + out.join("/");
}

const rawHref = (repo: string, path: string) => `/api/raw/${enc(repo)}${path.split("/").map(enc).join("/")}`;

function Lines({ text, line }: { text: string; line: number | null }) {
  const box = useRef<HTMLPreElement>(null);
  useEffect(() => {
    box.current?.querySelector(".hit")?.scrollIntoView({ block: "center" });
  }, [line]);
  return (
    <pre ref={box} className="raw lines">
      {text.split("\n").map((s, n) => <span key={n} className={n + 1 === line ? "hit" : undefined}>{s}{"\n"}</span>)}
    </pre>
  );
}

const above = (node: Node) => node.parentElement!.closest<HTMLElement>("[data-lines]")?.dataset.lines?.split("-").map(Number);

/** The lines of `file` that hold what was selected, such as "4-7", or nothing when they cannot be told. */
function linesOf(file: File, root: HTMLElement, range: Range, quote: string): string {
  const text = file.text!;
  let first: number, last: number;
  const raw = root.querySelector(".raw");
  if (raw) {
    const before = document.createRange();
    before.setStart(raw, 0);
    before.setEnd(range.startContainer, range.startOffset);
    const skipped = range.toString().match(/^(?:[^\S\n]*\n)+/)?.[0] ?? "";
    first = `${before}${skipped}`.split("\n").length;
    last = first + quote.split("\n").length - 1;
  } else if (file.kind === "md") {
    const [from, to] = [above(range.startContainer), above(range.endContainer)];
    if (!from || !to) return "";
    [first, last] = [from[0], to[1]];
  } else {
    const words = quote.trim().split(/\s+/).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    const found = [...text.matchAll(new RegExp(words.join("(?:\\s|<[^>]*>)+"), "g"))];
    if (found.length !== 1) return "";
    first = text.slice(0, found[0].index).split("\n").length;
    last = first + found[0][0].split("\n").length - 1;
  }
  return first === last ? `${first}` : `${first}-${last}`;
}

/** A file in the repo, drawn in a window over the address it was opened from. */
export function Reader({ repo, path, back, agent, line, now }: { repo: string; path: string; back: string; agent: string; line: number | null; now: number }) {
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<{ code: number; text: string } | null>(null);
  const [raw, setRaw] = useState(false);
  const [copied, setCopied] = useState(false);
  const [page, setPage] = useState<HTMLDivElement | null>(null);
  const [frame, setFrame] = useState<HTMLIFrameElement | null>(null);
  const [added, setAdded] = useState(0);
  useEffect(() => {
    setFile(null);
    setError(null);
    setAdded(0);
    getJSON<File>(`/api/file?repo=${enc(repo)}&path=${enc(path)}${agent ? `&agent=${enc(agent)}` : ""}`).then(setFile, (e) => setError({ code: e instanceof HttpError ? e.status : 0, text: e.message }));
  }, [repo, path, agent]);
  const html = useMemo(() => {
    if (file?.kind !== "md") return "";
    const doc = render(file.text!, true);
    doc.querySelectorAll<HTMLElement>("a[data-rel][data-path]").forEach((a) => {
      const path = a.dataset.path!;
      if (!path.startsWith("/") && !path.startsWith("~")) a.dataset.path = resolvePath(file.path, path);
      a.setAttribute("href", readerHref(repo, a.dataset.path!, back, null, Number(a.dataset.line) || null));
    });
    return doc.body.innerHTML;
  }, [file, repo, back]);
  const shown = file?.path ?? path;
  const asText = raw || file?.kind === "text";
  const inFrame = file?.kind === "html" && !raw;
  const find = (range: Range, quote: string): Source => ({ file: file!.path, lines: linesOf(file!, page!, range, quote) });
  return (
    <Dialog
      wide
      title={shown.slice(shown.lastIndexOf("/") + 1)}
      onClose={() => go(`#/${back}`)}
      foot={
        <>
          <button className="b" onClick={() => go(`#/${back}`)}>Close</button>
          <button className="b" onClick={() => navigator.clipboard?.writeText(shown).then(() => setCopied(true))}>{copied ? "Copied" : "Copy path"}</button>
          {(file?.kind === "md" || file?.kind === "html") && <button className="b" onClick={() => setRaw(!raw)}>{raw ? "Show as a page" : "Show as text"}</button>}
          {added > 0 && <span className="q" role="status">{plural(added, "comment")} added to your message</span>}
          <span className="q el" title={shown}>{file && `changed ${ago(now, file.mtime)}, `}{shown}</span>
        </>
      }
    >
      <div ref={setPage} data-agent={agent || undefined}>
        {error && <p className={error.code === 404 ? "q" : "bad"}>{error.code === 404 ? `Nothing to show: ${error.text}.` : `This file cannot be opened: ${error.text}`}</p>}
        {!file && !error && <p className="q">Loading</p>}
        {file && asText && file.text !== undefined && <Lines text={file.text} line={line} />}
        {file && !asText && file.kind === "md" && <article className="md page" dangerouslySetInnerHTML={{ __html: html }} />}
        {file && !asText && file.kind === "html" && <iframe className="page-frame" sandbox="allow-same-origin" title={shown} src={rawHref(repo, file.path)} onLoad={(e) => setFrame(e.currentTarget)} />}
        {file?.kind === "image" && <img className="pic" alt={shown} src={rawHref(repo, file.path)} />}
        {file?.kind === "binary" && <p className="q">This file is not text, so it is not shown.</p>}
        {file?.kind === "big" && <p className="q">This file is {Math.round(file.size / 1e6)} MB, too long to show here.</p>}
      </div>
      {file?.text !== undefined && <Commenter key={`${file.path} ${inFrame}`} id={`${repo} ${agent}`} agent={agent} root={inFrame ? frame : page} find={find} onAdd={() => setAdded((n) => n + 1)}
        later={agent ? ({ quote, source, why }) => saveQuote(repo, {
          agent, at: null, quote, why, on: "file" in source ? `the file ${source.file}${source.lines && `, lines ${source.lines}`}` : "", entry: null, session: null, side: false,
        }) : undefined} />}
    </Dialog>
  );
}
