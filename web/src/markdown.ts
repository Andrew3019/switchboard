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
  if (ok) {
    node.setAttribute("target", "_blank");
    node.setAttribute("rel", "noopener noreferrer");
  } else if (!href.endsWith(".md")) {
    node.removeAttribute("href");
  }
});

export function render(text: string): Document {
  const clean = DOMPurify.sanitize(marked.parse(text, { async: false }) as string, {
    FORBID_TAGS: ["style", "form", "input", "button", "textarea", "select"],
    FORBID_ATTR: ["style", "class", "id"],
  });
  const doc = new DOMParser().parseFromString(clean, "text/html");
  doc.querySelectorAll("li").forEach((li) => /^\s*[\u2610\u2611]/.test(li.textContent || "") && li.classList.add("box"));
  return doc;
}

/** Markdown from GitHub: pictures become links to `source`, and links that only work there go. */
export function renderFromGitHub(text: string, source: string): string {
  const doc = render(text);
  doc.querySelectorAll("a").forEach((a) => {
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
