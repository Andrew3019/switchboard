import DOMPurify from "dompurify";
import { Marked } from "marked";
import { safeUrl } from "./api";

const marked = new Marked({
  renderer: {
    checkbox({ checked }) {
      return checked ? "\u2611" : "\u2610";
    },
  },
});

DOMPurify.addHook("afterSanitizeAttributes", (node) => {
  if (node.tagName !== "A") return;
  const href = node.getAttribute("href") || "";
  if (href.startsWith("#")) return;
  const ok = safeUrl(href);
  const file = !ok && href.match(LINKED);
  if (ok) {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer");
  } else if (file) {
    let path = file[1];
    try {
      path = decodeURI(path);
    } catch {
      path = file[1];
    }
    node.setAttribute("href", pathHref(path, file[2] ? Number(file[2]) : null));
    node.setAttribute("data-path", path);
    node.setAttribute("data-rel", "1");
    if (file[2]) node.setAttribute("data-line", file[2]);
  } else {
    node.removeAttribute("href");
  }
});

const PATH = /(?<![\w.\/:~@=?#&%-])(~?\/(?:[\w.@+-]+\/)+(?:[\w.@+-]*[\w@+-])?|(?:(?:\.{1,2}|[\w.@+-]*[\w@+-])\/)+[\w.@+-]*\.[A-Za-z]\w*)(?::(\d+))?(?![\w\/@+-]|\.\w)/g;
const LINKED = /^([^:?#]+?)(?::(\d+))?$/;

/** Where a file path written in text sits in it: `[start, end, path, line]` for each one. */
export function findPaths(text: string): [number, number, string, number | null][] {
  return [...text.matchAll(PATH)].map((m) => [m.index!, m.index! + m[0].length, m[1], m[2] ? Number(m[2]) : null]);
}

/** A link that opens a written path in the file pop-up of whatever page it is on. */
export const pathHref = (path: string, line: number | null) =>
  `#/read?path=${encodeURIComponent(path)}${line ? `&line=${line}` : ""}`;

function linkPaths(doc: Document) {
  const walk = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
  const texts: Text[] = [];
  while (walk.nextNode()) if (!walk.currentNode.parentElement?.closest("a")) texts.push(walk.currentNode as Text);
  for (const node of texts) {
    const text = node.data;
    const found = findPaths(text);
    if (!found.length) continue;
    const out = doc.createDocumentFragment();
    let from = 0;
    for (const [start, end, path, line] of found) {
      out.append(text.slice(from, start));
      const a = doc.createElement("a");
      a.href = pathHref(path, line);
      a.dataset.path = path;
      if (line) a.dataset.line = String(line);
      a.textContent = text.slice(start, end);
      out.append(a);
      from = end;
    }
    out.append(text.slice(from));
    node.replaceWith(out);
  }
}

export function render(text: string): Document {
  const clean = DOMPurify.sanitize(marked.parse(text, { async: false }) as string, {
    FORBID_TAGS: ["style", "form", "input", "button", "textarea", "select"],
    FORBID_ATTR: ["style", "class", "id"],
  });
  const doc = new DOMParser().parseFromString(clean, "text/html");
  doc.querySelectorAll("li").forEach((li) => /^\s*[\u2610\u2611]/.test(li.textContent || "") && li.classList.add("box"));
  linkPaths(doc);
  return doc;
}

/** Markdown from GitHub: pictures become links to `source`, and links that only work there go. */
export function renderFromGitHub(text: string, source: string): string {
  const doc = render(text);
  doc.querySelectorAll("a:not([data-path]), a[data-rel]").forEach((a) => {
    a.removeAttribute("data-path");
    if (!safeUrl(a.getAttribute("href") || "")) a.removeAttribute("href");
  });
  doc.querySelectorAll("img, video, audio, picture").forEach((pic) => {
    const name = `Picture on GitHub${pic.getAttribute("alt") ? `: ${pic.getAttribute("alt")}` : ""}`;
    if (pic.closest("a")) return pic.replaceWith(name);
    const a = doc.createElement("a");
    a.href = source;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    a.textContent = name;
    pic.replaceWith(a);
  });
  return doc.body.innerHTML;
}

export function openBoxes(text: string): string[] {
  return [...text.matchAll(/^\s*(?:[-*+]|\d+[.)])\s+\[ \]\s+(.+)$/gm)].map((m) => m[1]);
}

export const hasBoxes = (text: string) => /^\s*(?:[-*+]|\d+[.)])\s+\[[ xX]\]\s/m.test(text);

/** What a comment says under one of its `##` headings. */
export function section(text: string, heading: string): string {
  const all = text.split(/^##\s+/m);
  return all.find((s) => s.toLowerCase().startsWith(heading.toLowerCase()))?.slice(heading.length).trim() ?? "";
}
