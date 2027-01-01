import { RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { HttpError, RepoState, getJSON } from "./api";
import { Look, Mode, ORIGINAL, READING, SPACES, TERMINAL, derive, markdownShades } from "./colours";

export function useTitle(title: string) {
  useEffect(() => {
    document.title = `${title} · switchboard`;
  }, [title]);
}

/** Read `url` now, every `ms`, and when the tab is shown again. The last answer for `id` stays after a failure. */
export function usePoll<T>(url: string | null, ms: number, id = url) {
  const [got, setGot] = useState<{ id: string | null; data: T } | null>(null);
  const [bad, setBad] = useState<{ id: string | null; error: HttpError | Error } | null>(null);
  const current = useRef(url);
  current.current = url;
  const load = useCallback(async () => {
    if (!url) return;
    try {
      const data = await getJSON<T>(url);
      if (current.current !== url) return;
      setGot({ id, data });
      setBad(null);
    } catch (e) {
      if (current.current === url) setBad({ id, error: e as Error });
    }
  }, [url, id]);
  useEffect(() => {
    const shown = () => document.visibilityState === "visible" && load();
    load();
    const t = setInterval(load, ms);
    document.addEventListener("visibilitychange", shown);
    return () => {
      clearInterval(t);
      document.removeEventListener("visibilitychange", shown);
    };
  }, [load, ms]);
  const error = bad?.id === id ? bad.error : null;
  return { data: url && got?.id === id ? got.data : null, error, missing: error instanceof HttpError && error.status === 404, load };
}

const ANSWER = "sb:answer:";

export const answerKey = (repo: string, question: number) => `${ANSWER}${repo}:${question}`;

/** Where the picked choice is kept, beside the note typed with it. */
export const pickKey = (repo: string, question: number) => `${answerKey(repo, question)}/pick`;

/** Write a draft from outside the box that shows it. */
export function putDraft(key: string, text: string) {
  localStorage.setItem(key, text);
  window.dispatchEvent(new CustomEvent("sb:draft", { detail: key }));
}

/** Put text back in a draft, above what was typed since. */
export const putBefore = (key: string, text: string) => putDraft(key, [text, localStorage.getItem(key)].filter(Boolean).join("\n\n"));

/** Text kept in the browser until it is sent. */
export function useDraft(key: string): [string, (text: string) => void] {
  const [text, setText] = useState(() => localStorage.getItem(key) || "");
  useEffect(() => {
    const put = (e: Event) => (e as CustomEvent<string>).detail === key && setText(localStorage.getItem(key) || "");
    window.addEventListener("sb:draft", put);
    return () => window.removeEventListener("sb:draft", put);
  }, [key]);
  return [
    text,
    (next) => {
      if (next) localStorage.setItem(key, next);
      else localStorage.removeItem(key);
      setText(next);
    },
  ];
}

/** Like useState, and kept in this browser. */
export function useStored<T>(key: string, first: T): [T, (next: T | ((was: T) => T)) => void] {
  const [value, setValue] = useState<T>(() => JSON.parse(localStorage.getItem(key) || "null") ?? first);
  useEffect(() => localStorage.setItem(key, JSON.stringify(value)), [key, value]);
  return [value, setValue];
}

/** Does this only work when it is typed in the agent's terminal? */
export const isCommand = (text: string) => /^\s*(\/[a-z][\w:-]*(\s|$)|!)/.test(text);

/** Forget the half-written answers to questions that have closed. */
export function dropClosedAnswers(repos: RepoState[]) {
  for (const r of repos.filter((r) => !r.error)) {
    const open = new Set([...r.questions, ...r.between].map((q) => answerKey(r.id, q.id)));
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(`${ANSWER}${r.id}:`) && !open.has(key.split("/")[0])) localStorage.removeItem(key);
    }
  }
}

/** Close something small that lies over the page on Esc, or on a press outside it. */
export function useDismiss(box: RefObject<HTMLElement>, close: () => void) {
  const latest = useRef(close);
  latest.current = close;
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      latest.current();
    };
    const press = (e: PointerEvent) => !box.current?.contains(e.target as Node) && latest.current();
    document.addEventListener("keydown", key, true);
    document.addEventListener("pointerdown", press, true);
    return () => {
      document.removeEventListener("keydown", key, true);
      document.removeEventListener("pointerdown", press, true);
    };
  }, [box]);
}

/** What Esc does on the page itself: not in a terminal being typed in, nor with a window open. */
export function useEscape(back: () => void) {
  const latest = useRef(back);
  latest.current = back;
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || document.querySelector("dialog[open]")) return;
      if (!(e.target as HTMLElement).closest?.(".screen.held")) latest.current();
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, []);
}

const GENERIC = ["system-ui", "serif", "sans-serif", "monospace", "ui-monospace", "ui-serif", "ui-sans-serif"];
const DARK = window.matchMedia("(prefers-color-scheme: dark)");

/** The theme and the picked colours, kept in this browser and painted on the page. */
export function useLook() {
  const [look, setLook] = useStored<Look>("sb:look", { theme: "auto", picks: ORIGINAL });
  const [dark, setDark] = useState(DARK.matches);
  useEffect(() => {
    const change = () => setDark(DARK.matches);
    DARK.addEventListener("change", change);
    return () => DARK.removeEventListener("change", change);
  }, []);
  const mode: Mode = look.theme === "auto" ? (dark ? "dark" : "light") : look.theme;
  useLayoutEffect(() => {
    const { style } = document.documentElement;
    const reading = { ...READING, ...look.reading };
    const shades = { ...derive(look.picks[mode], mode, reading.soft).shades, ...TERMINAL[mode] };
    const markdown = { ...markdownShades(look.markdown, shades, mode), ...SPACES[reading.space] };
    for (const [name, colour] of Object.entries({ ...shades, ...markdown })) style.setProperty(`--${name}`, colour);
    style.setProperty("--rs", `${reading.size}px`);
    const family = GENERIC.includes(reading.font) ? reading.font : `"${reading.font.replace(/["\\;]/g, "")}"`;
    style.setProperty("--rf", reading.font ? `${family}, var(--f)` : "var(--f)");
    style.colorScheme = mode;
  }, [look, mode]);
  return { look, setLook, mode };
}
