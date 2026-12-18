import { KeyboardEvent, PointerEvent, useEffect, useMemo, useRef, useState } from "react";
import { RepoState, Task } from "./api";
import { useStored } from "./hooks";

type Order = { repos: string[]; tasks: Record<string, string[]>; folded: string[] };
export type Group = { repo: RepoState; tasks: Task[]; folded: boolean };

const HOLD_MS = 350;
const STARTS_AFTER = 6;
const EDGE = 28;
const SCROLL_BY = 14;

const key = (r: RepoState) => r.checkout;

/** The stored order with what is gone taken out and what is new at the end, oldest first. */
function tidy(order: Order, repos: RepoState[]): Order {
  const tasks = { ...order.tasks };
  for (const r of repos.filter((r) => !r.error)) {
    const open = r.tasks.filter((t) => !t.finished).sort((a, b) => a.created_at - b.created_at).map((t) => t.id);
    const kept = (order.tasks[key(r)] ?? []).filter((id) => open.includes(id));
    tasks[key(r)] = [...kept, ...open.filter((id) => !kept.includes(id))];
  }
  return { ...order, repos: [...order.repos, ...repos.map(key).filter((k) => !order.repos.includes(k))], tasks };
}

const shifted = (list: string[], id: string, by: number) => {
  const out = list.filter((x) => x !== id);
  out.splice(Math.max(0, Math.min(out.length, list.indexOf(id) + by)), 0, id);
  return out;
};

/** A person's own order of repos and tasks, kept in this browser, and the dragging that changes it. */
export function useOrder(live: RepoState[]) {
  const [stored, setStored] = useStored<Order>(`sb:${live[0].id}:order`, { repos: [], tasks: {}, folded: [] });
  const [dragging, setDragging] = useState<string | null>(null);
  const still = useRef(live);
  if (!dragging) still.current = live;
  const repos = still.current;
  const order = useMemo(() => tidy(stored, repos), [stored, repos]);
  const now = useRef(order);
  now.current = order;
  useEffect(() => {
    if (!dragging && JSON.stringify(order) !== JSON.stringify(stored)) setStored(order);
  }, [order, dragging]);

  const here = order.repos.filter((k) => repos.some((r) => key(r) === k));
  const groups: Group[] = here.map((k) => {
    const repo = repos.find((r) => key(r) === k)!;
    return {
      repo,
      tasks: (order.tasks[k] ?? []).flatMap((id) => repo.tasks.find((t) => t.id === id && !t.finished) ?? []),
      folded: order.folded.includes(k) || Boolean(dragging?.startsWith("repo ")),
    };
  });

  const rowOf = (list: Element, id: string) => list.querySelector(`[data-drag="${CSS.escape(id)}"]`);
  /** What a row can trade places with: the tasks of its repo, or the repos this list draws. */
  const siblings = (list: Element, r: RepoState, task?: string) =>
    (task ? now.current.tasks[key(r)] : now.current.repos).filter((x) => rowOf(list, task ? name(r, x) : `repo ${x}`));
  function move(list: Element, r: RepoState, task: string | undefined, by: number) {
    const was = now.current;
    const around = siblings(list, r, task);
    const next = shifted(around, task ?? key(r), by);
    const placed = (all: string[]) => all.map((x) => (around.includes(x) ? next[around.indexOf(x)] : x));
    now.current = task
      ? { ...was, tasks: { ...was.tasks, [key(r)]: placed(was.tasks[key(r)]) } }
      : { ...was, repos: placed(was.repos) };
    setStored(now.current);
  }

  const name = (r: RepoState, task?: string) => (task ? `task ${key(r)} ${task}` : `repo ${key(r)}`);

  function press(e: PointerEvent<HTMLElement>, r: RepoState, task?: string) {
    if (e.button || (e.target as HTMLElement).closest("[data-still]")) return;
    const list = e.currentTarget.closest<HTMLElement>("[data-list]")!;
    const touch = e.pointerType !== "mouse";
    const from = e.clientY;
    const id = task ?? key(r);
    let on = false;
    const start = () => {
      on = true;
      setDragging(name(r, task));
    };
    const hold = touch ? window.setTimeout(start, HOLD_MS) : 0;
    const drag = (m: globalThis.PointerEvent) => {
      if (!on) {
        if (Math.abs(m.clientY - from) <= STARTS_AFTER) return;
        if (touch) return end();
        return start();
      }
      const around = list.getBoundingClientRect();
      if (m.clientY > around.bottom - EDGE) list.scrollTop += SCROLL_BY;
      else if (m.clientY < around.top + EDGE) list.scrollTop -= SCROLL_BY;
      const ids = siblings(list, r, task);
      const rows = ids.map((x) => rowOf(list, task ? name(r, x) : `repo ${x}`)!.getBoundingClientRect());
      const under = rows.findIndex((b) => m.clientY < b.bottom);
      const by = (under < 0 ? ids.length - 1 : under) - ids.indexOf(id);
      if (by) move(list, r, task, by);
    };
    const still = (t: TouchEvent) => on && t.preventDefault();
    const end = () => {
      clearTimeout(hold);
      window.removeEventListener("pointermove", drag);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
      window.removeEventListener("touchmove", still);
      if (!on) return;
      setDragging(null);
      const swallow = (c: MouseEvent) => {
        c.preventDefault();
        c.stopPropagation();
      };
      window.addEventListener("click", swallow, true);
      setTimeout(() => window.removeEventListener("click", swallow, true), 50);
    };
    window.addEventListener("pointermove", drag);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
    window.addEventListener("touchmove", still, { passive: false });
  }

  return {
    groups,
    dragging,
    fold: (r: RepoState) =>
      setStored({ ...order, folded: order.folded.includes(key(r)) ? order.folded.filter((k) => k !== key(r)) : [...order.folded, key(r)] }),
    /** What a row needs to be dragged, or moved with Option and the arrow keys. */
    row: (r: RepoState, task?: string) => ({
      "data-drag": name(r, task),
      "data-lift": dragging === name(r, task) || undefined,
      draggable: false,
      onPointerDown: (e: PointerEvent<HTMLElement>) => press(e, r, task),
      onKeyDown: (e: KeyboardEvent<HTMLElement>) => {
        if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
        e.preventDefault();
        move(e.currentTarget.closest("[data-list]")!, r, task, e.key === "ArrowUp" ? -1 : 1);
      },
    }),
  };
}

export type Ordering = ReturnType<typeof useOrder>;
