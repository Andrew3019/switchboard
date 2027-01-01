export type Option = { label: string; detail: string | null; recommended: boolean };
export type Link = { title: string | null; target: string; kind: "url" | "file" };
export type Parts = {
  about?: string | null;
  context?: string | null;
  message?: string | null;
  catch_up?: string | null;
  blocked?: string | null;
  options?: Option[];
  links?: Link[];
};

export type Node = {
  name: string;
  parent: string | null;
  depth: number;
  role: string;
  state: string;
  derived: string | null;
  display: string | null;
  gone: boolean;
  finished: boolean;
  last_activity: number | null;
  created_at: number;
  branch: string | null;
  about: string | null;
  question: { id: number; target: string; body: string; created_at: number } | null;
  done: { text: string | null; at: number } | null;
  menu: boolean;
  herdr: string | null;
  your_turn?: string | null;
  folder?: string | null;
  closed?: boolean;
  deleted?: boolean;
};

export type PR = {
  number: number;
  title: string;
  url: string;
  branch: string;
  draft: boolean;
  review: string;
  checks: string | null;
  created_at: string;
};

export type PRName = { url: string; title: string | null; number: number };

export type Question = {
  id: number;
  asker: string;
  target: string;
  body: string;
  created_at: number;
  escalated_at: number | null;
  escalated_from: string | null;
  last_reply_at: number | null;
  parts: Parts | null;
  task_id: string | null;
  task_title: string | null;
  prs: PRName[];
  /** It asks whether to merge `prs`, so approving them answers it. */
  merge: boolean;
  tree: Node[];
  request?: string;
};

export type Job = {
  destination?: string;
  n: number;
  state: string;
  lead: string;
  task: { id: string; title: string | null } | null;
  tail: string;
  detail: string | null;
  can: ("retry" | "send" | "undo")[];
  undo_until: number | null;
  links: string[];
};

export type Request = {
  id: string;
  at: number;
  text: string;
  /** The agent that wrote the text, when a person told it to start the task. */
  by: string | null;
  state: "starting" | "asking" | "failed" | "done";
  note: string | null;
  can: ("retry" | "worker" | "task")[];
  jobs: Job[];
  question: { id: number; body: string } | null;
};

export type Stage = "Clarifying" | "Investigating" | "Building" | "In review" | "Merge ready" | "Merging" | "Done";

export type Entry = {
  id: number;
  at: number;
  kind: "update" | "stage" | "question" | "report" | "event" | "asked";
  text: string | null;
  more: string | null;
  stage: Stage | null;
  answer: string | null;
  helper: boolean;
  pr: PRName | null;
  agent: string | null;
  named: boolean;
};

/** One entry of the timeline by branch. `stage` is the one its branch had then, and `now` says it began there, with the `model` that works at it. */
export type Row = {
  id: number;
  at: number;
  kind: "update" | "stage" | "question" | "report" | "event" | "asked" | "made" | "created";
  text: string | null;
  more: string | null;
  agent: string | null;
  stage?: Stage | null;
  now?: boolean;
  model?: string | null;
  helper: boolean;
  state?: "waiting" | "answered" | "withdrawn" | null;
  pr?: PRName | null;
};

export type BranchBox = {
  id: number;
  at: number;
  kind: "branch";
  branch: string;
  made: boolean;
  title: string;
  stage: Stage | null;
  pr: (PRName & { state: "open" | "merged" | "closed"; ended_at: number | null }) | null;
  rows: Row[];
};

export type TimelineItem = Row | BranchBox;

export type TaskPR = Partial<PR> & {
  url: string;
  number: number;
  title: string | null;
  state: "open" | "merged" | "closed";
  ended_at: number | null;
  unchecked: boolean;
  stage?: Stage | null;
  stage_at?: number | null;
  stage_assumed?: boolean;
  no_summary: boolean;
  approved_at?: number | null;
};

export type Task = {
  id: string;
  title: string | null;
  created_at: number;
  finished: boolean;
  finished_at: number | null;
  unchecked: boolean;
  activity: "needs you" | "working" | "stuck" | "idle" | "finished";
  prs: TaskPR[];
  asking: number;
  newest: Entry | null;
  stage: {
    stage: Stage | null;
    at: number | null;
    assumed: boolean;
    counts: { stage: Stage; n: number }[];
    latest: { stage: Stage; at: number | null; assumed: boolean }[];
  } | null;
};

export type FullTask = Omit<Task, "asking" | "newest"> & {
  nodes: Node[];
  mains: string[];
  issues: { target: string; title: string | null }[];
  files: { target: string; title: string | null }[];
  questions: Question[];
  timeline: TimelineItem[];
  older: number;
};

export type Pull = {
  url: string;
  number?: number;
  title?: string | null;
  state?: "open" | "merged" | "closed";
  ended_at?: number | null;
  task: { id: string; title: string | null } | null;
  ours: boolean;
  stage?: Stage | null;
  stage_at?: number | null;
  stage_assumed?: boolean;
  timeline?: Row[];
  to?: string | null;
  choices?: string[];
  questions: Question[];
  approval?: { at: number; head: string; to: string; read: boolean } | null;
  /** The merge `sb` is making now, or waiting on checks for. */
  merging?: { at: number; head: string; by: string; to: string } | null;
  agent: Node | null;
  others: TaskPR[];
};

export type GitHub = {
  number: number;
  title: string;
  url: string;
  state: "open" | "merged" | "closed";
  ended_at: number | null;
  draft: boolean;
  author: string | null;
  branch: string;
  base: string;
  head: string;
  files: number;
  added: number;
  removed: number;
  mergeable: string;
  checks: { name: string; result: "passing" | "failing" | "skipped" | "running"; url: string | null }[];
  comment: { text: string; url: string } | null;
  comment_error: string | null;
  body: string;
  commits: number[];
};

export type GitHubRead = {
  github: GitHub | null; at: number | null; error: string | null; missing: boolean;
  /** What would keep the task open after this merge. Empty when nothing would. */
  closing?: { in_the_way: string[]; last: boolean } | null;
};

export type TaskName = Pick<Task, "id" | "title" | "finished" | "stage" | "activity">;

export type Mode = "discussion" | "hands-free";

export type AgentFull = {
  name: string;
  created_at: number;
  role: string | null;
  parent: string | null;
  about: string | null;
  branch: string | null;
  folder: string | null;
  closed: boolean;
  closed_at: number | null;
  deleted: boolean;
  gone: boolean;
  menu: boolean;
  herdr: string | null;
  derived: string | null;
  your_turn: string | null;
  mode: Mode;
  finished: boolean;
  waiting: { id: number; text: string; at: number }[];
  can_return: boolean;
  /** How full its conversation is, in tokens. `estimate` when it was started without a set limit. */
  context: { tokens: number; limit: number; compactions: number; estimate: boolean; warn: boolean } | null;
  refresh: Refresh | null;
  can_refresh: boolean;
  /** The conversations it has left, oldest first. */
  earlier: { id: string; at: number }[];
  side_chat: boolean;
  can_side_chat: boolean;
  worktree_gone: boolean;
  branch_left: boolean;
};

export type LinePick = "yes" | "change" | "no" | "close";

export type HandoffLine = {
  id: string;
  section: string;
  text: string;
  /** The part of the text the agent wrote. */
  own: string;
  kind: "item" | "child" | "question" | "fact";
  mark: "changed" | "new" | null;
  was: string | null;
  asked: string | null;
  refused: string | null;
  pick: LinePick | null;
};

/** The refresh of an agent's context that is going on, or the last one when it failed. */
export type Refresh = {
  state: "writing" | "review" | "swapping" | "waiting" | "unconfirmed" | "failed";
  error: string | null;
  round: number;
  outdated: boolean;
  preparing: boolean;
  /** Its turn ended and it handed nothing in, or closing the children stopped half way. */
  stopped: boolean;
  lines: HandoffLine[];
  closing: string[];
  removed: { text: string; pick: LinePick }[];
  blockers: string[];
  cleared: boolean;
  resume: string | null;
};

/** One entry of a conversation. A `result` belongs to the `step` with the same `step` id. */
export type Talk = {
  id: string;
  at: number | null;
  kind: "user" | "agent" | "step" | "result" | "note" | "unknown";
  text?: string | null;
  title?: string;
  from?: string | null;
  message?: number;
  step?: string;
  tool?: string;
  input?: Record<string, string>;
  failed?: boolean;
};

export type Term = {
  id: string;
  repo: string | null;
  name: string;
  folder: string;
  worktree: string;
  main: boolean;
  tasks: string[];
  finished: { id: string; title: string | null } | null;
  agent: string | null;
  state: string | null;
  running: string | null;
  /** What it printed last. Only the Terminals page asks for it. */
  last?: string[];
};

export type Herdr = {
  running: boolean;
  boot: number | null;
  inside: boolean;
  agents: { repo: string; name: string; state: "lost" | "waiting" | "coming back" | "back" | "failed"; error: string | null }[];
};

export type Stuck = {
  created_at: number;
  name: string;
  gone: boolean;
  idle: number | null;
  unread: number;
  last_activity: number | null;
  task: { id: string; title: string | null } | null;
};

/** A note in Later. `rev` goes up with every change of its words. */
export type Later = {
  id: string;
  title: string;
  /** Plain text by part. One that is missing or empty is not shown. */
  parts: Partial<Record<"what" | "asked" | "known" | "list" | "decided" | "stands", string>>;
  questions: { ask: string; answer: string }[];
  at: number;
  kept: boolean;
  suggested: boolean;
  /** The copy is writing or changing it, so nobody else may. */
  writing: boolean;
  rev: number;
  /** How often a change was asked for, and what was asked when the last one failed. */
  changes: number;
  unchanged: string | null;
  agent: string | null;
  agent_at: number | null;
  task: string | null;
  /** The message it was selected in. */
  entry: string | null;
  files: { kind: "conversation" | "file" | "link" | "code"; name: string; line: string; path?: string; url?: string; shown?: string; main?: boolean }[];
};

export type RepoState = {
  later: Later[];
  /** What was done last in Later. `undo` says what pressing Undo takes back. */
  later_line: { id: string; at: number; lead: string; title: string; tail: string; undo: "saved" | "changed" | "removed" | "started" | null } | null;
  trees?: Record<string, Node[]>;
  working: number;
  id: string;
  name: string;
  checkout: string;
  error?: string;
  status_error?: string | null;
  pr_error?: string | null;
  comment_errors?: string[];
  tasks: Task[];
  no_task: PR[];
  questions: Question[];
  requests: Request[];
  between: Question[];
  stuck: Stuck[];
  turns: { name: string; said: string; created_at: number; last_activity: number | null; task: { id: string; title: string | null } | null }[];
  menus: { name: string; created_at: number; last_activity: number | null; task: { id: string; title: string | null } | null }[];
  dispatchers: Node[];
};

export type State = { now: number; repos: RepoState[]; herdr: Herdr };

export type Result = {
  repo?: string;
  ok: boolean;
  error?: string | null;
  name?: string;
  result?: unknown;
  id?: string;
  text?: string;
  url?: string;
  running?: string | null;
  stopped?: boolean;
  changed?: unknown;
};

export class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export async function getJSON<T>(url: string): Promise<T> {
  const r = await fetch(url, { credentials: "same-origin" });
  const body = await r.json().catch(() => ({ error: `HTTP ${r.status}` }));
  if (!r.ok) throw new HttpError(r.status, body.error || `HTTP ${r.status}`);
  return body as T;
}

/** `last` is for a page that is closing: the call goes on without it. */
export async function post(url: string, body: object = {}, last = false): Promise<Result> {
  try {
    const r = await fetch(url, {
      keepalive: last,
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const out = await r.json().catch(() => ({ ok: false, error: `HTTP ${r.status}` }));
    if (!r.ok) return { ok: false, error: out.error || `HTTP ${r.status}` };
    return out as Result;
  } catch (e) {
    return { ok: false, error: String(e) };
  }
}

export const enc = encodeURIComponent;

export const thousands = (n: number) => `${Math.round(n / 1000)}k`;

export const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

export const taskHref = (repo: string, id: string, tab?: string, question?: number) =>
  `#/task?repo=${enc(repo)}&id=${enc(id)}${tab ? `&tab=${tab}` : ""}${question ? `&q=${question}` : ""}`;

export const laterHref = (repo: string, id: string) => `#/later?repo=${enc(repo)}&id=${enc(id)}`;

export const pullHref = (repo: string, url: string, tab?: string) =>
  `#/pr?repo=${enc(repo)}&url=${enc(url)}${tab ? `&tab=${tab}` : ""}`;

export function taskName(t: { id: string; title: string | null }): string {
  return t.title || `Untitled task ${t.id}`;
}

export function ago(now: number, then: number | null | undefined): string {
  if (!then) return "never";
  return now - then < 60 ? "just now" : `${span(now - then)} ago`;
}

export function span(sec: number): string {
  const m = Math.floor(Math.max(0, sec) / 60);
  if (!m) return "now";
  if (m < 60) return `${m} min`;
  const h = Math.floor(m / 60);
  return h < 48 ? `${h} h` : `${Math.floor(h / 24)} days`;
}

export function safeUrl(target: string): string | null {
  try {
    const u = new URL(target);
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}
