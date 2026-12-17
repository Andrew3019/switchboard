"""Stages and the timeline: how far a task is, and what happened on the way.

A pull request's stage is saved on its `task_prs` row. A main agent's own work, which has no
pull request yet, has the stage its latest event set. A task shows whichever is furthest
behind. The timeline is a filtered read of `events`; nothing here is a second copy of it.
"""

from __future__ import annotations

import bisect
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

from . import store, tasks

STAGES = {
    "Clarifying": "Working out what is being asked.",
    "Investigating": "Reading, measuring or designing. Waiting for approval of a design counts.",
    "Building": "Making the change and checking it.",
    "In review": "A fresh agent is reading it.",
    "Merge ready": "Review passed. Only Andrew's checks and Andrew's yes are left.",
    "Done": "Merged, or the report was delivered.",
}
RANK = {s: n for n, s in enumerate(STAGES)}
FIRST, ASSUMED, DONE = "Clarifying", "Building", "Done"

STARTED = "stage_started"       # a main agent's own work began, or it became a main agent
SPAWNED = "stage_set"           # the stage a main agent named when it started a helper
UPDATE = "update"
YOU_ASKED = "you_asked"         # the text a person typed to `sb new`, as it reached a task
APPROVED, TAKEN_BACK = "merge_approved", "merge_taken_back"
_SETS = (UPDATE, SPAWNED, "question_asked", "done", "done_repeated")
_READ = _SETS + (STARTED, "question_escalated", "question_answered", "pr_linked",
                 "pr_claimed", "pr_renamed", "pr_merged", "pr_closed", "pr_reopened",
                 "task_closed", "task_reopened", APPROVED, TAKEN_BACK, YOU_ASKED)
SENTENCE_MAX = 300


class Refused(ValueError):
    """A command that did nothing, because it needs a stage or a pull request named."""


def parse(value: str) -> str:
    """The stage somebody typed, in its one spelling."""
    said = re.sub(r"[\s_-]+", " ", value).strip().lower()
    for stage in STAGES:
        if stage.lower() == said:
            return stage
    raise Refused(f"there is no stage {value!r}. Nothing was sent, saved or started. {_six()}")


def _six() -> str:
    return ("Name one of these six with --stage, for example --stage \"In review\":\n"
            + "\n".join(f"  {s:14} {what}" for s, what in STAGES.items()))


def ready(db: sqlite3.Connection) -> bool:
    """Has this store been given the stage columns yet?"""
    return "posted" in store._columns(db, "task_prs")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def mains(found: list[dict]) -> set[tuple]:
    """The main agents among a task's members: those whose parent is not in the same task."""
    live = {m["name"] for m in found if not m["deleted"]}
    every = {m["name"] for m in found}
    return {(m["name"], m["spawn"]) for m in found
            if m["parent"] not in (every if m["deleted"] else live)}


def counts(pr) -> bool:
    """Does this pull request have a stage? Not when somebody else opened it."""
    return pr["ours"] != 0


def first_sentence(text: str) -> str:
    said = re.split(r"(?<=[.!?])\s+(?=\S)", " ".join(text.split()), maxsplit=1)[0]
    return said if len(said) <= SENTENCE_MAX else said[:SENTENCE_MAX - 1].rstrip() + "…"


class History:
    """One read of the event log, as stages and timelines.

    An agent's events belong to the task its spawn last joined and a pull request's to the
    task it is in now, so work that was moved keeps its history.
    """

    def __init__(self, db: sqlite3.Connection, agents: Optional[dict] = None):
        self.agents = tasks.members(db) if agents is None else agents
        self.home: dict[tuple, str] = {}
        self.mains: set[tuple] = set()
        spawns: dict[str, list[int]] = {}
        for tid, found in self.agents.items():
            self.mains |= mains(found)
            for m in found:
                self.home[(m["name"], m["spawn"])] = tid
                if m["spawn"]:
                    spawns.setdefault(m["name"], []).append(m["spawn"])
        self._spawns = {n: sorted(ids) for n, ids in spawns.items()}
        self.prs = {r["url"].lower(): r for r in db.execute(
            "SELECT * FROM task_prs WHERE task_id IS NOT NULL")}
        self._into = dict(db.execute("SELECT id, moved_to FROM tasks").fetchall())
        self.own: dict[tuple, Optional[dict]] = {}
        self.asked_on: dict[int, list[str]] = {}
        self.linkers: dict[str, Optional[tuple]] = {}
        self.approvals: dict[str, dict] = {}
        self._task: dict[str, list[dict]] = {}
        self._pr: dict[str, list[dict]] = {}
        self._read(db)

    def life(self, name: str, at: int) -> tuple:
        """The spawn of `name` that an event with this id belongs to."""
        ids = self._spawns.get(name, [])
        n = bisect.bisect_right(ids, at)
        return (name, ids[n - 1] if n else None)

    def _where(self, tid: Optional[str]) -> Optional[str]:
        while tid and self._into.get(tid):
            tid = self._into[tid]
        return tid

    def _read(self, db: sqlite3.Connection) -> None:
        marks = ",".join("?" * len(_READ))
        events = [(e, json.loads(e["payload"] or "{}")) for e in db.execute(
            f"SELECT * FROM events WHERE kind IN ({marks}) ORDER BY id", _READ)]
        now_at = {p["was"].lower(): p["url"].lower() for e, p in events
                  if e["kind"] == "pr_renamed"}

        def key(url: str) -> str:
            url = url.lower()
            while url in now_at:
                url = now_at[url]
            return url

        joined = {i: key(p["url"]) for e, p in events
                  if e["kind"] in ("pr_linked", "pr_claimed") for i in p.get("joined") or []}
        began = {(p["name"], p["spawn"]) for e, p in events if e["kind"] == STARTED}
        for tid, found in self.agents.items():
            for m in found:
                life = (m["name"], m["spawn"])
                if life in self.mains and life not in began:
                    self.own[life] = {"stage": ASSUMED, "at": m["created_at"] or 0,
                                      "assumed": True}
                    self._add(tid, None, {"id": m["spawn"] or 0, "at": m["created_at"] or 0,
                                          "agent": m["name"], "kind": "event",
                                          "text": "Started"})
        stage_of: dict[str, Optional[str]] = {}
        asked: dict[int, dict] = {}
        for e, p in events:
            kind, agent = e["kind"], e["agent"]
            row = {"id": e["id"], "at": e["created_at"], "agent": agent, "kind": "event"}
            if kind.startswith("pr_"):
                self._pull(kind, e, p, key(p["url"]), row, stage_of)
                continue
            if kind in (APPROVED, TAKEN_BACK):
                self._decided(kind, e, p, key(p["url"]), row)
                continue
            if kind.startswith("task_"):
                self._add(self._where(e["task_id"]), None, {
                    **row, "text": "Task closed" if kind == "task_closed" else "Task reopened"})
                continue
            if kind == YOU_ASKED:
                line = {**row, "text": f"{p['by']} started this task because you told it: "
                                       f"\"{' '.join(p['text'].split())}\""} if p.get("by") \
                    else {**row, "kind": "asked", "text": p["text"]}
                self._add(self._where(e["task_id"]), None, line)
                continue
            if kind == STARTED:
                life = (p["name"], p["spawn"])
                self.own[life] = p["stage"] and {"stage": p["stage"], "at": e["created_at"],
                                                 "assumed": bool(p.get("assumed"))}
                if p["stage"]:
                    self._add(self.home.get(life), None, {
                        **row, "agent": p["name"], "stage": p["stage"],
                        "text": "Took over from " + p["after"] if p.get("after")
                        else "Started"})
                continue
            if kind == "question_answered":
                if p.get("question") in asked:
                    asked[p["question"]]["answer"] = p.get("text")
                continue
            life = self.life(agent, e["id"])
            home = self.home.get(life) or self._where(e["task_id"])
            stage = p.get("stage")
            urls = [key(u) for u in p.get("prs") or []]
            if e["id"] in joined:
                urls.append(joined[e["id"]])
            before = self.own.get(life)
            if p.get("own") and stage:
                self.own[life] = {"stage": stage, "at": e["created_at"], "assumed": False}
            elif kind == "done" and "stage" not in p and life not in began \
                    and life in self.mains:
                self.own[life] = {"stage": DONE, "at": e["created_at"], "assumed": True}
            moved = {u for u in urls if stage and stage_of.get(u) != stage}
            stage_of.update({u: stage for u in urls if stage})
            if kind == UPDATE:
                line = {**row, "kind": UPDATE, "text": p["text"], "more": p.get("more"),
                        "stage": stage}
                for u in urls:
                    self._pr.setdefault(u, []).append(line)
                homes: dict[Optional[str], list[str]] = {}
                for u in urls:
                    if u in self.prs:
                        homes.setdefault(self.prs[u]["task_id"], []).append(u)
                for tid, on in (homes or {home: []}).items():
                    self._add(tid, on[0] if len(on) == 1 else None, line)
                continue
            bare = {**row, "kind": "stage", "stage": stage, "text": None}
            for u in moved:
                self._pr.setdefault(u, []).append(bare)
            if kind == "question_asked":
                self.asked_on[p["question"]] = urls
            if kind in ("question_asked", "question_escalated"):
                if kind == "question_escalated" or p.get("target") == tasks.HUMAN:
                    full = {**row, "kind": "question", "question": p["question"], "stage": stage,
                            "text": p.get("text") or p.get("why")}
                else:
                    full = None
            elif kind == "done":
                said = tasks.report_text(e["payload"])
                full = said and {**row, "kind": "report", "stage": stage,
                                 "text": first_sentence(said),
                                 "helper": life not in self.mains and not stage}
            elif kind == SPAWNED:
                full = {**row, "stage": stage, "text": f"Started {p['spawned']}"}
            else:
                full = None
            if not full and (moved or (p.get("own") and (before or {}).get("stage") != stage)):
                full = bare
            if full:
                saved = self._add(home, urls[0] if len(urls) == 1 else None, full)
                if saved and full["kind"] == "question":
                    asked[p["question"]] = saved
            for u in moved:
                if u in self.prs and self.prs[u]["task_id"] != home:
                    self._add(self.prs[u]["task_id"], u, bare)

    def _decided(self, kind: str, e, p: dict, url: str, row: dict) -> None:
        commit = f"commit {p['head'][:7]}"
        if kind == APPROVED:
            text = f"You sent your approval to merge {commit} again" if p.get("again") \
                else f"You approved merging {commit}"
            self.approvals[url] = {"at": e["created_at"], "head": p["head"], "to": p["to"],
                                   "spawn": p["spawn"], "message": p["message"]}
        else:
            text = f"You took back your approval to merge {commit}"
            self.approvals.pop(url, None)
        if url in self.prs:
            self._add(self.prs[url]["task_id"], url, {**row, "text": text})

    def _pull(self, kind: str, e, p: dict, url: str, row: dict, stage_of: dict) -> None:
        if p.get("took"):
            self.own[self.life(p["took"], e["id"])] = None
        if kind == "pr_linked":
            by = e["agent"] if p.get("how") == "command" else None
            self.linkers[url] = by and self.life(by, e["id"])
        elif kind == "pr_claimed" and url in self.prs \
                and self.prs[url]["linked_by"] == e["agent"]:
            self.linkers[url] = self.life(e["agent"], e["id"])
        if kind in ("pr_claimed", "pr_renamed"):
            if p.get("stage") and stage_of.get(url) != p["stage"]:
                stage_of[url] = p["stage"]
                line = {**row, "kind": "stage", "stage": p["stage"], "text": None}
                self._pr.setdefault(url, []).append(line)
                if url in self.prs:
                    self._add(self.prs[url]["task_id"], url, line)
            return
        said = []
        theirs = url in self.prs and self.prs[url]["ours"] == 0
        if kind == "pr_linked":
            stage_of[url] = p.get("stage")
            said.append(("Somebody else's pull request linked", None, None) if theirs
                        else ("Pull request opened", p.get("opened_at"), None))
        state = kind[3:] if kind != "pr_linked" else None if theirs else p.get("state")
        if state == "merged":
            said.append(("Pull request merged", p.get("ended_at"), None if theirs else DONE))
        elif state in ("closed", "reopened"):
            said.append(("Closed without merging" if state == "closed"
                         else "Pull request reopened", p.get("ended_at"), None))
        for text, at, stage in said:
            line = {**row, "text": text, "at": at or row["at"], "stage": stage}
            self._pr.setdefault(url, []).append(line)
            if url in self.prs:
                self._add(self.prs[url]["task_id"], url, line)

    def _add(self, tid: Optional[str], url: Optional[str], line: dict) -> Optional[dict]:
        if not tid:
            return None
        saved = {**line, "pr": url} if url else line
        self._task.setdefault(tid, []).append(saved)
        return saved

    def timeline(self, tid: str) -> list[dict]:
        """A task's entries, newest first. Reports by helpers carry `helper`, and `named` is
        true where a reader has to be told which agent it was."""
        several = len(self.mains & {(m["name"], m["spawn"])
                                    for m in self.agents.get(tid, [])}) > 1
        return self._entries(self._task.get(tid, []), several)

    def _entries(self, lines: list[dict], several: bool) -> list[dict]:
        out = []
        for x in lines:
            pr = self.prs.get(x.get("pr"))
            life = self.life(x["agent"], x["id"]) if x["agent"] else None
            out.append({
                "id": x["id"], "at": x["at"], "kind": x["kind"], "text": x["text"],
                "question": x.get("question"),
                "more": x.get("more"), "stage": x.get("stage"), "answer": x.get("answer"),
                "helper": bool(x.get("helper")),
                "pr": pr and {"url": pr["url"], "title": pr["title"], "number": pr["number"]},
                "agent": x["agent"],
                "named": life is not None and (several or life not in self.mains)})
        return _newest_first(out)

    def pr_entries(self, url: str) -> list[dict]:
        """`pr_timeline`, in the form `timeline` gives a task's entries."""
        return self._entries(self._pr.get(url.lower(), []), False)

    def pr_timeline(self, url: str) -> list[dict]:
        """The only entries that may go on the pull request itself, newest first."""
        return _newest_first(self._pr.get(url.lower(), []))

    def stage(self, tid: str) -> dict:
        """`{stage, at, assumed, counts}`: the stage furthest behind among what counts."""
        found = self.agents.get(tid, [])
        prs = [p for p in self.prs.values() if p["task_id"] == tid and counts(p)]
        own = [(m, self.own.get((m["name"], m["spawn"]))) for m in found]
        left = [{"stage": p["stage"], "at": p["stage_at"], "assumed": bool(p["stage_assumed"])}
                for p in prs if p["state"] == "open" and p["stage"]]
        left += [o for m, o in own if o and not m["closed"]]
        if left:
            low = min(left, key=lambda x: (RANK[x["stage"]], x["at"] or 0))
            seen = sorted({x["stage"] for x in left}, key=RANK.get, reverse=True)
            return {**low, "counts": [{"stage": s, "n": sum(x["stage"] == s for x in left)}
                                      for s in seen] if len(seen) > 1 else []}
        past = [{"stage": DONE, "at": p["ended_at"], "assumed": False}
                for p in prs if p["state"] == "merged"]
        past += [o for _, o in own if o]
        past += [{"stage": p["stage"], "at": p["stage_at"], "assumed": bool(p["stage_assumed"])}
                 for p in prs if p["state"] == "closed" and p["stage"]]
        last = max(past, key=lambda x: (x["stage"] == DONE, x["at"] or 0), default=None)
        return {**(last or {"stage": None, "at": None, "assumed": False}), "counts": []}


def _newest_first(lines: list[dict]) -> list[dict]:
    # Reversed first, so of two entries from one event the later one stays on top.
    return sorted(reversed(lines), key=lambda x: (x["at"], x["id"]), reverse=True)


def say(stage: dict) -> str:
    """`Building, 1 merge ready, 1 building`."""
    if not stage["stage"]:
        return "no stage"
    return stage["stage"] + (" (assumed)" if stage["assumed"] else "") + "".join(
        f", {c['n']} {c['stage'].lower()}" for c in stage["counts"])


def shown(pr) -> dict:
    """A pull request's stage as a readout shows it. One closed without merging has none."""
    if not counts(pr) or pr["state"] == "closed":
        return {"stage": None, "stage_at": None, "stage_assumed": False}
    if pr["state"] == "merged":
        return {"stage": DONE, "stage_at": pr["ended_at"], "stage_assumed": False}
    return {"stage": pr["stage"], "stage_at": pr["stage_at"],
            "stage_assumed": bool(pr["stage_assumed"])}


# ---------------------------------------------------------------------------
# Where a stage lands
# ---------------------------------------------------------------------------


@dataclass
class Landing:
    """What one command will set: the pull requests, the agent's own work, or nothing."""
    stage: Optional[str] = None
    prs: list[str] = field(default_factory=list)
    own: bool = False
    titles: list[str] = field(default_factory=list)
    branch: Optional[str] = None
    worktree: Optional[str] = None
    notes: list[str] = field(default_factory=list)

    def payload(self) -> dict:
        """What the event that carries this stage records about it."""
        if not (self.prs or self.own):
            return {}
        return {"stage": self.stage, "prs": self.prs, "own": self.own,
                "branch": self.branch, "worktree": self.worktree}


def is_main(db: sqlite3.Connection, name: str, tid: Optional[str]) -> bool:
    return any(n == name for n, _ in mains(
        [m for m in tasks.members(db).get(tid, []) if not m["deleted"]]))


def linked_open(db: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """The open pull requests this agent linked, somebody else's left out."""
    return [r for r in _linked(db, name) if r["state"] == "open"]


def _linked(db: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT p.* FROM task_prs p JOIN agents a ON a.name=p.linked_by AND a.task_id=p.task_id "
        "WHERE p.linked_by=? AND COALESCE(p.ours, 1)=1 "
        "AND p.linked_at>=a.created_at ORDER BY p.linked_at", (name,)).fetchall()


def default_branch(cwd) -> Optional[str]:
    head = tasks._git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head:
        return head.strip().split("/", 1)[-1]
    return next((b for b in ("main", "master") if _has_branch(cwd, b)), None)


def _has_branch(cwd, branch: str) -> bool:
    return tasks._git(cwd, "show-ref", "--verify", f"refs/heads/{branch}") is not None


def plan(db: sqlite3.Connection, me: str, *, stage: Optional[str], prs: Sequence[str] = (),
         cwd: Path, must: Optional[str] = None, line: bool = False) -> Landing:
    """Work out what a command sets, and refuse it here if it may not run. Saves nothing.

    `must` says the command needs a stage: `report` from a main agent and from one with a pull
    request open, `spawn` from a main agent only. `line` is an update, which lands somewhere
    even without a stage.
    """
    stage = parse(stage) if stage is not None else None
    tid = tasks.of_agent(db, me) if ready(db) else None
    if tid is None:
        return Landing(notes=["you are in no task, so there is no stage to set"] if stage
                       else [])
    main, mine = is_main(db, me, tid), linked_open(db, me)
    if must and stage is None and (main or (must == "report" and mine)):
        raise Refused(
            "say what stage " + ("your own work is at" if must == "spawn" else "the work is at")
            + f". Nothing was sent, saved or started. {_six()}")
    if stage is None and not line:
        return Landing()
    out = Landing(stage=stage, branch=(tasks._git(cwd, "branch", "--show-current") or "").strip()
                  or None, worktree=str(Path(cwd).resolve()))
    if not (main or mine):
        ignored = [w for w, said in (("stage", stage), ("--pr", prs)) if said]
        if ignored:
            out.notes.append(f"only your task's main agent sets these, so your "
                             f"{' and '.join(ignored)} was ignored")
        out.stage = None
        return out
    rows = [_named(db, me, tid, url, main=main, stage=stage) for url in prs] \
        or _here(db, me, tid, out.branch, cwd, main=main, mine=mine)
    out.prs = [r["url"] for r in rows]
    out.titles = [r["title"] or r["url"] for r in rows]
    out.own = main and not rows
    if not rows and not main and stage:
        out.stage = None
        out.notes.append("this branch has no pull request of yours, so your stage was ignored. "
                         "Name one with --pr")
    return out


def _named(db: sqlite3.Connection, me: str, tid: str, url: str, *, main: bool,
           stage: Optional[str]) -> sqlite3.Row:
    found = tasks.github_url(url)
    if not found or found[1] != "pull":
        raise Refused(f"--pr {url!r} is not a pull request URL")
    row = tasks._pr_row(db, found[0])
    if row is None or row["task_id"] != tid:
        raise Refused(f"{found[0]} is not in your task. Link it first: sb task link {found[0]}")
    if not counts(row):
        raise Refused(f"somebody else opened {found[0]}, so it has no stage and no timeline")
    if not main and row["linked_by"] != me:
        raise Refused(f"another agent linked {found[0]}, so only that agent or your task's "
                      f"main agent can write to it")
    if stage and row["state"] != "open":
        raise Refused(f"{found[0]} is already {row['state']}, so its stage is settled")
    return row


def _here(db: sqlite3.Connection, me: str, tid: str, branch: Optional[str], cwd, *, main: bool,
          mine: list) -> list:
    """The pull requests the checked-out branch stands for. Empty is the agent's own work."""
    open_ = mine if not main else db.execute(
        "SELECT * FROM task_prs WHERE task_id=? AND state='open' AND COALESCE(ours, 1)=1",
        (tid,)).fetchall()
    on = [r for r in open_ if branch and r["branch"] == branch]
    if on:
        return on
    if branch is None or branch == default_branch(cwd):
        if len(mine) > 1:
            raise Refused(
                "you have several open pull requests and this checkout is on none of their "
                "branches. Nothing was sent, saved or started. Say which with --pr (more than "
                "one is fine):\n" + "\n".join(f"  --pr {r['url']}  {r['title'] or ''}".rstrip()
                                              for r in mine))
        return mine
    renamed = len(mine) == 1 and not (mine[0]["branch"] and _has_branch(cwd, mine[0]["branch"]))
    return mine if renamed else []


def save(db: sqlite3.Connection, landing: Landing) -> dict:
    """Write the stage inside the caller's transaction. -> the fields its event carries."""
    if landing.stage:
        db.executemany("UPDATE task_prs SET stage=?, stage_at=?, stage_assumed=0 "
                       "WHERE url=? AND state='open'",
                       [(landing.stage, store.now(), u) for u in landing.prs])
    return landing.payload()


def others(db: sqlite3.Connection, me: str, landing: Landing) -> list[str]:
    """One line for each open pull request of this agent's that the command did not set."""
    return [f"still open, {r['stage'] or 'no stage'}: {r['title'] or r['url']} {r['url']}"
            for r in (linked_open(db, me) if ready(db) else []) if r["url"] not in landing.prs]


def said(landing: Landing) -> str:
    """`Building, on the pull request "Export"`, for the command that set it."""
    where = " and ".join(f'"{t}"' for t in landing.titles)
    where = f"on the pull request {where}" if where else \
        "on your own work, which has no pull request yet" if landing.own else "on the task"
    return ", ".join(x for x in (landing.stage, where) if x)


def update(db: sqlite3.Connection, me: str, text: str, *, more: Optional[str] = None,
           stage: Optional[str] = None, prs: Sequence[str] = (), cwd: Path) -> Landing:
    """Add one entry to the timeline, and change the stage if one is given."""
    tid = None if me == tasks.HUMAN else tasks.ensure(db, me)
    if tid is None:
        raise ValueError("`sb update` is for an agent that works in a task, and you are in none")
    landing = plan(db, me, stage=stage, prs=prs, cwd=cwd, line=True)
    with store.mutation(db):
        where = {**save(db, landing), "branch": landing.branch, "worktree": landing.worktree}
        store.log_event(db, kind=UPDATE, agent=me, task_id=tid, commit=False, text=text,
                        more=more, **where)
    return landing


# ---------------------------------------------------------------------------
# Where a stage begins
# ---------------------------------------------------------------------------


def _start(db: sqlite3.Connection, tid: str, name: str, spawn: Optional[int],
           stage: Optional[str], **extra) -> None:
    """Logged against no agent, because an event that names one counts as its activity."""
    store.log_event(db, kind=STARTED, task_id=tid, commit=False, name=name, spawn=spawn,
                    stage=stage, **extra)


def begin(db: sqlite3.Connection, name: str) -> None:
    """Start a newly spawned agent's own work, if it is a main agent."""
    tid = tasks.of_agent(db, name)
    if is_main(db, name, tid):
        _start(db, tid, name, _spawn(db, name), FIRST)


def stepped_out(db: sqlite3.Connection, was: str, children: Iterable[str]) -> None:
    """Give a stage to each child that became a main agent because `was` handed it up."""
    for name in children:
        tid = tasks.of_agent(db, name)
        if tid and is_main(db, name, tid):
            _start(db, tid, name, _spawn(db, name), ASSUMED, after=was)


def _spawn(db: sqlite3.Connection, name: str) -> Optional[int]:
    return db.execute("SELECT MAX(id) AS id FROM events WHERE kind='delegate' AND agent=?",
                      (name,)).fetchone()["id"]


def told(db: sqlite3.Connection, name: Optional[str]) -> bool:
    """Was this agent started with a prompt that names `sb task comment`?"""
    row = db.execute("SELECT payload FROM events WHERE kind='delegate' AND agent=? "
                     "ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    return row is not None and bool(json.loads(row["payload"] or "{}").get("stages"))


def first_day(db: sqlite3.Connection) -> None:
    """When the store upgrades, start the work already running. Nothing on GitHub is owed a post."""
    db.execute("UPDATE task_prs SET posted=(SELECT COALESCE(MAX(id), 0) FROM events)")
    settle(db)


def settle(db: sqlite3.Connection) -> None:
    """Start each open pull request that has no stage at an assumed one. Safe to repeat.

    An `sb` from before stages saves one without, also after the store was upgraded. The main
    agent of such a pull request has no own work.
    """
    blank = db.execute("SELECT * FROM task_prs WHERE state='open' AND task_id IS NOT NULL "
                       "AND stage IS NULL AND COALESCE(ours, 1)=1").fetchall()
    every = tasks.members(db) if blank else {}
    for pr in blank:
        db.execute("UPDATE task_prs SET stage=?, stage_at=?, stage_assumed=1 WHERE url=?",
                   (ASSUMED, store.now(), pr["url"]))
        found = every.get(pr["task_id"], [])
        for m in found:
            if (m["name"], m["spawn"]) not in mains(found) or m["deleted"]:
                continue
            if pr["linked_by"] == m["name"] or (pr["branch"] and pr["branch"] == m["branch"]):
                if pr["linked_how"] == "branch":
                    db.execute("UPDATE task_prs SET linked_by=? WHERE url=?",
                               (m["name"], pr["url"]))
                _start(db, pr["task_id"], m["name"], m["spawn"], None)


def take_over(db: sqlite3.Connection, tid: str, name: Optional[str], *, stage: Optional[str],
              worktree: Optional[str]) -> dict:
    """What a pull request being linked takes from the agent `name` that worked on it.

    `stage` is one given with the link. A helper's pull request takes no stage over, and work
    that was Done gives an assumed Building.
    """
    out = {"stage": stage or ASSUMED, "assumed": stage is None, "took": None, "joined": []}
    row = name and store.get_agent(db, name)
    if not row:
        return out
    past = History(db)
    life = past.life(name, 2 ** 62)
    if life in past.mains:
        own = past.own.get(life)
        out["took"] = name
        if own and stage is None and own["stage"] != DONE:
            out.update(stage=own["stage"], assumed=own["assumed"])
    joined = {i for r in db.execute(
        "SELECT payload FROM events WHERE kind IN ('pr_linked', 'pr_claimed')")
        for i in json.loads(r["payload"]).get("joined") or []}
    for e in db.execute("SELECT id, payload FROM events WHERE kind=? AND agent=? AND id>? "
                        "ORDER BY id", (UPDATE, name, life[1] or 0)):
        p = json.loads(e["payload"])
        if not p.get("prs") and p.get("worktree") == worktree and e["id"] not in joined:
            out["joined"].append(e["id"])
    return out


def wants_summary(pr) -> bool:
    """Open, or merged only after it was linked. An older one was linked for reference."""
    return pr["state"] == "open" or (pr["state"] == "merged"
                                     and (pr["ended_at"] or 0) >= pr["linked_at"])


def finished(db: sqlite3.Connection, me: str) -> list[str]:
    """Note which of this agent's pull requests it is leaving without a summary."""
    if not ready(db) or not told(db, me):
        return []
    left = [r["url"] for r in _linked(db, me) if wants_summary(r)
            and not r["summary"] and r["summary_next"] is None]
    db.executemany("UPDATE task_prs SET summary='' WHERE url=?", [(u,) for u in left])
    return left
