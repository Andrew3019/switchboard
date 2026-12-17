import { useEffect, useMemo, useState } from "react";
import { ago, enc, getJSON, safeUrl } from "./api";
import { render } from "./markdown";
import { readerHref } from "./parts";
import { go } from "./route";
import { Dialog } from "./Window";

type File = { path: string; text: string; mtime: number };

function resolvePath(base: string, rel: string): string {
  const parts = (rel.startsWith("/") ? rel : `${base.slice(0, base.lastIndexOf("/"))}/${rel}`).split("/");
  const out: string[] = [];
  for (const s of parts) {
    if (s === "..") out.pop();
    else if (s && s !== ".") out.push(s);
  }
  return "/" + out.join("/");
}

/** A linked `.md` file, drawn as a page in a window over the address it was opened from. */
export function Reader({ repo, path, back, now }: { repo: string; path: string; back: string; now: number }) {
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [raw, setRaw] = useState(false);
  const [copied, setCopied] = useState(false);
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
    <Dialog
      wide
      title={path.slice(path.lastIndexOf("/") + 1)}
      onClose={() => go(`#/${back}`)}
      foot={
        <>
          <button className="b" onClick={() => go(`#/${back}`)}>Close</button>
          <button className="b" onClick={() => navigator.clipboard?.writeText(path).then(() => setCopied(true))}>{copied ? "Copied" : "Copy path"}</button>
          <button className="b" onClick={() => setRaw(!raw)}>{raw ? "Show as a page" : "Show as text"}</button>
          <span className="q el" title={path}>{file && `changed ${ago(now, file.mtime)}, `}{path}</span>
        </>
      }
    >
      {error && <p className="bad">This file cannot be opened: {error}</p>}
      {!file && !error && <p className="q">Loading</p>}
      {file && (raw ? <pre className="raw">{file.text}</pre> : <article className="md page" dangerouslySetInnerHTML={{ __html: html }} />)}
    </Dialog>
  );
}
