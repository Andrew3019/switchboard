"""Stages and the timeline: how far a task is, and what happened on the way.

A stage belongs to a branch in a task. While the branch has an open pull request it is saved on
that `task_prs` row, and otherwise it is the one the latest event set. A task shows the stage of
the part an agent named a stage for most recently. The timeline is a filtered read of `events`, never a second copy.
"""

from __future__ import annotations

import bisect
import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple, Optional, Sequence

from . import models, store, tasks

STAGES = {
    "Clarifying": "Working out what is being asked.",
    "Investigating": "Reading, measuring or designing. Waiting for approval of a design counts.",
    "Building": "Making the change and checking it.",
    "In review": "A fresh agent is reading it.",
    "Merge ready": "Review passed. Only Andrew's checks and Andrew's yes are left.",
    "Merging": "sb is merging it, or waits for its checks. Only sb sets this.",
    "Done": "Merged, or the report was delivered.",
}
RANK = {s: n for n, s in enumerate(STAGES)}
FIRST, ASSUMED, MERGE_READY = "Clarifying", "Building", "Merge ready"
MERGING, DONE = "Merging", "Done"
NAMED = [s for s in STAGES if s != MERGING]     # the ones an agent can set

STARTED = "stage_started"       # an agent began on a branch, or was handed one with `after`
SPAWNED = "stage_set"           # the stage named when a helper was started, for its branch
UPDATE = "update"
YOU_ASKED = "you_asked"         # the text a person typed to `sb new`, as it reached a task
APPROVED, TAKEN_BACK = "merge_approved", "merge_taken_back"
BEGAN, STOPPED = "merge_started", "merge_stopped"      # `sb` merging one commit, and giving up
HELPED, CLEANED = "merge_helpers_closed", "merge_cleaned"
HELD, MOVED = "merge_held", "merge_base_moved"         # a pull request on top of another one
UNDER_ENDED = "merge_lower_ended"
_MERGE = (APPROVED, TAKEN_BACK, BEGAN, STOPPED, HELPED, CLEANED, HELD, MOVED, UNDER_ENDED)
_SETS = (UPDATE, SPAWNED, "question_asked", "done", "done_repeated")
_READ = _SETS + (STARTED, "question_escalated", "question_answered", "pr_linked",
                 "pr_claimed", "pr_renamed", "pr_merged", "pr_closed", "pr_reopened",
                 "task_closed", "task_reopened", "question_withdrawn", "question_resolved",
                 YOU_ASKED) + _MERGE
_ENDED = {store.Q_OPEN: "waiting", store.Q_RESOLVED: "answered", store.Q_WITHDRAWN: "withdrawn"}
SENTENCE_MAX = 300


class Refused(ValueError):
    """A command that did nothing, because it needs a stage."""


def parse(value: str) -> str:
    """The stage somebody typed, in its one spelling."""
    said = re.sub(r"[\s_-]+", " ", value).strip().lower()
    for stage in NAMED:
        if stage.lower() == said:
            return stage
    why = "only sb sets Merging, when it merges a pull request" if said == MERGING.lower() \
        else f"there is no stage {value!r}"
    raise Refused(f"{why}. Nothing was sent, saved or started. {_named()}")


def _named() -> str:
    return ("Name one of these with --stage, for example --stage \"In review\":\n"
            + "\n".join(f"  {s:14} {STAGES[s]}" for s in NAMED))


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
        self._tasks = {r["id"]: r for r in db.execute("SELECT * FROM tasks")}
        self._questions = dict(db.execute("SELECT id, state FROM questions").fetchall())
        self._into = {tid: r["moved_to"] for tid, r in self._tasks.items()}
        # `(task, branch)` to the stage of what has no pull request, and where each agent is.
        self.work: dict[tuple, dict] = {}
        # `(task, branch)` to the last stage an agent gave it, with a pull request or without.
        self.given: dict[tuple, dict] = {}
        # `(task, branch)` to `(time, event id)` of the last stage named for it, a repeat included.
        self.named: dict[tuple, tuple] = {}
        self._event = 0
        self.on: dict[tuple, Optional[str]] = {
            (m["name"], m["spawn"]): m["branch"] for found in self.agents.values() for m in found}
        self._was: dict[tuple, str] = {}
        self._loose: dict[tuple, list[int]] = {}
        self.asked_on: dict[int, list[str]] = {}
        self.merges: dict[int, list[str]] = {}
        self.linkers: dict[str, Optional[tuple]] = {}
        self.approvals: dict[str, dict] = {}
        # What `sb` is merging now, and what each merge is to do with the task after it.
        self.merging: dict[str, dict] = {}
        self.closes: dict[str, bool] = {}
        # The main agent that called a pull request its task's last, when it asked to merge it.
        self.last: dict[str, tuple] = {}
        self.heads: dict[str, Optional[str]] = {}       # the commit that was merged
        self._task: dict[str, list[dict]] = {}
        self._pr: dict[str, list[dict]] = {}
        # `(task, branch)` to the agent whose branch it is, and to the entry that made it.
        self._owner: dict[tuple, tuple] = {}
        self._made: dict[tuple, dict] = {}
        self._former: dict[tuple, set] = {}         # who owned a branch before handing it on
        self._trees: dict[str, list[dict]] = {}
        self._request: dict[str, dict] = {}         # what a person typed that started the task
        self._typed: list[str] = []                 # everything a person typed, on one line each
        # What each agent ran on from each spawn or restore, oldest first. None is not recorded.
        self._ran: dict[str, list[tuple]] = {}
        for name, at, provider, model, effort in db.execute(
                "SELECT agent, id, json_extract(payload, '$.provider'), "
                "json_extract(payload, '$.model'), json_extract(payload, '$.effort') "
                "FROM events WHERE kind IN ('delegate', 'restore') ORDER BY id"):
            self._ran.setdefault(name, []).append(
                (at, provider and models.official_name(provider, model, effort)))
        self._read(db)

    def model(self, name: Optional[str], at: int) -> Optional[str]:
        """The model and effort `name` had at the event with this id."""
        ran = self._ran.get(name, [])
        n = bisect.bisect_right(ran, at, key=lambda x: x[0])
        return ran[n - 1][1] if n else None

    def life(self, name: str, at: int) -> tuple:
        """The spawn of `name` that an event with this id belongs to."""
        ids = self._spawns.get(name, [])
        n = bisect.bisect_right(ids, at)
        return (name, ids[n - 1] if n else None)

    def branch(self, tid: Optional[str], name: Optional[str]) -> tuple:
        """The key of a branch in a task, the same one after the branch is renamed."""
        while (tid, name) in self._was:
            name = self._was[(tid, name)]
        return tid, name

    def open_prs(self, key: tuple) -> list[sqlite3.Row]:
        """The open pull requests on a branch, somebody else's left out."""
        return [r for r in self.prs.values() if r["state"] == "open" and counts(r)
                and self.branch(r["task_id"], r["branch"]) == key]

    def unlinked(self, key: tuple) -> list[int]:
        """The updates written on a branch that went on no pull request."""
        return self._loose.get(key, [])

    def _set(self, key: tuple, stage: str, at: int, *, assumed: bool = False,
             given: bool = True, followed: bool = False) -> bool:
        """Save the stage of a branch. The same one again keeps its age. -> whether it changed."""
        was = self.work.get(key)
        same = was is not None and was["stage"] == stage
        self.named[key] = max(self.named.get(key, (0, 0)), (at, self._event))
        self.work[key] = {"stage": stage, "at": was["at"] if same else at, "assumed": assumed,
                          "given": given or bool(same and was["given"]),
                          "own_at": was["own_at"] if followed else at, "followed": followed}
        if given:
            self._give(key, stage, at)
        return not same

    def _follow(self, key: tuple, stage: str, at: int, urls: list[str]) -> None:
        """An agent that sets the stage of its pull requests sets its own branch's too, when
        that branch has no pull request and its stage, given and not Done, is older than them."""
        was = self.work.get(key)
        linked = [self.prs[u]["linked_at"] or 0 for u in urls if u in self.prs]
        if was and (was["given"] or was["assumed"]) and was["stage"] != DONE and linked \
                and (was["own_at"] or 0) <= min(linked) and not self.open_prs(key):
            self._set(key, stage, at, followed=True)

    def _give(self, key: tuple, stage: str, at: int) -> None:
        if self.given.get(key, {}).get("stage") != stage:
            self.given[key] = {"stage": stage, "at": at}

    def _pr_key(self, url: str) -> tuple:
        return self.branch(self.prs[url]["task_id"], self.prs[url]["branch"])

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

        self.renamed = now_at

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
                life, on = (m["name"], m["spawn"]), (tid, m["branch"])
                self._owner.setdefault(on, life)
                if life in began:
                    continue
                line = {"id": m["spawn"] or 0, "at": m["created_at"] or 0, "agent": m["name"],
                        "kind": "event", "text": "Started", "life": life, "place": on,
                        "began": True}
                if life in self.mains:
                    self._set(on, ASSUMED, m["created_at"] or 0, assumed=True, given=False)
                    line["opens"] = ASSUMED
                    self._add(tid, None, line)
                if m["branch"] == m["name"]:
                    self._made.setdefault(on, line)
        stage_of: dict[str, Optional[str]] = {}
        asked: dict[int, dict] = {}
        for e, p in events:
            self._event = e["id"]
            kind, agent = e["kind"], e["agent"]
            row = {"id": e["id"], "at": e["created_at"], "agent": agent, "kind": "event"}
            if kind.startswith("pr_"):
                self._pull(kind, e, p, key(p["url"]), row, stage_of)
                continue
            if kind in _MERGE:
                self._decided(kind, e, p, key(p["url"]), row, stage_of)
                continue
            if kind.startswith("task_"):
                self._add(self._where(e["task_id"]), None, {
                    **row, "text": "Task reopened" if kind == "task_reopened"
                    else "Task closed, because its last pull request merged"
                    if p.get("by") == tasks.BY_SB else "Task closed"})
                continue
            if kind == YOU_ASKED:
                self._typed.append(_plain(p["text"]))
                tid = e["task_id"]
                row["first"] = tid not in self._request and self._where(tid) == tid and all(
                    (m["spawn"] or 0) > e["id"] for m in self.agents.get(tid, []))
                if row["first"]:
                    self._request[tid] = p
                line = {**row, "text": f"{p['by']} started this task because you told it: "
                                       f"\"{' '.join(p['text'].split())}\""} if p.get("by") \
                    else {**row, "kind": "asked", "text": p["text"]}
                self._add(self._where(e["task_id"]), None, line)
                continue
            if kind == STARTED:
                life = (p["name"], p["spawn"])
                tid = self.home.get(life)
                if p.get("branch"):
                    self.on[life] = p["branch"]
                on = self.branch(tid, self.on.get(life))
                line = {**row, "agent": p["name"], "stage": p.get("stage"), "life": life,
                        "place": on, "began": not p.get("after"),
                        "text": "Took over from " + p["after"] if p.get("after")
                        else "Started"}
                if p.get("after"):
                    self._former.setdefault(on, set()).add(self._owner.get(on))
                    self._owner[on] = life
                self._owner.setdefault(on, life)
                if on[1] == p["name"] and not p.get("after"):
                    self._made.setdefault(on, line)
                if p.get("stage"):
                    self._set(on, p["stage"], e["created_at"],
                              assumed=bool(p.get("assumed")), given=False)
                elif "branch" not in p:
                    self.work.pop(on, None)         # an older `sb`: the pull request has it
                if life in self.mains:
                    self._add(tid, None, line)
                continue
            if kind in ("question_answered", "question_withdrawn", "question_resolved"):
                if p.get("question") in asked:
                    asked[p["question"]]["touched"] = e["id"]
                    if kind == "question_answered" and p.get("by") != tasks.BY_SB:
                        asked[p["question"]]["answer"] = p.get("text")
                continue
            life = self.life(agent, e["id"])
            home = self.home.get(life) or self._where(e["task_id"])
            stage = p.get("stage")
            urls = [key(u) for u in p.get("prs") or []]
            if e["id"] in joined:
                urls.append(joined[e["id"]])
            here = p.get("branch") or self.on.get(life)
            if p.get("was") and self.branch(home, p["was"]) != self.branch(home, here):
                self._was[(home, here)] = p["was"]
            on = self.branch(home, here)
            if p.get("branch") and kind != SPAWNED:
                self.on[life] = here
            self._owner.setdefault(on, life)
            row.update(life=life, place=on, urls=urls, finish=kind.startswith("done"))
            changed = False
            if p.get("own") and stage:
                changed = self._set(on, stage, e["created_at"])
            elif stage and urls:
                self._follow(on, stage, e["created_at"], urls)
            elif kind == "done" and "stage" not in p and life not in began \
                    and life in self.mains:
                self._set(on, DONE, e["created_at"], assumed=True, given=False)
            if kind == UPDATE and not urls:
                self._loose.setdefault(on, []).append(e["id"])
            for u in urls:
                if stage and u in self.prs and counts(self.prs[u]):
                    self._give(self._pr_key(u), stage, e["created_at"])
                    self.named[self._pr_key(u)] = (e["created_at"], e["id"])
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
                for tid, its in (homes or {home: []}).items():
                    self._add(tid, its[0] if len(its) == 1 else None, line)
                continue
            bare = {**row, "kind": "stage", "stage": stage, "text": None}
            for u in moved:
                self._pr.setdefault(u, []).append(bare)
            if kind == "question_asked":
                self.asked_on[p["question"]] = urls
                if p.get("merge"):
                    self.merges[p["question"]] = urls
                    for u in urls:
                        self.last.pop(u, None)
                        if p.get("last"):
                            self.last[u] = life
            if kind in ("question_asked", "question_escalated"):
                if kind == "question_escalated" or p.get("target") == tasks.HUMAN:
                    full = {**row, "kind": "question", "question": p["question"], "stage": stage,
                            "text": p.get("text") or p.get("why")}
                else:
                    full = None
            elif kind == "done":
                said = tasks.report_text(e["payload"])
                full = said and {**row, "kind": "report", "stage": stage,
                                 "text": first_sentence(said), "more": p.get("more"),
                                 "helper": life not in self.mains and not stage}
            elif kind == SPAWNED:
                full = {**row, "stage": stage, "text": f"Started {p['spawned']}",
                        "spawned": p["spawned"]}
            else:
                full = None
            if not full and (moved or changed):
                full = bare
            if full:
                saved = self._add(home, urls[0] if len(urls) == 1 else None, full)
                if saved and full["kind"] == "question":
                    asked[p["question"]] = saved
            for u in moved:
                if u in self.prs and self.prs[u]["task_id"] != home:
                    self._add(self.prs[u]["task_id"], u, bare)

    def _decided(self, kind: str, e, p: dict, url: str, row: dict, stage_of: dict) -> None:
        if kind in (HELD, MOVED, UNDER_ENDED):
            if kind == HELD and url in self.merging:
                self.merging[url]["held"] = True
            if p["text"] and url in self.prs:
                self._add(self.prs[url]["task_id"], url, {**row, "text": p["text"],
                                                          "private": True})
            return
        if kind in (HELPED, CLEANED):
            if kind == HELPED and url in self.merging:
                self.merging[url]["helped"] = True
            text = f"Closed {', '.join(p['closed'])}, finished with this pull request" \
                if p.get("closed") else "Task left open after the merge. " + "; ".join(p["left"]) \
                if p.get("left") else None
            if text and url in self.prs:
                self._add(self.prs[url]["task_id"], url, {**row, "text": text, "private": True})
            return
        commit = f"commit {p['head'][:7]}"
        said = {"at": e["created_at"], "head": p["head"], "to": p.get("to"),
                "spawn": p.get("spawn")}
        if kind == APPROVED:
            text = f"You sent your approval to merge {commit} again" if p.get("again") \
                else f"You approved merging {commit}"
            self.approvals[url] = {**said, "message": p["message"]}
        elif kind == BEGAN:
            text = f"sb is merging {commit}"
            self.merging[url] = {**said, "id": e["id"], "by": p["by"], "helped": False,
                                 "held": False}
            if p["close"] is not None:
                self.closes[url] = p["close"]
                if p["close"] and p["by"] != tasks.HUMAN:
                    self.last[url] = (p["by"], p["spawn"])
        else:
            text = f"Not merged: {p['why']}" if kind == STOPPED \
                else f"You took back your approval to merge {commit}"
            for known in (self.approvals, self.merging, self.closes):
                known.pop(url, None)
        if p.get("stage"):
            stage_of[url] = p["stage"]
            row = {**row, "stage": p["stage"]}
        if kind in (BEGAN, STOPPED):
            self._pr.setdefault(url, []).append({**row, "text": text})
        if url in self.prs:
            self._add(self.prs[url]["task_id"], url, {
                **row, "text": text, "private": kind not in (BEGAN, STOPPED)})

    def _pull(self, kind: str, e, p: dict, url: str, row: dict, stage_of: dict) -> None:
        if p.get("took"):                           # an older `sb`: whatever its branch was
            life = self.life(p["took"], e["id"])
            self.work.pop(self.branch(self.home.get(life), self.on.get(life)), None)
        if url in self.prs and counts(self.prs[url]):
            on = self._pr_key(url)
            if p.get("state") == "merged" or kind == "pr_merged":
                if on in self.given and (p.get("ended_at") or 0) >= self.given[on]["at"]:
                    del self.given[on]
            elif p.get("stage") and (kind == "pr_claimed" or p.get("given")):
                self._give(on, p["stage"], e["created_at"])
                self.named[on] = (e["created_at"], e["id"])
                life = self.life(e["agent"], e["id"])
                self._follow(self.branch(self.home.get(life), self.on.get(life)), p["stage"],
                             e["created_at"], [url])
        if kind in ("pr_linked", "pr_reopened") and url in self.prs and counts(self.prs[url]):
            on, home = self.prs[url]["branch"], self._where(e["task_id"])
            if p.get("was") and self.branch(home, p["was"]) != self.branch(home, on):
                self._was[(home, on)] = p["was"]
            for key in {self.branch(tid, on) for tid in (home, self.prs[url]["task_id"])}:
                was = self.work.get(key)
                if was and (p.get("state", "open") == "open"
                            or (p.get("ended_at") or 0) >= was["at"]):
                    del self.work[key]
        if kind == "pr_linked":
            by = e["agent"] if p.get("how") == "command" else None
            self.linkers[url] = by and self.life(by, e["id"])
        elif kind == "pr_claimed" and url in self.prs \
                and self.prs[url]["linked_by"] == e["agent"]:
            self.linkers[url] = self.life(e["agent"], e["id"])
        if kind == "pr_merged":
            self.merging.pop(url, None)
            self.heads[url] = p.get("head")
        if kind in ("pr_claimed", "pr_renamed"):
            if p.get("stage") and stage_of.get(url) != p["stage"]:
                stage_of[url] = p["stage"]
                line = {**row, "kind": "stage", "stage": p["stage"], "text": None,
                        "by": e["agent"]}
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
            line = {**row, "text": text, "at": at or row["at"], "stage": stage,
                    **({"opens": p.get("stage"), "by": e["agent"]}
                       if text == "Pull request opened" else {})}
            if url in self.prs:
                n = self.prs[url]["number"]
                line["full"] = f"Pull request {n} closed without merging" \
                    if text == "Closed without merging" \
                    else re.sub("(?i)(pull request)", rf"\1 {n}", text)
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
        """A pull request's own updates and changes, in the form `timeline` gives a task's."""
        return self._entries(self._pr.get(url.lower(), []), False)

    def tree(self, tid: str) -> list[dict]:
        """A task's timeline by branch, newest first: boxes of kind `branch`, with their entries
        as `rows`, entries that belong to no branch, and last how the task was created."""
        if tid in self._trees:
            return self._trees[tid]
        own: dict[tuple, list[dict]] = {}
        for raw, x in self._made.items():
            if raw[0] == tid and self.branch(*raw) not in own:
                own[self.branch(*raw)] = [{**x, "kind": "made", "text": x["place"][1]}]
        loose = []
        for x in self._task.get(tid, []):
            keys = self._places(tid, x)
            for key in keys:
                made = own.setdefault(key, [])
                if not (x.get("began") and made and made[0]["kind"] == "made"
                        and made[0]["life"] == x["life"]):
                    made.append(x)
            if not keys and not x.get("first"):
                loose.append(x)
        rows, _ = self._walk(None, loose)
        out = rows + [box for key, lines in own.items() if (box := self._box(key, lines))]
        self._trees[tid] = _newest_first(out) + [self.created(tid)]
        return self._trees[tid]

    def pr_tree(self, url: str) -> list[dict]:
        """What a pull request's own timeline shows, newest first: its branch's entries while
        it was the branch's pull request, and last how its task was created. The entry that made
        the branch is `earlier` where a status that is left out came between it and the rest."""
        pr = self.prs[url.lower()]
        key = self._pr_key(url.lower())
        box = next((x for x in self.tree(pr["task_id"]) if x.get("key") == key), None)
        since = max((p["ended_at"] or 0 for p in self.prs.values()
                     if p["state"] == "merged" and p["url"] != pr["url"] and counts(p)
                     and self._pr_key(p["url"].lower()) == key
                     and (p["ended_at"] or 0) <= (pr["linked_at"] or 0)), default=0)
        until = pr["ended_at"] if pr["state"] != "open" else None
        every = box["rows"] if box else []
        rows = [x for x in every
                if (pr["url"].lower() in x["urls"] if x["urls"]
                    else x["kind"] == "made" or (x["at"] >= since
                                                 and (until is None or x["at"] <= until)))]
        first = min((x["at"] for x in rows if x["kind"] != "made"), default=2 ** 62)
        earlier = any(x["now"] and x["at"] <= first for x in every if x not in rows)
        return [{**x, "earlier": earlier} if x["kind"] == "made" else x for x in rows] \
            + [self.created(pr["task_id"])]

    def created(self, tid: str) -> dict:
        task, asked = self._tasks[tid], self._request.get(tid, {})
        title = _plain(task["title"] or "").removesuffix("...")
        return {"id": 0, "at": task["created_at"] or 0, "kind": "created",
                "text": task["title"], "agent": asked.get("by") or task["created_by"],
                "more": asked.get("text"), "typed": any(title in x for x in self._typed),
                "helper": False, "private": False, "touched": 0}

    def _places(self, tid: str, x: dict) -> list[tuple]:
        """The branches of this task that an entry belongs to, or none."""
        urls = [x["pr"]] if x.get("pr") else x.get("urls") or []
        keys = [self._pr_key(u) for u in urls if u in self.prs and counts(self.prs[u])]
        keys = [k for k in keys if k[0] == tid] or \
            ([self.branch(*x["place"])] if x.get("place") else [])
        return list(dict.fromkeys(k for k in keys if k[0] == tid and k[1]))

    def _walk(self, key: Optional[tuple], lines: list[dict]) -> tuple[list[dict], Optional[str]]:
        """Entries oldest first, each with the stage its branch had then. -> also the last one.

        `now` is true where the stage changed, with the `model` of the agent that works at it,
        and `helper` where the agent worked on a branch that another agent owns. A helper that
        finishes changes no stage here.
        """
        owner, former = self._owner.get(key), self._former.get(key, ())
        at, out = None, []
        for x in sorted(lines, key=lambda x: (x["at"], x["id"])):
            life = x.get("life")
            helper = bool(owner and life and life != owner and life not in former
                          and self.branch(*x["place"]) == key)
            stage, opens = x.get("stage"), x.get("opens")
            if helper and x.get("finish"):
                if not x["text"]:
                    continue
                stage = None
            if opens and at is None:
                at = opens
            elif opens and at == DONE:
                stage = opens
            now = bool(stage) and stage != at
            at = stage or at
            if x["kind"] == "stage" and not now:
                continue
            pr = None if key else self.prs.get(x.get("pr"))
            by = x.get("spawned") or (life[0] if life else x.get("by"))
            out.append({
                "id": x["id"], "at": x["at"], "kind": x["kind"], "text": x.get("full", x["text"]),
                "pr": pr and {k: pr[k] for k in ("url", "title", "number")},
                "more": x.get("more"), "stage": at, "now": now and x["kind"] != "made",
                "model": self.model(by, x["id"]) if now and x["kind"] != "made" else None,
                "helper": helper and not now, "agent": life[0] if life and life != owner else None,
                "state": _ENDED[self._questions[x["question"]]] if x["kind"] == "question"
                else None,
                "private": bool(x.get("private")),
                "touched": x.get("touched", x["id"]),
                "urls": [x["pr"]] if x.get("pr") else x.get("urls") or []})
        return out, at

    def _box(self, key: tuple, lines: list[dict]) -> Optional[dict]:
        rows, last = self._walk(key, lines)
        if not rows:
            return None
        made = next((x for x in rows if x["kind"] == "made"), None)
        prs = [p for u, p in self.prs.items() if counts(p) and self._pr_key(u) == key]
        pr = max(prs, key=lambda p: (p["state"] == "open", p["linked_at"] or 0), default=None)
        work = self.work.get(key)
        if pr and not (work and pr["state"] != "open" and work["at"] >= (pr["ended_at"] or 0)):
            stage = shown(pr)["stage"]
        else:
            stage = work["stage"] if work else last
        about = next((m["about"] for m in self.agents.get(key[0], [])
                      if (m["name"], m["spawn"]) == self._owner.get(key)), None)
        first = made or rows[0]
        return {"kind": "branch", "key": key, "id": first["id"], "at": first["at"],
                "made": bool(made), "branch": pr["branch"] if pr else key[1],
                "title": (pr and pr["title"]) or about or key[1], "stage": stage,
                "pr": pr and {k: pr[k] for k in ("url", "title", "number", "state", "ended_at")},
                "rows": rows[::-1]}

    def stage(self, tid: str) -> dict:
        """`{stage, at, assumed, counts, latest}`: the stage of the unfinished part an agent named
        a stage for most recently, or Done when every part is.

        `latest` is the stages of up to three parts, newest first, when there are two or more.
        """
        found = self.agents.get(tid, [])
        prs = [p for p in self.prs.values() if p["task_id"] == tid and counts(p)]
        own = {key: x for key, x in self.work.items() if key[0] == tid}
        here = {self.branch(tid, self.on.get((m["name"], m["spawn"])))
                for m in found if not m["closed"]}
        left = [{"stage": p["stage"], "at": p["stage_at"], "assumed": bool(p["stage_assumed"]),
                 "named": max((0 if p["stage_assumed"] else p["stage_at"] or 0, 0),
                              self.named.get(self._pr_key(u), (0, 0)))}
                for u, p in self.prs.items()
                if p["task_id"] == tid and counts(p) and p["state"] == "open" and p["stage"]]
        at_work = [{**x, "named": max((x["at"] or 0, 0), self.named.get(key, (0, 0)))}
                   for key, x in own.items() if key in here]
        # A branch that follows its pull requests would show the same stage twice.
        left += [x for x in at_work if (x["given"] or x["assumed"])
                 and not (left and x.get("followed"))]
        # A branch no agent gave a stage counts only once every other part is finished.
        if all(x["stage"] == DONE for x in left):
            left += [x for x in at_work if not (x["given"] or x["assumed"])]
        if left:
            left.sort(key=lambda x: x["named"], reverse=True)
            seen = sorted({x["stage"] for x in left}, key=RANK.get, reverse=True)
            head = next((x for x in left if x["stage"] != DONE), left[0])
            left.remove(head)
            left.insert(0, head)
            return {**_bare(head), "counts": [{"stage": s, "n": sum(x["stage"] == s for x in left)}
                                   for s in seen] if len(seen) > 1 else [],
                    "latest": [_bare(x) for x in left[:3]] if len(left) > 1 else []}
        past = [{"stage": DONE, "at": p["ended_at"], "assumed": False}
                for p in prs if p["state"] == "merged"]
        past += own.values()
        past += [{"stage": p["stage"], "at": p["stage_at"], "assumed": bool(p["stage_assumed"])}
                 for p in prs if p["state"] == "closed" and p["stage"]]
        last = max(past, key=lambda x: (x["stage"] == DONE, x["at"] or 0), default=None)
        return {**_bare(last or {"stage": None, "at": None, "assumed": False}), "counts": [],
                "latest": []}


def _plain(text: str) -> str:
    return " ".join(text.split()).lower()


def _bare(x: dict) -> dict:
    return {k: x[k] for k in ("stage", "at", "assumed")}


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
    """What one command will set: pull requests, or a branch that has none."""
    stage: Optional[str] = None
    prs: list[str] = field(default_factory=list)
    own: bool = False
    merge: bool = False                 # a question about merging exactly `prs`
    last: bool = False                  # and the asker says they are the task's last
    titles: list[str] = field(default_factory=list)
    branch: Optional[str] = None
    was: Optional[str] = None           # what the branch was called before
    worktree: Optional[str] = None
    notes: list[str] = field(default_factory=list)

    def place(self) -> dict:
        return {"branch": self.branch, "worktree": self.worktree,
                **({"was": self.was} if self.was else {})}

    def payload(self) -> dict:
        """What the event that carries this stage records about it."""
        if not self.stage:
            return {}
        out = {"stage": self.stage, "prs": self.prs, "own": self.own}
        return {**out, "merge": True, "last": self.last} if self.merge \
            else {**out, **self.place()}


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


class Place(NamedTuple):
    branch: Optional[str]
    was: Optional[str]


def place(past: History, tid: str, name: str, cwd) -> Place:
    """The branch an agent's work is on: the one checked out, or its last one when that is
    the default branch or none. `was` is the branch's earlier name, if the task knows it."""
    here = (tasks._git(cwd, "branch", "--show-current") or "").strip() or None
    last = past.on.get(past.life(name, 2 ** 62))
    if here is None or here == default_branch(cwd):
        return Place(last or here, None)
    known = {b for t, b in past.work if t == tid} | {
        r["branch"] for r in past.prs.values() if r["task_id"] == tid} | {last}
    log = tasks._git(cwd, "log", "-g", "--format=%gs", f"refs/heads/{here}", "--") or ""
    old = re.findall(r"^Branch: renamed refs/heads/(\S+) to ", log, re.M)
    return Place(here, next((b for b in old if b in known and b != here), None))


def made_for(db: sqlite3.Connection, name: str) -> bool:
    """Was this agent's branch made for it, or handed to it? Only such an agent must name a
    stage. A branch made for an agent has the agent's name."""
    row = store.get_agent(db, name)
    if row is None or row["branch"] is None:
        return False
    return row["branch"] == name or any(
        (p["name"], p["spawn"]) == (name, _spawn(db, name)) and p.get("after")
        for p in (json.loads(e["payload"]) for e in db.execute(
            "SELECT payload FROM events WHERE kind=?", (STARTED,))))


_LAST = ("--last goes with a question about merging an open pull request of your task: "
         "--stage \"Merge ready\" --link <url>. Nothing was sent")


def plan(db: sqlite3.Connection, me: str, *, stage: Optional[str], cwd: Path,
         must: bool = False, line: bool = False, links: Sequence[str] = (),
         tid: Optional[str] = None, last: bool = False) -> Landing:
    """Work out what a command sets, and refuse it here if it may not run. Saves nothing.

    `must` says the command needs a stage from the agent the branch was made for. `line` is an
    update, which has a place even without a stage. `links` are what a question links: at Merge
    ready it is about the open pull requests among them. `tid` is the task of a caller in none.
    `last` says those are the task's last, which only its main agent knows.
    """
    stage = parse(stage) if stage is not None else None
    tid = (tasks.of_agent(db, me) or tid) if ready(db) else None
    if tid is None:
        return Landing(notes=["you are in no task, so there is no stage to set"] if stage
                       else [])
    if last and stage != MERGE_READY:
        raise Refused(_LAST)
    if must and stage is None and made_for(db, me):
        raise Refused(f"say what stage the work is at. Nothing was sent, saved or started. "
                      f"{_named()}")
    if stage is None and not line:
        return Landing()
    past = History(db)
    about = {found[0].lower() for found in map(tasks.github_url, links) if found} \
        if stage == MERGE_READY else set()
    rows = [r for url, r in past.prs.items() if url in about and r["task_id"] == tid
            and r["state"] == "open" and counts(r)]
    out = Landing(stage=stage, merge=bool(rows), last=last)
    if last and not rows:
        raise Refused(_LAST)
    if last and past.life(me, 2 ** 62) not in past.mains:
        raise Refused("only the task's main agent can say --last. Leave it out, and nothing "
                      "else changes. Nothing was sent")
    if not rows and tasks.of_agent(db, me) is None:
        return Landing(notes=["you are in no task, so there is no stage to set"])
    if not rows:
        out.branch, out.was = place(past, tid, me, cwd)
        out.worktree = str(Path(cwd).resolve())
        rows = past.open_prs(past.branch(tid, out.was or out.branch))
    out.prs = [r["url"] for r in rows]
    out.titles = [r["title"] or r["url"] for r in rows]
    out.own = not rows
    if stage and (held := [r["url"] for r in rows if r["stage"] == MERGING]):
        out.notes.append(f"sb is merging {' and '.join(held)}, so that stage stays Merging")
        out.prs = [u for u in out.prs if u not in held] or out.prs
        if set(out.prs) <= set(held):
            out.stage, out.merge = None, False
    return out


def save(db: sqlite3.Connection, landing: Landing) -> dict:
    """Write the stage inside the caller's transaction. -> the fields its event carries."""
    if landing.stage:
        for url in landing.prs:
            set_pr(db, url, landing.stage, store.now())
    return landing.payload()


def set_pr(db: sqlite3.Connection, url: str, stage: str, at: int) -> None:
    """Save the stage of an open pull request. The same one again keeps its age."""
    db.execute("UPDATE task_prs SET stage_at=CASE WHEN stage=? THEN stage_at ELSE ? END, "
               "stage=?, stage_assumed=0 WHERE url=? AND state='open' "
               "AND COALESCE(stage, '')!=?", (stage, at, stage, url, MERGING))


def others(db: sqlite3.Connection, me: str, landing: Landing) -> list[str]:
    """One line for each open pull request of this agent's that the command did not set."""
    return [f"still open, {r['stage'] or 'no stage'}: {r['title'] or r['url']} {r['url']}"
            for r in (linked_open(db, me) if ready(db) else []) if r["url"] not in landing.prs]


def said(landing: Landing) -> str:
    """`Building, on the pull request "Export"`, for the command that set it."""
    where = " and ".join(f'"{t}"' for t in landing.titles)
    where = f"on the pull request {where}" if where else \
        f"on the branch {landing.branch}" if landing.branch else "on the task"
    return ", ".join(x for x in (landing.stage, where) if x)


def update(db: sqlite3.Connection, me: str, text: str, *, more: Optional[str] = None,
           stage: Optional[str] = None, cwd: Path) -> Landing:
    """Add one entry to the timeline, and change the stage if one is given."""
    tid = None if me == tasks.HUMAN else tasks.ensure(db, me)
    if tid is None:
        raise ValueError("`sb update` is for an agent that works in a task, and you are in none")
    landing = plan(db, me, stage=stage, cwd=cwd, line=True)
    with store.mutation(db):
        where = {"prs": landing.prs, **save(db, landing), **landing.place()}
        store.log_event(db, kind=UPDATE, agent=me, task_id=tid, commit=False, text=text,
                        more=more, **where)
    return landing


# ---------------------------------------------------------------------------
# Where a stage begins
# ---------------------------------------------------------------------------


def _start(db: sqlite3.Connection, tid: str, name: str, branch: Optional[str],
           stage: Optional[str] = None, **extra) -> None:
    """Logged against no agent, because an event that names one counts as its activity."""
    store.log_event(db, kind=STARTED, task_id=tid, commit=False, name=name,
                    spawn=_spawn(db, name), branch=branch, stage=stage, **extra)


def begin(db: sqlite3.Connection, name: str) -> None:
    """Record the branch a newly spawned agent is on, and start that branch if it is new."""
    row, past = store.get_agent(db, name), History(db)
    tid = row["task_id"]
    branch, _ = place(past, tid, name, row["cwd"] or "/")
    key = past.branch(tid, branch)
    new = row["branch"] == name or not (key in past.work or past.open_prs(key))
    _start(db, tid, name, branch, FIRST if new else None)


def hand_over(db: sqlite3.Connection, was: str, children: Sequence[str]) -> Optional[str]:
    """Give `was`'s branch to the first of these children that works on it. -> which one."""
    mine = store.get_agent(db, was)["branch"]
    heir = next((n for n in children if mine and store.get_agent(db, n)["branch"] == mine), None)
    tid = heir and tasks.of_agent(db, heir)
    if tid:
        past = History(db)
        _start(db, tid, heir, past.on.get(past.life(heir, 2 ** 62)), after=was)
    return heir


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

    An `sb` from before stages saves one without, also after the store was upgraded.
    """
    db.execute("UPDATE task_prs SET stage=?, stage_at=?, stage_assumed=1 WHERE state='open' "
               "AND task_id IS NOT NULL AND stage IS NULL AND COALESCE(ours, 1)=1",
               (ASSUMED, store.now()))


def opening(db: sqlite3.Connection, tid: str, branch: Optional[str],
            was: Optional[str] = None) -> dict:
    """The stage a pull request opens with, its branch's, and the updates that join it.

    It is an assumed Building where no agent gave the branch a stage, or gave it Done: that was
    for work before this pull request.
    """
    past = History(db)
    key = past.branch(tid, was or branch)
    now = past.given.get(key)
    if now and now["stage"] != DONE:
        return {"stage": now["stage"], "at": now["at"], "assumed": False,
                "joined": past.unlinked(key)}
    return {"stage": ASSUMED, "at": store.now(), "assumed": True, "joined": past.unlinked(key)}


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
