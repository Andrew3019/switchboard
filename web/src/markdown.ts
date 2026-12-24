import DOMPurify from "dompurify";
import { Marked, Token, Tokens } from "marked";
import { safeUrl } from "./api";
import { refractor } from "./syntax";

const marked = new Marked({
  renderer: {
    checkbox({ checked }) {
      return checked ? "\u2611" : "\u2610";
    },
  },
});

DOMPurify.addHook("beforeSanitizeAttributes", (node) => {
  const lang = node.tagName === "CODE" && node.className.match(/^language-(\S+)$/);
  if (lang) node.setAttribute("data-lang", lang[1].toLowerCase());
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

type Run = { text: string; kinds: string[] };

/** Each piece of coloured code with the classes around it, outermost first. Code inside a string or a tag starts afresh. */
function runs(nodes: ReturnType<typeof refractor.highlight>["children"], kinds: string[] = []): Run[] {
  return nodes.flatMap((n) => {
    if (n.type === "text") return [{ text: n.value, kinds }];
    if (n.type !== "element") return [];
    const own = (n.properties.className as string[]).join(" ");
    return runs(n.children as typeof nodes, /\b(interpolation|script)\b/.test(own) ? [own] : [...kinds, own]);
  });
}

/** Null when the highlighter throws, as it does on markdown that holds a block named `extend`. */
function highlight(code: string, lang: string): Run[] | null {
  try {
    return runs(refractor.highlight(code, lang).children);
  } catch {
    return null;
  }
}

/** Colour the blocks that name a language. The text and the links in it stay as they are. */
function colourCode(doc: Document) {
  doc.querySelectorAll<HTMLElement>("pre > code[data-lang]").forEach((code) => {
    const lang = code.dataset.lang!;
    if (!refractor.registered(lang)) return;
    const left = highlight(code.textContent!, lang);
    if (!left) return;
    const walk = doc.createTreeWalker(code, NodeFilter.SHOW_TEXT);
    const texts: Text[] = [];
    while (walk.nextNode()) texts.push(walk.currentNode as Text);
    for (const node of texts) {
      const out = doc.createDocumentFragment();
      let rest = node.data;
      while (rest) {
        const run = left[0];
        const text = run.text.slice(0, rest.length);
        rest = rest.slice(text.length);
        run.text = run.text.slice(text.length);
        if (!run.text) left.shift();
        if (!run.kinds.length) {
          out.append(text);
          continue;
        }
        let into: Node = out;
        for (const kind of run.kinds) {
          const span = doc.createElement("span");
          span.className = kind;
          into = into.appendChild(span);
        }
        into.textContent = text;
      }
      node.replaceWith(out);
    }
  });
}

const MARKERS = /^\s*(?:(?:[-*+]|\d+[.)])\s+)*$/;
const height = (raw: string) => raw.split("\n").length - 1;

/** Put the lines each part is written on in `data-lines`, such as "4-7". A list has them on its items too. */
function markLines(el: Element, token: Token, first: number) {
  el.setAttribute("data-lines", `${first}-${first + height(token.raw.trimEnd())}`);
  if (token.type !== "list") return;
  (token as Tokens.List).items.forEach((item, i) => {
    const li = el.children[i];
    if (!li) return;
    markLines(li, item, first);
    const lists = [...li.children].filter((x) => x.matches("ul, ol"));
    const rows = item.raw.split("\n");
    let at = 0;
    for (const t of item.tokens.filter((t) => t.type === "list")) {
      const inner = lists.shift();
      const head = t.raw.split("\n")[0].trimEnd();
      const row = rows.findIndex((r, n) => n >= at && r.trimEnd().endsWith(head) && MARKERS.test(r.trimEnd().slice(0, -head.length)));
      if (!inner || row < 0) break;
      markLines(inner, t, first + row);
      at = row + height(t.raw.trimEnd()) + 1;
    }
    first += height(item.raw);
  });
}

/** Markdown as a page. With `lines`, each part says which lines of `text` it is from. */
export function render(text: string, lines = false): Document {
  const tokens = marked.lexer(text);
  const html = lines
    ? tokens.map((t, i) => marked.parser([t]).replace(/^<\w+/, `$& data-token="${i}"`)).join("")
    : marked.parser(tokens);
  const clean = DOMPurify.sanitize(html, {
    FORBID_TAGS: ["style", "form", "input", "button", "textarea", "select"],
    FORBID_ATTR: ["style", "class", "id"],
  });
  const doc = new DOMParser().parseFromString(clean, "text/html");
  const source = lines ? text.replace(/\r\n|\r/g, "\n") : "";
  let from = 0;
  if (lines) tokens.forEach((t, i) => {
    const start = source.indexOf(t.raw, from);
    if (start < 0) return;
    from = start + t.raw.length;
    const el = doc.querySelector(`[data-token="${i}"]`);
    if (el) markLines(el, t, height(source.slice(0, start)) + 1);
  });
  doc.querySelectorAll("li").forEach((li) => {
    const text = doc.createTreeWalker(li, NodeFilter.SHOW_TEXT);
    while (text.nextNode() && !text.currentNode.nodeValue!.trim());
    const found = text.currentNode.nodeValue?.match(/^\s*([\u2610\u2611])/);
    if (!found) return;
    li.classList.add("box");
    const box = doc.createElement("span");
    box.className = found[1] === "\u2611" ? "on" : "off";
    box.textContent = found[1];
    const rest = (text.currentNode as Text).splitText(found[0].length);
    rest.previousSibling!.replaceWith(box);
  });
  linkPaths(doc);
  colourCode(doc);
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
