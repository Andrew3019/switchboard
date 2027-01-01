import { useEffect, useRef, useState } from "react";
import { State, enc, post, taskName } from "./api";
import { putBefore, useDraft, useStored } from "./hooks";
import { saveTyped } from "./Later";
import { GrowWithPictures } from "./parts";

export type Pending = { id: string; repo: string; task: string; text: string; at: number; error?: string; back?: boolean };
export type From = { repo: string; task: string } | null;

export const NOT_STARTED = 10;
export const newKey = (repo: string) => `sb:${repo}:new`;
export const failed = (p: Pending, now: number) => Boolean(p.error) || now > p.at + NOT_STARTED;

/** What the New task box and the notifications both use. */
export function useStarts(repo: string) {
  const [pending, setPending] = useStored<Pending[]>(`${newKey(repo)}:pending`, []);
  const [held, setHeld] = useStored<From>(`${newKey(repo)}:from`, null);
  const [notSaved, setNotSaved] = useState<{ at: number; error: string } | null>(null);
  return { pending, setPending, held, setHeld, notSaved, setNotSaved };
}
export type Starts = ReturnType<typeof useStarts>;

export function NewTask({ state, from, focus, starts }: { state: State; from: From; focus: string | null; starts: Starts }) {
  const { pending, setPending, held, setHeld, setNotSaved } = starts;
  const now = state.now;
  const repo = state.repos[0].id;
  const key = newKey(repo);
  const [text, setText] = useDraft(key);
  const last = useRef(0);
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (focus) box.current?.focus();
  }, [focus]);

  const base = text && held ? held : from;
  const hint = state.repos[0].tasks.find(t => t.id === base?.task);

  const saved = new Set(state.repos.flatMap((r) => r.requests.map((x) => x.id)));
  const waiting = pending.filter((p) => !saved.has(p.id));
  useEffect(() => {
    const back = !text && waiting.find((p) => failed(p, now) && !p.back);
    if (back) write(back.text, { repo: back.repo, task: back.task });
    if (back || waiting.length !== pending.length) setPending(waiting.map((p) => (p === back ? { ...p, back: true } : p)));
  }, [state]);

  function write(next: string, startedFrom?: From) {
    if (!text && next) setHeld(startedFrom ?? { repo, task: hint?.id ?? "" });
    setText(next);
  }

  async function start() {
    if (!repo || Date.now() - last.current < 1000) return;
    last.current = Date.now();
    const p: Pending = { id: crypto.randomUUID(), repo, task: hint?.id ?? "", text, at: Math.floor(Date.now() / 1000) };
    setPending((all) => [p, ...all.filter((x) => !x.back)]);
    setText("");
    setHeld(null);
    const r = await post(`/api/new/${enc(repo)}/${p.id}/start`, { text: p.text, task: hint?.id });
    if (!r.ok) setPending((all) => all.map((x) => (x.id === p.id ? { ...x, error: r.error || "no answer" } : x)));
  }

  async function later() {
    if (Date.now() - last.current < 1000) return;
    last.current = Date.now();
    const words = text;
    setText("");
    const r = await saveTyped(repo, words, hint?.id ?? null);
    setNotSaved(r.ok ? null : { at: Date.now() / 1000, error: r.error || "no answer" });
    if (r.ok) setHeld(null);
    else putBefore(key, words);
  }

  return (
    <section className="card nt" aria-label="New task">
      <GrowWithPictures
        id="new-task"
        box={box}
        value={text}
        aria-label="What do you want done?"
        placeholder="What do you want done?"
        title={hint ? `sb is told you came from ${taskName(hint)}` : undefined}
        onChange={(e) => write(e.target.value)}
        send={() => text.trim() && start()}
      />
      <div className="bs">
        <button className={`b${text.trim() ? " p" : ""}`} disabled={!repo} onClick={(e) => (text.trim() || e.detail > 0) && start()}>
          {text.trim() ? "Start" : "Start empty agent"}
        </button>
        {text.trim() && <button className="b" disabled={!repo} onClick={later}>Save for later</button>}
      </div>
    </section>
  );
}
