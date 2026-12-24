"""Merging: `sb` merges the approved commit once its checks pass, then cleans up after it.

One background process per repo waits for the checks, whoever is looking. It is started with
the first merge and ends when nothing is left to do. Cleanup starts from the merge GitHub
reports, so a pull request merged on GitHub gets the same as one merged here.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, Optional

from . import collector, config, newtask, pulls, stages, store, tasks, terminals
from .herdr import HerdrError

EVERY = 15                      # seconds between two looks at GitHub
TRIES = 3                       # refusals of a merge GitHub had called ready
BLOCKED_FOR = 120               # seconds GitHub may call it blocked after its checks ended
QUEUED_FOR = 3600               # seconds in the repo's own merge queue
QUIET_FOR = 300                 # seconds a close waits for agents to end their turn
LOST_FOR = 3600                 # seconds of failed looks before a merge is given back
UNSEEN_FOR = 600                # seconds without a look at GitHub while a merge is asked for
METHODS = {"MERGE": "merge", "SQUASH": "squash", "REBASE": "rebase"}
_FIELDS = tasks._VIEW_FIELDS + ",mergeable,mergeStateStatus,baseRefName"


# ---------------------------------------------------------------------------
# GitHub
# ---------------------------------------------------------------------------


def view(url: str, cwd) -> tuple[Optional[dict], Optional[str]]:
    return tasks._gh(["pr", "view", url, "--json", _FIELDS], cwd)


def judge(got: dict, head: str) -> tuple[str, str]:
    """`(merged | stop | wait | blocked | go, why)` for merging exactly `head`."""
    if got["state"] == "MERGED":
        return "merged", "it is already merged"
    if got["state"] != "OPEN":
        return "stop", "it was closed without merging"
    if got["headRefOid"] != head:
        return "stop", (f"the newest commit is now {pulls.short(got['headRefOid'])}, "
                        f"not {pulls.short(head)}")
    if got["isDraft"]:
        return "stop", "it is a draft"
    if got["mergeable"] == "CONFLICTING":
        return "stop", f"it conflicts with {got['baseRefName']}"
    if got["mergeStateStatus"] == "BEHIND":
        return "stop", f"it is behind {got['baseRefName']}, and the repo does not allow that"
    by: dict[str, list[str]] = {}
    for c in got["statusCheckRollup"] or []:
        by.setdefault(tasks.check_result(c), []).append(c.get("name") or c.get("context"))
    if "failing" in by:
        return "stop", f"these checks failed or were cancelled: {', '.join(by['failing'])}"
    if "running" in by:
        return "wait", f"these checks are still running: {', '.join(by['running'])}"
    if got["mergeable"] != "MERGEABLE":
        return "wait", "GitHub has not worked out conflicts yet"
    if got["mergeStateStatus"] == "BLOCKED":
        return "blocked", "GitHub does not allow it: a required review or check is missing"
    return "go", ""


def method(url: str, repo) -> tuple[Optional[str], Optional[str]]:
    """The repo's `merge.method`, or the one GitHub's own button would use."""
    said = config.setting("merge.method", repo=repo)
    if said:
        if said not in METHODS.values():
            return None, f"merge.method is {said!r}, and it must be merge, squash or rebase"
        return said, None
    got, error = tasks._gh(["repo", "view", url.rsplit("/pull/", 1)[0], "--json",
                            "viewerDefaultMergeMethod"], repo)
    return (None, error) if error else (METHODS[got["viewerDefaultMergeMethod"]], None)


def _change(args: list[str], repo) -> Optional[str]:
    """Run a `gh pr` command that changes a pull request. -> why it did not."""
    try:
        p = subprocess.run(["gh", "pr", *args], cwd=str(repo), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=tasks.GH_TIMEOUT * 3)
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return None if p.returncode == 0 else p.stderr.strip() or f"gh pr {args[0]} failed"


def _merge(url: str, head: str, how: str, repo) -> Optional[str]:
    """Ask GitHub to merge this one commit. -> why it did not."""
    return _change(["merge", url, f"--{how}", "--match-head-commit", head], repo)


# ---------------------------------------------------------------------------
# A pull request on top of another one
# ---------------------------------------------------------------------------


def lower(b, url: str, base: str, created: str) -> tuple[Optional[dict], Optional[str]]:
    """`(the pull request this one is on top of, None)`, or `(None, why GitHub did not say)`.

    That is the pull request whose branch is `base`. A long-lived branch, such as a release
    branch, can have a pull request of its own and is still a target in its own right. Unless
    `sb` made the branch for an agent, it counts as long-lived once something has merged into
    it. `unsure` is set when its own pull request had ended before this one was opened, because
    then GitHub cannot tell a finished branch from a long-lived one.
    """
    if base == stages.default_branch(b.repo):
        return None, None
    listing = ["pr", "list", "--repo", url.rsplit("/pull/", 1)[0], "--state"]
    found, error = tasks._gh([*listing, "all", "--head", base, "--json",
                              "number,title,url,state,baseRefName,mergedAt,closedAt,"
                              "isCrossRepository"], b.repo)
    low = max((p for p in found or [] if not p["isCrossRepository"]),
              key=lambda p: (p["state"] == "OPEN", p["number"]), default=None)
    if low is None or b.db.execute("SELECT 1 FROM events WHERE kind='fork' AND "
                                   "json_extract(payload, '$.branch')=?", (base,)).fetchone():
        return low, error
    into, error = tasks._gh([*listing, "merged", "--base", base, "--limit", "1", "--json",
                             "number"], b.repo)
    if error or into:
        return None, error
    ended = tasks._state(low)[1]
    return {**low, "unsure": bool(ended and ended < tasks._epoch(created))}, None


def _note(b, row: sqlite3.Row, kind: str, text: str, low: dict) -> None:
    store.log_event(b.db, kind=kind, task_id=row["task_id"], url=row["url"], text=text,
                    lower=low["url"])


def _move(b, row: sqlite3.Row, low: dict) -> Optional[str]:
    """Aim a pull request at what the merged one under it was aimed at. -> why it did not."""
    error = _change(["edit", row["url"], "--base", low["baseRefName"]], b.repo)
    if error is None:
        _note(b, row, stages.MOVED, f"Now aimed at {low['baseRefName']}, because "
                                    f"\"{low['title']}\" merged", low)
    return error


def follow(b, prs: list[dict]) -> list[str]:
    """Move each open pull request whose lower one has merged, and tell its agent if the lower
    one was closed instead. `prs` are `tasks.pr_line`'s. -> what could not be done."""
    heads, main = {p["branch"] for p in prs}, stages.default_branch(b.repo)
    past, failed = stages.History(b.db), []
    for p in prs:
        row = past.prs.get(p["url"].lower())
        if row is None or not stages.counts(row) or p["base"] == main or p["base"] in heads:
            continue
        low, error = lower(b, row["url"], p["base"], p["created_at"])
        if low and low.get("unsure"):
            continue                                # asked about when it is to be merged
        if low and low["state"] == "MERGED":
            error = _move(b, row, low)
        elif low and low["state"] == "CLOSED" and p["url"].lower() not in past.merging:
            _closed_under(b, row, low)
        if error:
            failed.append(f"{row['url']} is still aimed at {p['base']}: {error}")
    return failed


def _told(b, row: sqlite3.Row, low: dict) -> bool:
    """Has its agent heard already that the pull request under this one had ended?"""
    return b.db.execute(
        "SELECT 1 FROM events WHERE kind=? AND json_extract(payload, '$.url')=? "
        "AND json_extract(payload, '$.lower')=?",
        (stages.UNDER_ENDED, row["url"], low["url"])).fetchone() is not None


def _closed_under(b, row: sqlite3.Row, low: dict) -> None:
    """Tell the agent of a pull request, once, that the one under it will not merge."""
    if _told(b, row, low):
        return
    to = pulls.receiver(stages.History(b.db), row, tasks._checked_out(b.repo))
    out = pulls._Letters(b, row, by=tasks.BY_SB)
    with store.mutation(b.db):
        if to:
            out.write(to, out.say("lower_closed", "", lower=low["url"],
                                  base=low["baseRefName"]))
        out.log(stages.UNDER_ENDED, lower=low["url"],
                text=f"\"{low['title']}\", which this is on top of, was closed without merging")
    out.ring()


# ---------------------------------------------------------------------------
# Starting and stopping
# ---------------------------------------------------------------------------


def begin(out: "pulls._Letters", head: str, *, by: str, to: dict,
          close: Optional[bool]) -> None:
    """Put a pull request at Merging, inside the caller's transaction.

    `close` is whether the task closes after it. None leaves that to what was said before.
    """
    out.db.execute("UPDATE task_prs SET stage=?, stage_at=?, stage_assumed=0 WHERE url=?",
                   (stages.MERGING, store.now(), out.row["url"]))
    out.log(stages.BEGAN, agent=None if by == tasks.HUMAN else by, head=head, by=by,
            to=to["name"], spawn=to["spawn"], close=close, stage=stages.MERGING)


def stop(b, url: str, said: dict, why: str) -> None:
    """Give a merge back to its agent, or to the person when none of the task's is open."""
    checked_out = tasks._checked_out(b.repo)
    with store.mutation(b.db):
        past = stages.History(b.db)
        now = past.merging.get(url.lower())
        if now is None or now["id"] != said["id"]:
            return
        row = past.prs[url.lower()]
        to = next((m["name"] for m in past.agents.get(row["task_id"], []) if not m["closed"]
                   and (m["name"], m["spawn"]) == (said["to"], said["spawn"])), None) \
            or pulls.receiver(past, row, checked_out)
        stage = stages.ASSUMED if to else stages.MERGE_READY
        b.db.execute("UPDATE task_prs SET stage=?, stage_at=?, stage_assumed=0 WHERE url=?",
                     (stage, store.now(), row["url"]))
        out = pulls._Letters(b, row, by=tasks.BY_SB)
        if to:
            out.write(to, out.say("merge_stopped", said["head"], why=why))
        out.log(stages.STOPPED, head=said["head"], why=why, to=to, stage=stage)
    out.ring()


# ---------------------------------------------------------------------------
# Closing helpers and the task
# ---------------------------------------------------------------------------


def _close_helpers(b, row: sqlite3.Row, to: Optional[str] = None) -> list[str]:
    """Close the finished helpers on this pull request's branch. -> their names.

    The main agents stay, and so does the agent the pull request is the work of. `b.cleanup`
    itself refuses one with running children, an open question or unread mail. It also closes
    everything under the agent it is given, so one above an open agent stays open too.
    """
    past = stages.History(b.db)
    found, url = past.agents.get(row["task_id"], []), row["url"].lower()
    key = past._pr_key(url)
    on = set(tasks.on_branch(found, row["branch"], tasks._checked_out(b.repo)))
    closed = []
    for m in reversed(found):
        life = (m["name"], m["spawn"])
        if m["closed"] or m["state"] != "done" or m["name"] == to or life in past.mains \
                or life == past.linkers.get(url) \
                or not (m["name"] in on or past.branch(row["task_id"], past.on[life]) == key) \
                or stages.made_for(b.db, m["name"]) or b._busy(m["name"]) \
                or b.pane_holding_descendants(m["name"]) \
                or tasks._git(m["cwd"], "status", "--porcelain") != "":
            continue
        with contextlib.suppress(ValueError, HerdrError):
            closed += b.cleanup([m["name"]], me=tasks.HUMAN)
    return closed


def in_the_way(b, url: str, head: Optional[str]) -> list[str]:
    """What keeps the task open once `head` of this pull request is merged, in words."""
    db, past = b.db, stages.History(b.db)
    row = past.prs[url.lower()]
    tid, url = row["task_id"], row["url"].lower()
    found = past.agents.get(tid, [])
    live = [m for m in found if not m["closed"]]
    out = [f"Another pull request is open: {p['title'] or p['url']}" for u, p in past.prs.items()
           if p["task_id"] == tid and p["state"] == "open" and u != url]
    here = {past.branch(tid, past.on[(m["name"], m["spawn"])]) for m in live}
    own = past._pr_key(url)
    names = {past.branch(tid, name): name for name in past.on.values()} | {own: row["branch"]}
    out += [f"The work on {key[1] or 'no branch'} is at {x['stage']}"
            for key, x in past.work.items()
            if key[0] == tid and x["stage"] != stages.DONE and (x["given"] or x["assumed"])
            and not ((key == own or key not in here) and _landed(
                b.repo, names.get(key, key[1]), head))]
    mains = [m for m in live if (m["name"], m["spawn"]) in past.mains]
    asked = {past.last.get(url), past.linkers.get(url)}
    for m in live:
        life = (m["name"], m["spawn"])
        if m["state"] not in store.LIVE_STATES or (
                life in past.mains and (len(mains) == 1 or life in asked)):
            continue
        out.append(f"{m['name']} has not finished")
    out += [f"{q['asker']} has an open question: {q['body']}" for q in db.execute(
        "SELECT * FROM questions WHERE state='open' AND task_id=? ORDER BY id", (tid,))
        if past.merges.get(q["id"]) != [url]]
    main = Path(b._primary_checkout()).resolve()
    for cwd in sorted({str(Path(m["cwd"]).resolve()) for m in found if m["cwd"]}):
        if Path(cwd) != main and Path(cwd).is_dir():
            out += _unsaved(cwd, head)
    try:
        shells = terminals.closing(b.h, db, main, tid)["close"]
    except HerdrError as e:
        return [*out, f"herdr did not say what its terminals run: {e.message}"]
    return out + [f"The terminal {x['name']} is running {x['running'] or x['agent']}"
                  for x in shells if x["running"] or x["agent"]]


def _landed(repo, branch: Optional[str], head: Optional[str]) -> bool:
    """Whether everything on `branch` is in the merged commit."""
    return bool(branch and head) and tasks._git(
        repo, "merge-base", "--is-ancestor", f"refs/heads/{branch}", head) is not None


def _unsaved(cwd: str, merged: Optional[str]) -> list[str]:
    """What only this worktree has. A merged commit is not counted, however it was merged."""
    known = [merged] if merged and tasks._git(
        cwd, "cat-file", "-e", f"{merged}^{{commit}}") is not None else []
    dirty = tasks._git(cwd, "status", "--porcelain")
    ahead = tasks._git(cwd, "rev-list", "--count", "HEAD", "--not", "--remotes", *known)
    if dirty is None or ahead is None:
        return [f"git could not read {cwd}"]
    return [f"{n} {what} in {cwd}" for n, what in (
        (len(dirty.splitlines()), "uncommitted change(s)"), (int(ahead), "unpushed commit(s)"))
        if n]


def closing(b, url: str, head: str) -> dict:
    """What the page says about closing the task after this merge."""
    return {"in_the_way": in_the_way(b, url, head),
            "last": url.lower() in stages.History(b.db).last}


def _clean(b, merge: sqlite3.Row) -> None:
    """Everything that follows one merge. Leaves it for later while an agent is mid-turn."""
    db, p, past = b.db, json.loads(merge["payload"]), stages.History(b.db)
    url = p["url"].lower()
    while url not in past.prs and url in past.renamed:
        url = past.renamed[url]
    row = past.prs.get(url)
    task = row and tasks.resolve(db, row["task_id"])
    if row is None or task["closed_at"]:
        store.log_event(db, kind=stages.CLEANED, url=url, merge=merge["id"])
        return
    above, _ = tasks._gh(["pr", "list", "--repo", url.rsplit("/pull/", 1)[0], "--state", "open",
                          "--base", row["branch"], "--json", tasks._LIST_FIELDS], b.repo)
    follow(b, [tasks.pr_line(x) for x in above or []])
    helpers = _close_helpers(b, row)
    if helpers:
        store.log_event(db, kind=stages.HELPED, task_id=task["id"], url=url, closed=helpers)
    closes = past.closes.get(url, url in past.last)
    busy = [m["name"] for m in past.agents.get(task["id"], [])
            if not m["closed"] and b._busy(m["name"])] if closes else []
    if busy and store.now() - merge["created_at"] < QUIET_FOR:
        return
    asked = [q for q in pulls._merge_questions(db, past, row) if all(
        past.prs[u]["state"] != "open" for u in past.merges[q["id"]] if u in past.prs)]
    for q in asked:
        b.record_answer(q, "Merged", by=tasks.BY_SB)
    left = in_the_way(b, url, past.heads.get(url)) if closes else []
    left += [f"{n} is still working" for n in busy]
    closed = False
    if closes and not left:
        try:
            tasks.close(b, task["id"], me=tasks.HUMAN, by=tasks.BY_SB)
            closed = True
        except (ValueError, HerdrError) as e:
            left = [str(e)]
    out = pulls._Letters(b, row, by=tasks.BY_SB)
    with store.mutation(db):
        if not closed:
            done = {m["name"] for m in past.agents.get(task["id"], [])
                    if m["closed"] or m["state"] == "done"}
            to = pulls.receiver(past, row, tasks._checked_out(b.repo))
            told = (past.approvals.get(url) or {}).get("to")
            for name in {q["asker"] for q in asked} | {to, told} - {None}:
                if name not in done and store.get_agent(db, name) is not None:
                    out.write(name, out.say("merged", past.heads.get(url) or ""))
        out.log(stages.CLEANED, merge=merge["id"], left=left)
    out.ring()


# ---------------------------------------------------------------------------
# The process that waits
# ---------------------------------------------------------------------------


def _merging(db: sqlite3.Connection) -> list[str]:
    return [r["url"] for r in db.execute(
        "SELECT url FROM task_prs WHERE stage=? AND task_id IS NOT NULL", (stages.MERGING,))]


def _unclean(db: sqlite3.Connection) -> list[sqlite3.Row]:
    """The merges seen whose cleanup is still to do. One from an older `sb` is not marked."""
    return db.execute(
        "SELECT * FROM events WHERE kind='pr_merged' AND json_extract(payload, '$.clean') "
        "AND id NOT IN (SELECT json_extract(payload, '$.merge') FROM events WHERE kind=?) "
        "ORDER BY id", (stages.CLEANED,)).fetchall()


def pending(db: sqlite3.Connection) -> bool:
    return stages.ready(db) and bool(_merging(db) or _unclean(db))


def _step(b, url: str, seen: dict) -> None:
    """Look at one merge once, and give it back when the looks have failed for too long."""
    said = stages.History(b.db).merging.get(url.lower())
    if said is None:
        return
    try:
        error = _look(b, url, seen)
    except Exception as e:                      # noqa: BLE001 — counted, and given back below
        error = str(e) or type(e).__name__
        store.log_event(b.db, kind="merge_failed", error=error, url=url)
    lost = seen.setdefault("lost", {})
    if error is None:
        lost.pop(said["id"], None)
    elif store.now() - lost.setdefault(said["id"], store.now()) >= LOST_FOR:
        stop(b, url, said, f"sb could not go on for an hour: {error}")


def _wait_for(b, row: sqlite3.Row, said: dict, low: dict) -> Optional[str]:
    """Hold a merge until the pull request under it has merged. -> what failed."""
    if low.get("unsure"):
        at, to = low["baseRefName"], low["url"]
        was, first = ("merged", "") if low["state"] == "MERGED" else (
            "closed without merging", "take that one's commits out and ")
        stop(b, row["url"], said, f"it is aimed at the branch of {to}, which was {was} before "
                                  f"this one was opened. If it belongs in {at}, {first}run "
                                  f"`gh pr edit {row['url']} --base {at}`. If it is meant for that branch, "
                                  f"ask again and sb merges it there")
        _note(b, row, stages.UNDER_ENDED, "", low)
    elif low["state"] == "MERGED":
        return _move(b, row, low)
    elif low["state"] == "CLOSED":
        stop(b, row["url"], said, f"the pull request it is on top of, {low['url']}, was closed "
                                  f"without merging")
        _note(b, row, stages.UNDER_ENDED, "", low)
    elif not said["held"]:
        _note(b, row, stages.HELD, f"Waiting for \"{low['title']}\" to merge first", low)
    return None


def _look(b, url: str, seen: dict) -> Optional[str]:
    """Do what can be done now for one merge. `seen` is kept between looks. -> what failed."""
    past = stages.History(b.db)
    said = past.merging.get(url.lower())
    if said is None:
        return None
    if not said["helped"]:
        closed = _close_helpers(b, past.prs[url.lower()], said["to"])
        store.log_event(b.db, kind=stages.HELPED, task_id=past.prs[url.lower()]["task_id"],
                        url=url, closed=closed)
    mine = seen.setdefault(said["id"], {"refused": 0, "blocked": None, "queued": None})
    got, error = view(url, b.repo)
    if error:
        if tasks.NOT_THERE in error:
            stop(b, url, said, "GitHub has no such pull request any more")
            return None
        return error
    what, why = judge(got, said["head"])
    if what in ("go", "blocked"):
        low, error = lower(b, url, got["baseRefName"], got["createdAt"])
        if error:
            return error
        if low and not (low.get("unsure") and _told(b, past.prs[url.lower()], low)):
            mine["blocked"] = None
            return _wait_for(b, past.prs[url.lower()], said, low)
    if what == "blocked":
        mine["blocked"] = mine["blocked"] or store.now()
        if store.now() - mine["blocked"] >= BLOCKED_FOR:
            stop(b, url, said, why)
        return None
    mine["blocked"] = None
    if what == "go":
        how, error = method(url, b.repo)
        if (stages.History(b.db).merging.get(url.lower()) or {}).get("id") != said["id"]:
            return None
        error = error or _merge(url, said["head"], how, b.repo)
        got, unread = view(url, b.repo)
        if unread:
            return unread
        if got["state"] != "MERGED":
            if error is None:
                mine["queued"] = mine["queued"] or store.now()
                if store.now() - mine["queued"] >= QUEUED_FOR:
                    stop(b, url, said, "GitHub took the merge an hour ago and has not done it")
            else:
                mine["refused"] += 1
                if mine["refused"] >= TRIES:
                    stop(b, url, said, f"GitHub refused: {error}")
            return None
        what = "merged"
    if what == "stop":
        stop(b, url, said, why)
    elif what == "merged":
        with store.mutation(b.db):
            tasks._saw(b.db, got, store.now(), asked=url)
    return None


@contextlib.contextmanager
def _turn(db: sqlite3.Connection) -> Iterator[bool]:
    """Whether this process is the one that waits. The lock goes with the process."""
    home = Path(db.execute("PRAGMA database_list").fetchone()["file"]).parent
    with open(home / "merge.lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def watch(b) -> None:
    """Merge what is to be merged and clean up after it, until nothing is left to do."""
    code = collector.source_signature()
    while pending(b.db):                        # again after the lock: a merge may have begun
        with _turn(b.db) as mine:
            if not mine:
                return
            seen: dict = {}
            while pending(b.db):
                for todo, args in [(_step, (u, seen)) for u in _merging(b.db)] + \
                        [(_clean, (e,)) for e in _unclean(b.db)]:
                    try:
                        todo(b, *args)
                    except Exception as e:      # noqa: BLE001 — one must not stop the rest
                        store.log_event(b.db, kind="merge_failed", error=str(e))
                for e in _unclean(b.db):
                    if store.now() - e["created_at"] >= QUIET_FOR * 4:
                        store.log_event(b.db, kind=stages.CLEANED, merge=e["id"],
                                        url=json.loads(e["payload"])["url"],
                                        left=["the cleanup failed, and `sb log` says why"])
                if not Path(__file__).exists():
                    return                      # run from a worktree that is gone by now
                if pending(b.db):
                    time.sleep(EVERY)
                now = collector.source_signature()
                if now and code and now != code:
                    os.execv(sys.executable, sys.orig_argv)


def wake(db: sqlite3.Connection, repo, *, look: bool = False) -> None:
    """Start the process that waits, if there is something to do and it is not running.

    `look` also asks GitHub, when nothing else has for a while, about a merge an agent asked
    for: the person may have made it there.
    """
    if not stages.ready(db):
        return
    where = Path(store.main_checkout(repo))
    if look and store.now() - tasks._meta(db, tasks.TRIED_AT) > UNSEEN_FOR and db.execute(
            "SELECT 1 FROM task_prs WHERE state='open' AND stage=?",
            (stages.MERGE_READY,)).fetchone():
        newtask.launch(where, ["task", "sync"])
    if pending(db):
        with _turn(db) as free:
            pass
        if free:
            newtask.launch(where, ["merges"])
