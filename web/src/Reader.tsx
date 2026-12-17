import { useEffect, useMemo, useState } from "react";
import { enc, getJSON, safeUrl, ago } from "./api";
import { useTitle } from "./hooks";
import { render } from "./markdown";
import { readerHref } from "./parts";

type File = { path: string; text: string; mtime: number };

function dirname(p: string): string {
  return p.slice(0, p.lastIndexOf("/"));
}

function resolvePath(base: string, rel: string): string {
  const parts = (rel.startsWith("/") ? rel : `${dirname(base)}/${rel}`).split("/");
  const out: string[] = [];
  for (const s of parts) {
    if (s === "..") out.pop();
    else if (s && s !== ".") out.push(s);
  }
  return "/" + out.join("/");
}

export function Reader({ repo, path, back, now }: { repo: string; path: string; back: string; now: number }) {
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [raw, setRaw] = useState(false);
  const [copied, setCopied] = useState(false);
  useTitle(path.slice(path.lastIndexOf("/") + 1));

  useEffect(() => {
    setFile(null);
    setError(null);
    getJSON<File>(`/api/file?repo=${enc(repo)}&path=${enc(path)}`).then(setFile, (e) => setError(e.message));
  }, [repo, path]);

  const html = useMemo(() => {
    if (!file) return "";
    const doc = render(file.text);
    doc.querySelectorAll("a[href$='.md']").forEach((a) => {
      const href = a.getAttribute("href") || "";
      if (!safeUrl(href)) a.setAttribute("href", readerHref(repo, resolvePath(path, href), back));
    });
    return doc.body.innerHTML;
  }, [file, repo, path, back]);

  return (
    <main className="reader">
      <div className="row baseline">
        <a href={`#/${back}`} className="btn">{back.startsWith("task") ? "Back to the task" : "Back to the question"}</a>
        <span className="mono small muted wrap">{repo} · {path}</span>
        {file && <span className="small muted">changed {ago(now, file.mtime)}</span>}
        <span className="push" />
        <button
          className="btn"
          onClick={() => {
            navigator.clipboard?.writeText(path).then(() => setCopied(true));
          }}
        >
          {copied ? "Copied" : "Copy path"}
        </button>
        <button className="btn" onClick={() => setRaw(!raw)}>{raw ? "Show rendered" : "Show raw"}</button>
      </div>
      {error && <div className="card md err-msg">Cannot open this file: {error}</div>}
      {file && (raw ? (
        <pre className="card md raw">{file.text}</pre>
      ) : (
        <article className="card md" dangerouslySetInnerHTML={{ __html: html }} />
      ))}
    </main>
  );
}
