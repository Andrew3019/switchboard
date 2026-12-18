import { useEffect, useMemo, useRef, useState } from "react";
import { HttpError, ago, enc, getJSON } from "./api";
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

/** A file in the repo, drawn in a window over the address it was opened from. */
export function Reader({ repo, path, back, agent, line, now }: { repo: string; path: string; back: string; agent: string; line: number | null; now: number }) {
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<{ code: number; text: string } | null>(null);
  const [raw, setRaw] = useState(false);
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    setFile(null);
    setError(null);
    getJSON<File>(`/api/file?repo=${enc(repo)}&path=${enc(path)}${agent ? `&agent=${enc(agent)}` : ""}`).then(setFile, (e) => setError({ code: e instanceof HttpError ? e.status : 0, text: e.message }));
  }, [repo, path, agent]);
  const html = useMemo(() => {
    if (file?.kind !== "md") return "";
    const doc = render(file.text!);
    doc.querySelectorAll<HTMLElement>("a[data-rel][data-path]").forEach((a) => {
      const path = a.dataset.path!;
      if (!path.startsWith("/") && !path.startsWith("~")) a.dataset.path = resolvePath(file.path, path);
      a.setAttribute("href", readerHref(repo, a.dataset.path!, back, null, Number(a.dataset.line) || null));
    });
    return doc.body.innerHTML;
  }, [file, repo, back]);
  const shown = file?.path ?? path;
  const asText = raw || file?.kind === "text";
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
          <span className="q el" title={shown}>{file && `changed ${ago(now, file.mtime)}, `}{shown}</span>
        </>
      }
    >
      <div data-agent={agent || undefined}>
        {error && <p className={error.code === 404 ? "q" : "bad"}>{error.code === 404 ? `Nothing to show: ${error.text}.` : `This file cannot be opened: ${error.text}`}</p>}
        {!file && !error && <p className="q">Loading</p>}
        {file && asText && file.text !== undefined && <Lines text={file.text} line={line} />}
        {file && !asText && file.kind === "md" && <article className="md page" dangerouslySetInnerHTML={{ __html: html }} />}
        {file && !asText && file.kind === "html" && <iframe className="page-frame" sandbox="allow-same-origin" title={shown} src={rawHref(repo, file.path)} />}
        {file?.kind === "image" && <img className="pic" alt={shown} src={rawHref(repo, file.path)} />}
        {file?.kind === "binary" && <p className="q">This file is not text, so it is not shown.</p>}
        {file?.kind === "big" && <p className="q">This file is {Math.round(file.size / 1e6)} MB, too long to show here.</p>}
      </div>
    </Dialog>
  );
}
