import { useCallback, useEffect, useRef, useState } from "react";
import { HttpError, RepoState, getJSON } from "./api";

export function useTitle(title: string) {
  useEffect(() => {
    document.title = `${title} · switchboard`;
  }, [title]);
}

/** Read `url` now, every `ms`, and when the tab is shown again. The last answer stays after a failure. */
export function usePoll<T>(url: string, ms: number) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<HttpError | Error | null>(null);
  const current = useRef(url);
  current.current = url;
  const load = useCallback(
    () =>
      getJSON<T>(url).then(
        (d) => {
          if (current.current !== url) return;
          setData(d);
          setError(null);
        },
        (e) => current.current === url && setError(e),
      ),
    [url],
  );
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
  return { data, error, missing: error instanceof HttpError && error.status === 404, load };
}

const ANSWER = "sb:answer:";

export const answerKey = (repo: string, question: number) => `${ANSWER}${repo}:${question}`;

/** Where the picked choice is kept, beside the note typed with it. */
export const pickKey = (repo: string, question: number) => `${answerKey(repo, question)}/pick`;

/** Text kept in the browser until it is sent. */
export function useDraft(key: string): [string, (text: string) => void] {
  const [text, setText] = useState(() => localStorage.getItem(key) || "");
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

const typedKey = (repo: string, name: string) => `sb:typed:${repo}:${name}`;

/** Leave text for the agent's page to type into its terminal. */
export const leaveTyped = (repo: string, name: string, text: string) =>
  sessionStorage.setItem(typedKey(repo, name), text);

export function takeTyped(repo: string, name: string): string {
  const text = sessionStorage.getItem(typedKey(repo, name)) || "";
  sessionStorage.removeItem(typedKey(repo, name));
  return text;
}

/** Forget the half-written answers to questions that have closed. */
export function dropClosedAnswers(repos: RepoState[]) {
  for (const r of repos.filter((r) => !r.error)) {
    const open = new Set([...r.questions, ...r.between].map((q) => answerKey(r.id, q.id)));
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(`${ANSWER}${r.id}:`) && !open.has(key.split("/")[0])) localStorage.removeItem(key);
    }
  }
}
