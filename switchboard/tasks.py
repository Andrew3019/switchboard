"""Tasks: what a person asked for, with its agents, pull requests, questions and files.

Agents, questions, pull requests and links each name one task. An agent whose row has been
deleted keeps its place through the last `task_joined` event of its spawn. Whether a task is
finished is worked out here on every read; only a close somebody asked for is saved.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from . import config, pr_comment, stages, store

HUMAN = config.setting("vocabulary.human")
MAIN = config.setting("vocabulary.main_role")
NEW = "new"
OTHER_TREE = "some of that work is not under you, so only a person can do this"
BY_SB = "sb"
JOINED = "task_joined"
HISTORY_READ = "task_history_read"
SPAWN_WINDOW = 600
GH_TIMEOUT = 20
OPEN_LIMIT = 100
NOT_THERE = "Could not resolve to a"
OK_AT, TRIED_AT = "tasks:github_ok_at", "tasks:github_tried_at"

ID = re.compile(r"t\d+\Z")
_GITHUB = re.compile(r"(https?://[^/\s?#]+/[^/\s?#]+/[^/\s?#]+/(pull|issues)/(\d+))(?:[/?#]\S*)?\Z",
                     re.I)
_LIST_FIELDS = ("number,title,url,headRefName,reviewDecision,isDraft,createdAt,"
                "statusCheckRollup,isCrossRepository,author,headRefOid,baseRefName")
_VIEW_FIELDS = _LIST_FIELDS + ",state,mergedAt,closedAt"


# ---------------------------------------------------------------------------
# One task
# ---------------------------------------------------------------------------


def resolve(db: sqlite3.Connection, tid: str) -> sqlite3.Row:
    """The task with this id, or the one it was moved into."""
    row = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if row is None:
        raise KeyError(f"no such task: {tid} (see: sb task list)")
    return resolve(db, row["moved_to"]) if row["moved_to"] else row


def label(row) -> str:
    """`t3 "Export reports"`, for a line a person or an agent reads."""
    return f'{row["id"]} "{row["title"]}"' if row["title"] else f'{row["id"]} (untitled)'


def of_agent(db: sqlite3.Connection, name: str) -> Optional[str]:
    row = store.get_agent(db, name)
    return store._value(row, "task_id") if row is not None else None


def elsewhere(db: sqlite3.Connection, sender: str, to: str) -> str:
    """` (task t3 "Export")` when `sender` works in a task and `to` is not in it, else ``."""
    theirs = of_agent(db, sender)
    if theirs is None or theirs == of_agent(db, to):
        return ""
    return f" (task {label(resolve(db, theirs)).replace(']', ')')})"


def chooses(db: sqlite3.Connection, me: str) -> bool:
    """May `me` start or pick a task? Only a person or a dispatcher, which are in none."""
    if me == HUMAN:
        return True
    row = store.get_agent(db, me)
    return row is not None and bool(row["is_top"])


def require_choice(db: sqlite3.Connection, me: str, what: str) -> None:
    if not chooses(db, me):
        raise ValueError(f"only a person or a dispatcher can {what}: you work inside one "
                         f"task. Report it to your parent instead")


def create(db: sqlite3.Connection, *, title: Optional[str], by: str,
           at: Optional[int] = None, commit: bool = True) -> str:
    cur = db.execute(
        "INSERT INTO tasks (id, title, created_by, created_at) "
        "SELECT 't' || (COALESCE(MAX(CAST(SUBSTR(id, 2) AS INTEGER)), 0) + 1), ?, ?, ? "
        "FROM tasks", (title, by, at or store.now()))
    tid = db.execute("SELECT id FROM tasks WHERE rowid=?", (cur.lastrowid,)).fetchone()["id"]
    if commit:
        db.commit()
    return tid


def discard(db: sqlite3.Connection, tid: str) -> None:
    """Delete a task whose first agent never started."""
    db.execute("UPDATE agents SET task_id=NULL WHERE task_id=?", (tid,))
    db.execute("DELETE FROM tasks WHERE id=?", (tid,))
    db.commit()


def reopen(db: sqlite3.Connection, tid: str, *, commit: bool = True) -> None:
    """Forget a person's close: something in the task is live again."""
    cur = db.execute("UPDATE tasks SET closed_at=NULL, closed_by=NULL "
                     "WHERE id=? AND closed_at IS NOT NULL", (tid,))
    if cur.rowcount:
        store.log_event(db, kind="task_reopened", task_id=tid, commit=False)
    if commit:
        db.commit()


def _log_join(db: sqlite3.Connection, tid: str, agent: dict) -> None:
    """Logged against no agent, because an event that names one counts as its activity."""
    store.log_event(db, kind=JOINED, task_id=tid, commit=False, **{
        k: agent[k] for k in ("name", "spawn", "role", "parent", "branch", "workspace",
                              "about", "created_at")})


def joined(db: sqlite3.Connection, name: str) -> None:
    """Record that a newly spawned agent entered the task on its row."""
    row = store.get_agent(db, name)
    spawn = db.execute("SELECT MAX(id) AS id FROM events WHERE kind='delegate' AND agent=?",
                       (name,)).fetchone()["id"]
    _log_join(db, row["task_id"], {**dict(row), "spawn": spawn})
    if stages.ready(db):
        stages.begin(db, name)
    reopen(db, row["task_id"])


# ---------------------------------------------------------------------------
# Who is in a task
# ---------------------------------------------------------------------------


def pane_closed(row) -> bool:
    """Closed by `sb cleanup` or `sb close`. Neither a report nor a crash counts."""
    return row["ended_at"] is not None and row["pane_id"] is None


def _joins(db: sqlite3.Connection) -> dict[tuple, dict]:
    """The latest join of every spawn, keyed `(name, spawn)`: names are reused."""
    out = {}
    for e in db.execute("SELECT task_id, payload, created_at FROM events WHERE kind=? "
                        "ORDER BY id", (JOINED,)):
        p = json.loads(e["payload"])
        out[(p["name"], p["spawn"])] = {**p, "task_id": e["task_id"],
                                         "joined_at": e["created_at"]}
    return out


def members(db: sqlite3.Connection) -> dict[str, list[dict]]:
    """Every agent of every task, the deleted ones included, oldest first."""
    rows = {r["name"]: r for r in db.execute("SELECT * FROM agents")}
    last = dict(db.execute("SELECT agent, MAX(id) FROM events WHERE kind='delegate' "
                           "GROUP BY agent").fetchall())
    out: dict[str, list[dict]] = {}
    for (name, spawn), j in _joins(db).items():
        row = rows.get(name)
        if row is not None and last.get(name) == spawn and row["created_at"] <= j["joined_at"]:
            continue
        out.setdefault(j["task_id"], []).append({
            "name": name, "spawn": spawn, "role": j["role"], "parent": j["parent"],
            "branch": j["branch"], "workspace": j["workspace"], "about": j["about"],
            "created_at": j["created_at"], "state": None, "closed": True, "ended_at": None,
            "deleted": True, "cwd": None})
    for name, r in rows.items():
        if r["task_id"]:
            out.setdefault(r["task_id"], []).append({
                "name": name, "spawn": last.get(name), "role": r["role"],
                "parent": r["parent"], "branch": r["branch"], "workspace": r["workspace"],
                "about": r["about"], "created_at": r["created_at"], "state": r["state"],
                "closed": pane_closed(r), "ended_at": r["ended_at"], "deleted": False,
                "cwd": r["cwd"]})
    for found in out.values():
        found.sort(key=lambda m: (m["created_at"] or 0, m["name"]))
    return out


def outside(found: list[dict], seen: Optional[set]) -> set[str]:
    """Names in `found` that are not in the caller's tree `seen` (None is no limit).

    A deleted agent has no row to place it by, so it belongs wherever its parent does.
    """
    if seen is None:
        return set()
    inside = {m["name"] for m in found if not m["deleted"] and m["name"] in seen}
    grew = True
    while grew:
        more = {m["name"] for m in found if m["deleted"] and m["name"] not in inside
                and (m["parent"] in seen or m["parent"] in inside)}
        grew = bool(more)
        inside |= more
    return {m["name"] for m in found} - inside


def _next_spawn(db: sqlite3.Connection, m: dict) -> int:
    row = db.execute("SELECT MIN(id) AS id FROM events WHERE kind='delegate' AND agent=? "
                     "AND id>?", (m["name"], m["spawn"] or 0)).fetchone()
    return row["id"] or 2 ** 62


def _ended(db: sqlite3.Connection, m: dict) -> int:
    """When an agent's pane was closed. Its row says only when it reported."""
    row = db.execute("SELECT MAX(created_at) AS at FROM events WHERE agent=? AND id>? AND id<? "
                     "AND kind IN ('cleanup', 'self_closed')",
                     (m["name"], m["spawn"] or 0, _next_spawn(db, m))).fetchone()
    return row["at"] or m["ended_at"] or m["created_at"] or 0


# ---------------------------------------------------------------------------
# Giving a task to agents that have none
# ---------------------------------------------------------------------------


def _lives(db: sqlite3.Connection) -> list[dict]:
    """One entry per spawn the store still knows, from the event log and the agent rows,
    each with the entry that roots its tree: the spawn directly under a person or a
    dispatcher."""
    lives: list[dict] = []
    by_name: dict[str, list[dict]] = {}
    for e in db.execute("SELECT id, agent, payload, created_at FROM events "
                        "WHERE kind='delegate' ORDER BY id"):
        p = json.loads(e["payload"] or "{}")
        life = {"name": e["agent"], "spawn": e["id"], "created_at": e["created_at"],
                "role": p.get("role"), "parent": p.get("parent"), "branch": p.get("branch"),
                "workspace": p.get("workspace"), "about": p.get("about"), "row": None}
        lives.append(life)
        by_name.setdefault(e["agent"], []).append(life)
    current: dict[str, dict] = {}
    for r in db.execute("SELECT * FROM agents ORDER BY created_at"):
        past = by_name.setdefault(r["name"], [])
        if not past or past[-1]["created_at"] < r["created_at"]:
            life = {"name": r["name"], "spawn": None}
            lives.append(life)
        else:
            life = past[-1]
        life.update(row=r, created_at=r["created_at"], role=r["role"], parent=r["parent"],
                    branch=r["branch"], workspace=r["workspace"], about=r["about"])
        current[r["name"]] = life

    def parent_of(life: dict) -> Optional[dict]:
        name = life["parent"]
        if not name or name == HUMAN:
            return None
        if life["row"] is not None and name in current:
            return current[name]
        before = [p for p in by_name.get(name, [])
                  if life["spawn"] is None or p["spawn"] < life["spawn"]]
        return before[-1] if before else None

    def top(life: dict) -> bool:
        if life["row"] is not None:
            return bool(life["row"]["is_top"])
        return life["role"] == MAIN and life["parent"] in (None, HUMAN)

    for life in lives:
        life["top"] = top(life)
        life["up"] = parent_of(life)
    for life in lives:
        cur, seen = life, {id(life)}
        while cur["up"] is not None and not cur["up"]["top"] and id(cur["up"]) not in seen:
            cur = cur["up"]
            seen.add(id(cur))
        life["root"] = cur
    return lives


def adopt(db: sqlite3.Connection, *, only: Optional[str] = None) -> list[str]:
    """Give every running tree with no task one of its own. -> the ids of the new tasks.

    For trees that were running before tasks existed, and for agents an older `sb` spawned.
    A tree with every pane closed is left alone. `only` limits it to one agent's tree.
    """
    homeless = [r for r in db.execute(
        "SELECT * FROM agents WHERE task_id IS NULL AND is_top=0") if not pane_closed(r)]
    if not any(only in (None, r["name"]) for r in homeless):
        return []
    made = []
    with store.mutation(db):
        lives = _lives(db)
        has = {key: j["task_id"] for key, j in _joins(db).items()}

        def task_of(life: dict) -> Optional[str]:
            if life["row"] is not None:
                return life["row"]["task_id"]
            return has.get((life["name"], life["spawn"]))

        done = set()
        for life in lives:
            row, root = life["row"], life["root"]
            if row is None or life["top"] or row["task_id"] or pane_closed(row) \
                    or id(root) in done or only not in (None, life["name"]):
                continue
            if only is None and life["spawn"] is None \
                    and store.now() - row["created_at"] < SPAWN_WINDOW:
                continue                    # still being spawned; its event is not in yet
            done.add(id(root))
            tree = [x for x in lives if x["root"] is root and not x["top"]]
            fallback = next((task_of(x) for x in tree if task_of(x)), None)
            if fallback is None:
                about = root["about"] or next(
                    (x["about"] for x in tree if x["row"] is not None and x["about"]), None)
                fallback = create(db, title=about or root["name"], by=BY_SB,
                                  at=root["created_at"], commit=False)
                store.log_event(db, kind="task_created", task_id=fallback, commit=False,
                                title=about or root["name"], by=BY_SB)
                made.append(fallback)
            for x in tree:
                if task_of(x):
                    continue
                up = x["up"]
                while up is not None and not up["top"] and up is not root and not task_of(up):
                    up = up["up"]
                tid = (task_of(up) if up is not None and not up["top"] else None) or fallback
                _log_join(db, tid, x)
                if x["row"] is not None:
                    db.execute("UPDATE agents SET task_id=? WHERE name=?", (tid, x["name"]))
                    db.execute("UPDATE questions SET task_id=? WHERE asker=? AND "
                               "task_id IS NULL AND created_at>=?",
                               (tid, x["name"], x["created_at"]))
                    if not pane_closed(x["row"]):
                        reopen(db, tid, commit=False)
    return made


def ensure(db: sqlite3.Connection, name: str) -> Optional[str]:
    """The task this agent works in, giving its tree one if it has none."""
    tid = of_agent(db, name)
    if tid is None:
        adopt(db, only=name)
        tid = of_agent(db, name)
    return tid


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _meta(db: sqlite3.Connection, key: str) -> int:
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return int(row["value"]) if row is not None else 0


def ready(db: sqlite3.Connection) -> bool:
    """Has this store been given the task tables yet?"""
    return bool(store._columns(db, "tasks")) and "task_id" in store._columns(db, "questions")


def load(db: sqlite3.Connection) -> list[dict]:
    """Every task that was not moved into another, newest first.

    `finished` is true after a close somebody asked for, or once every agent is closed, no
    pull request or question is open, and GitHub has answered since the last agent closed.
    Until then the task stays, and `unchecked` is true if GitHub was asked and did not answer.
    """
    if not ready(db):
        return []
    ok_at, tried_at = _meta(db, OK_AT), _meta(db, TRIED_AT)
    agents = members(db)
    prs: dict[str, list] = {}
    for r in db.execute("SELECT * FROM task_prs WHERE task_id IS NOT NULL ORDER BY linked_at"):
        prs.setdefault(r["task_id"], []).append({
            **dict(r), "unchecked": r["state"] == "open" and (r["checked_at"] or 0) < tried_at})
    links: dict[str, list] = {}
    for r in db.execute("SELECT * FROM task_links ORDER BY linked_at"):
        links.setdefault(r["task_id"], []).append(dict(r))
    questions: dict[str, list] = {}
    for r in db.execute(
            "SELECT q.id, q.task_id, q.asker, q.target, q.body FROM questions q JOIN agents a "
            "ON a.name=q.asker WHERE q.state='open' AND a.ended_at IS NULL "
            "AND q.task_id IS NOT NULL ORDER BY q.id"):
        questions.setdefault(r["task_id"], []).append(dict(r))
    out = []
    for r in db.execute("SELECT * FROM tasks WHERE moved_to IS NULL "
                        "ORDER BY created_at DESC, rowid DESC"):
        t = {**dict(r), "agents": agents.get(r["id"], []), "prs": prs.get(r["id"], []),
             "links": links.get(r["id"], []), "questions": questions.get(r["id"], [])}
        over = (all(m["closed"] for m in t["agents"]) and not t["questions"]
                and not any(p["state"] == "open" for p in t["prs"]))
        left = max([t["created_at"]] + [_ended(db, m) for m in t["agents"]]) if over else 0
        t["finished"] = t["closed_at"] is not None or (over and ok_at >= left)
        t["finished_at"] = (t["closed_at"] or max(
            [left] + [p["ended_at"] or 0 for p in t["prs"]])) if t["finished"] else None
        t["unchecked"] = not t["finished"] and ((over and tried_at >= left) or any(p["unchecked"] for p in t["prs"]))
        out.append(t)
    return out


def activity(task: dict, status: dict[str, dict]) -> str:
    """`status` is `sb status --json`'s agents by name. The first match wins."""
    if task["finished"]:
        return "finished"
    live = [(m, status.get(m["name"]) or {}) for m in task["agents"] if not m["closed"]]
    if (any(q["target"] == HUMAN for q in task["questions"])
            or any(s.get("your_turn") is not None for _, s in live)):
        return "needs you"
    if any(s.get("derived_state") == "working" and not s.get("gone") for _, s in live):
        return "working"
    if any(s.get("gone") or s.get("stalled") or m["state"] == "failed" for m, s in live):
        return "stuck"
    return "idle"


def report_text(payload: Optional[str]) -> Optional[str]:
    p = json.loads(payload or "{}")
    text = p.get("text") or p.get("summary")
    return text.split(" | verified: ")[0] if text else None


def files(db: sqlite3.Connection, task: dict) -> list[dict]:
    """The files linked to the task, then the ones its questions linked."""
    out = {x["target"]: {"target": x["target"], "title": x["title"]}
           for x in task["links"] if x["kind"] == "file"}
    for q in db.execute("SELECT parts FROM questions WHERE task_id=? AND parts IS NOT NULL "
                        "ORDER BY id", (task["id"],)):
        for x in json.loads(q["parts"]).get("links") or []:
            if x["kind"] == "file":
                out.setdefault(x["target"], {"target": x["target"], "title": x["title"]})
    return list(out.values())


def approved_at(past: "stages.History", url: str, head: Optional[str]) -> Optional[int]:
    """When a person approved merging this pull request, unless `head` is another commit."""
    said = past.approvals.get(url.lower())
    return said["at"] if said and head in (None, said["head"]) else None


def view(db: sqlite3.Connection, status: dict[str, dict], prs: Iterable[dict] = (),
         past: Optional["stages.History"] = None) -> list[dict]:
    """Every task as a readout shows it. `prs` is `sync`'s, for checks and review."""
    live = {p["url"]: p for p in prs}
    past = past or (stages.History(db) if stages.ready(db) else None)
    out = []
    for t in load(db):
        out.append({
            **{k: t[k] for k in ("id", "title", "created_by", "created_at", "closed_by",
                                 "finished", "finished_at", "unchecked", "agents",
                                 "questions")},
            "activity": activity(t, status),
            "prs": [{**{k: p[k] for k in ("url", "number", "branch", "title", "state",
                                          "ended_at", "unchecked")},
                     **(live.get(p["url"]) or {}),
                     **(stages.shown(p) if past else {}),
                     "approved_at": approved_at(past, p["url"], (live.get(p["url"]) or {}).get(
                         "head")) if past else None,
                     "no_summary": p["state"] == "open" and p.get("summary") == ""
                     and not p.get("summary_next")} for p in t["prs"]],
            "issues": [{"target": x["target"], "title": x["title"]}
                       for x in t["links"] if x["kind"] == "issue"],
            "files": files(db, t), "stage": past.stage(t["id"]) if past else None,
            "timeline": past.timeline(t["id"]) if past else []})
    return out


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def own_or(db: sqlite3.Connection, me: str, tid: Optional[str]) -> sqlite3.Row:
    """The task a command is about: the one named, or the caller's own."""
    if chooses(db, me):
        if tid is None:
            raise ValueError("you are in no task, so name one with --task (see: sb task list)")
        return resolve(db, tid)
    mine = ensure(db, me)
    if mine is None:
        raise ValueError("you are in no task yet")
    if tid is not None and resolve(db, tid)["id"] != mine:
        require_choice(db, me, "pick another task")
    return resolve(db, mine)


def _by(me: str) -> Optional[str]:
    return None if me == HUMAN else me


def rename(db: sqlite3.Connection, title: str, *, me: str, task: Optional[str] = None) -> dict:
    t = own_or(db, me, task)
    db.execute("UPDATE tasks SET title=? WHERE id=?", (title, t["id"]))
    store.log_event(db, kind="task_renamed", agent=_by(me), task_id=t["id"],
                    title=title, was=t["title"])
    return {"task": t["id"], "title": title}


def github_url(target: str) -> Optional[tuple[str, str, int]]:
    """`(url, "pull"|"issues", number)` for a pull request or issue URL, else None."""
    m = _GITHUB.match(target)
    return (re.sub("(?i)^http:", "https:", m[1]), m[2].lower(), int(m[3])) if m else None


def _pr_row(db: sqlite3.Connection, url: str) -> Optional[sqlite3.Row]:
    return db.execute("SELECT * FROM task_prs WHERE url=?", (url,)).fetchone()


def _save_pr(db: sqlite3.Connection, pr: dict, tid: str, *, by: Optional[str], how: str,
             checked_at: Optional[int], ours: Optional[bool], worker: Optional[str] = None,
             stage: Optional[str] = None, was: Optional[str] = None) -> None:
    """Link a pull request. It has its branch's stage, unless `stage` is given with the link.

    `was` is what the branch is called in the worktree it came from, when that is another name.
    """
    state, ended = _state(pr)
    now = stages.opening(db, tid, pr.get("headRefName"), was)
    if stage and stage != now["stage"]:
        now.update(stage=stage, at=store.now())
    if ours is False:
        now["stage"] = None
    elif state == "merged":
        now.update(stage=stages.DONE, at=ended)
    assumed = now["assumed"] and not stage and state != "merged"
    db.execute(
        "INSERT OR REPLACE INTO task_prs (url, task_id, number, branch, title, linked_by, "
        "linked_how, linked_at, state, ended_at, checked_at, ignored, ours, stage, stage_at, "
        "stage_assumed) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)",
        (pr["url"], tid, pr["number"], pr.get("headRefName"), pr.get("title"),
         worker or by or HUMAN, how, store.now(), state, ended, checked_at, ours,
         now["stage"], now["at"], assumed))
    eid = store.log_event(
        db, kind="pr_linked", agent=by, task_id=tid, commit=False, url=pr["url"], how=how,
        state=state, ours=ours, stage=now["stage"], joined=now["joined"], given=bool(stage),
        opened_at=_epoch(pr.get("createdAt")), ended_at=ended, **({"was": was} if was else {}))
    if state != "open":
        db.execute("UPDATE task_prs SET posted=? WHERE url=?", (eid, pr["url"]))


def _claim(db: sqlite3.Connection, was: sqlite3.Row, me: str, *, stage: Optional[str]) -> None:
    """An agent links a pull request its task already has."""
    claims = not chooses(db, me) and was["linked_by"] != me and (
        was["linked_how"] == "branch" or was["linked_by"] == HUMAN)
    if was["ours"] == 0 and stage:
        raise ValueError("somebody else opened that pull request, so it has no stage")
    if was["ours"] == 0 or not (claims or stage):
        return
    if stage and was["state"] != "open":
        raise ValueError(f"that pull request is already {was['state']}, so its stage is settled")
    if stage and was["stage"] == stages.MERGING:
        raise ValueError("sb is merging that pull request, so its stage stays Merging")
    if claims:
        db.execute("UPDATE task_prs SET linked_by=?, linked_how='command' WHERE url=?",
                   (me, was["url"]))
    if stage:
        stages.set_pr(db, was["url"], stage, store.now())
    store.log_event(db, kind="pr_claimed", agent=_by(me), task_id=was["task_id"], commit=False,
                    url=was["url"], stage=stage)


def viewer(url: str, cwd) -> Optional[str]:
    """The GitHub account `gh` is logged in as on this URL's host."""
    user, _ = _gh(["api", "user", "--hostname", url.split("/")[2]], cwd)
    return user.get("login") if isinstance(user, dict) else None


def _ours(pr: dict, who: Optional[str]) -> Optional[bool]:
    """Did the account `who` open this pull request? None when that is not known."""
    author = (pr.get("author") or {}).get("login")
    return author.lower() == who.lower() if author and who else None


def link(db: sqlite3.Connection, target: str, *, me: str, cwd: Path,
         task: Optional[str] = None, stage: Optional[str] = None) -> dict:
    """Tie a pull request, an issue or a file to a task. `stage` is a pull request's."""
    stage = stages.parse(stage) if stage is not None else None
    t = own_or(db, me, task)
    tid, found = t["id"], github_url(target)
    if stage and not (found and found[1] == "pull"):
        raise ValueError("--stage is for a pull request, and that is not one")
    if found and found[1] == "pull":
        pr, error = _view(found[0], cwd)
        if error and NOT_THERE in error:
            raise ValueError(f"GitHub has no pull request at {found[0]} that you can see")
        seen = store.now() if pr else None
        ours = _ours(pr, viewer(pr["url"], cwd)) if pr else None
        pr = pr or {"url": found[0], "number": found[2]}
        if stage and ours is False:
            raise ValueError("somebody else opened that pull request, so it has no stage")
        with store.mutation(db):
            was = _pr_row(db, pr["url"])
            if was is not None and was["task_id"] not in (None, tid):
                owner = resolve(db, was["task_id"])
                raise ValueError(
                    f"that pull request already belongs to task {label(owner)}. A person or "
                    f"the dispatcher can move it: sb task move {pr['url']} --to {tid}")
            if was is None or was["task_id"] is None:
                worker = me if not chooses(db, me) else _worker(
                    db, tid, pr.get("headRefName"), _checked_out(cwd))
                was = _local_name(db, pr, tid, me, cwd) if worker == me else None
                _save_pr(db, pr, tid, by=_by(me), how="command", checked_at=seen, ours=ours,
                         worker=worker, stage=stage, was=was)
                if _state(pr)[0] == "open":
                    reopen(db, tid, commit=False)
            else:
                _claim(db, was, me, stage=stage)
        return {"task": tid, "kind": "pr", "target": pr["url"], "title": pr.get("title"),
                "stage": stages.shown(_pr_row(db, pr["url"]))["stage"], "error": error}
    if found:
        issue, error = _gh(["issue", "view", found[0], "--json", "title,url"], cwd)
        kind, target, title = "issue", (issue or {}).get("url") or found[0], \
            (issue or {}).get("title")
    else:
        path = (cwd / Path(target).expanduser()).resolve()
        if not path.is_file():
            raise ValueError(f"{target!r} is not a pull request URL, an issue URL or an "
                             f"existing file")
        kind, target, title, error = "file", str(path), None, None
    cur = db.execute("INSERT OR IGNORE INTO task_links (task_id, kind, target, title, "
                     "linked_by, linked_at) VALUES (?,?,?,?,?,?)",
                     (tid, kind, target, title, me, store.now()))
    if cur.rowcount:
        store.log_event(db, kind=f"{kind}_linked", agent=_by(me), task_id=tid, target=target)
    db.commit()
    return {"task": tid, "kind": kind, "target": target, "title": title, "error": error}


def _local_name(db: sqlite3.Connection, pr: dict, tid: str, me: str, cwd) -> Optional[str]:
    """What the pull request's branch is called in the worktree of the agent linking it, if it
    was pushed under another name. Fills in the branch when GitHub did not say."""
    past = stages.History(db)
    here, was = stages.place(past, tid, me, cwd)
    said = pr.setdefault("headRefName", here)
    if said == here:
        return was
    if stages._has_branch(cwd, said) or past.open_prs(past.branch(tid, was or here)):
        return None
    head = pr.get("headRefOid")
    upstream = _git(cwd, "rev-parse", "--abbrev-ref", "@{upstream}") or ""
    pushed = upstream.strip().partition("/")[2] == said \
        and _git(cwd, "cat-file", "-e", f"{head}^{{commit}}") is not None
    return here if pushed or (_git(cwd, "rev-parse", "HEAD") or "").strip() == head else None


def ignore(db: sqlite3.Connection, target: str, *, me: str) -> dict:
    """Stop listing a pull request that belongs to no task."""
    require_choice(db, me, "ignore a pull request")
    found = github_url(target)
    if not found or found[1] != "pull":
        raise ValueError(f"{target!r} is not a pull request URL")
    with store.mutation(db):
        was = _pr_row(db, found[0])
        if was is not None and was["task_id"]:
            raise ValueError(f"that pull request belongs to task "
                             f"{label(resolve(db, was['task_id']))}, so it cannot be ignored")
        if was is None:
            db.execute("INSERT INTO task_prs (url, number, linked_by, linked_at, ignored) "
                       "VALUES (?,?,?,?,1)", (found[0], found[2], me, store.now()))
            store.log_event(db, kind="pr_ignored", agent=_by(me), commit=False, url=found[0])
    return {"ignored": found[0]}


def _put_agents(db: sqlite3.Connection, moving: Iterable[dict], src: str, dst: str) -> None:
    for m in moving:
        _log_join(db, dst, m)
        if not m["deleted"]:
            db.execute("UPDATE agents SET task_id=? WHERE name=?", (dst, m["name"]))
        db.execute("UPDATE questions SET task_id=? WHERE task_id=? AND asker=?",
                   (dst, src, m["name"]))


def _put_rest(db: sqlite3.Connection, src: str, dst: str, where: str = "1",
              params: tuple = ()) -> None:
    """Move the links `where` picks out, dropping any the destination already has."""
    db.execute(f"UPDATE OR IGNORE task_links SET task_id=? WHERE task_id=? AND {where}",
               (dst, src, *params))
    db.execute(f"DELETE FROM task_links WHERE task_id=? AND {where}", (src, *params))


def _tree(found: list[dict], root: str) -> list[dict]:
    names, out = {root}, []
    grew = True
    while grew:
        grew = False
        for m in found:
            if m not in out and (m["name"] == root or m["parent"] in names):
                out.append(m)
                names.add(m["name"])
                grew = True
    return out


def move(db: sqlite3.Connection, what: str, to: str, *, me: str,
         seen: Optional[set] = None) -> dict:
    """Move an agent tree, a pull request, or everything in a task into another task.

    A tree takes the pull requests and links its own agents made. `to` may be `new` for a
    tree or a pull request that should have been separate work. `seen` is the caller's own
    tree, which is all it may move agents from.
    """
    require_choice(db, me, "move work between tasks")
    with store.mutation(db):
        url = github_url(what)
        whole = ID.match(what) and db.execute("SELECT 1 FROM tasks WHERE id=?",
                                               (what,)).fetchone()
        title = None
        if url:
            pr = _pr_row(db, url[0])
            if pr is None or pr["task_id"] is None:
                raise ValueError(f"that pull request is in no task: put it in one with "
                                 f"sb task link {url[0]} --task <id>")
            src, title = pr["task_id"], pr["title"] or pr["branch"] or f"Pull request {url[2]}"
        elif whole:
            src = resolve(db, what)["id"]
            if to == NEW:
                raise ValueError(f"everything in {src} is already a task of its own")
        else:
            agent = store.get_agent(db, what)
            if agent is None or not agent["task_id"]:
                raise KeyError(f"no agent in a task, task or linked pull request: {what}")
            boss = agent["parent"] and store.get_agent(db, agent["parent"])
            if boss and boss["task_id"]:
                raise ValueError(f"{what} works under {agent['parent']}, and an agent and "
                                 f"everything under it stay in one task. Move the top of "
                                 f"its tree")
            src, title = agent["task_id"], agent["about"]
        dst = create(db, title=title, by=me, commit=False) if to == NEW \
            else resolve(db, to)["id"]
        if dst == src:
            raise ValueError(f"it is already in task {dst}")
        found = members(db).get(src, [])
        moved: list[dict] = []
        if url:
            db.execute("UPDATE task_prs SET task_id=? WHERE url=?", (dst, pr["url"]))
            live = pr["state"] == "open"
        else:
            moved = found if whole else _tree(found, what)
            if outside(moved, seen):
                raise ValueError(OTHER_TREE)
            _put_agents(db, moved, src, dst)
            if whole:
                db.execute("UPDATE questions SET task_id=? WHERE task_id=?", (dst, src))
                prs = [r["url"] for r in db.execute(
                    "SELECT url FROM task_prs WHERE task_id=?", (src,))]
                _put_rest(db, src, dst)
            else:
                names = {m["name"] for m in moved}
                others = {m["branch"] for m in found if m["name"] not in names}
                branches = {m["branch"] for m in moved} - others - {None}
                prs = [r["url"] for r in db.execute(
                    "SELECT url, linked_by, branch FROM task_prs WHERE task_id=?", (src,))
                    if r["linked_by"] in names or r["branch"] in branches]
                _put_rest(db, src, dst, f"linked_by IN ({','.join('?' * len(names))})",
                          tuple(names))
            db.executemany("UPDATE task_prs SET task_id=? WHERE url=?",
                           [(dst, u) for u in prs])
            live = any(not m["closed"] for m in moved) or any(
                _pr_row(db, u)["state"] == "open" for u in prs)
        left = members(db).get(src) or any(
            db.execute(f"SELECT 1 FROM {t} WHERE task_id=?", (src,)).fetchone()
            for t in ("task_prs", "task_links", "questions"))
        if whole or not left:
            db.execute("UPDATE tasks SET moved_to=? WHERE id=?", (dst, src))
        for tid in (src, dst):
            store.log_event(db, kind="task_moved", agent=_by(me), task_id=tid, commit=False,
                            what=what, source=src, into=dst)
        if live:
            reopen(db, dst, commit=False)
    return {"moved": what, "from": src, "to": dst, "agents": [m["name"] for m in moved]}


def close_preview(b, tid: str, *, me: str) -> dict:
    """What closing this task would take with it. Changes nothing."""
    from . import terminals
    require_choice(b.db, me, "close a task")
    t = next(x for x in load(b.db) if x["id"] == resolve(b.db, tid)["id"])
    live = [m["name"] for m in t["agents"] if not m["closed"]]
    main = Path(b._primary_checkout()).resolve()
    shells = terminals.closing(b.h, b.db, main, t["id"])
    dry = b.cleanup(live, force=True, dry_run=True, me=me,
                    without=[x["pane"] for x in shells["close"]],
                    keep=[x["pane"] for x in shells["keep"]]) if live else []
    going_too = [x for x in shells["other"] if x["pane"] in getattr(dry, "terminals", [])]
    spaces = [store.get_workspace(b.db, n) for n in getattr(dry, "spaces", [])]
    going = {str(Path(w["checkout"]).resolve()): w["branch"] for w in spaces}
    questions = [dict(q) for q in b.db.execute(
        "SELECT id, asker, target, body, task_id FROM questions WHERE state='open' ORDER BY id")
        if q["task_id"] == t["id"] or q["asker"] in live or q["target"] in live]
    work = []
    for cwd in sorted({m["cwd"] for m in t["agents"] if m["cwd"]}):
        if Path(cwd).resolve() == main or str(Path(cwd).resolve()) in going or not Path(cwd).is_dir():
            continue
        dirty = _git(cwd, "status", "--porcelain") or ""
        ahead = _git(cwd, "rev-list", "--count", "HEAD", "--not", "--remotes") or "0"
        if dirty or int(ahead):
            work.append({"worktree": cwd, "uncommitted": len(dirty.splitlines()),
                         "unpushed": int(ahead)})
    return {"task": t["id"], "title": t["title"], "closing": list(dry),
            "terminals": shells["close"] + going_too, "terminals_kept": shells["keep"],
            "refused": [list(x) for x in getattr(dry, "refused", [])],
            "questions": questions, "work": work,
            "removed": [{"worktree": w, "branch": branch} for w, branch in going.items()],
            "prs": [{k: p[k] for k in ("url", "number", "title")}
                    for p in t["prs"] if p["state"] == "open"]}


def close(b, tid: str, *, me: str, by: Optional[str] = None) -> dict:
    """Close a task: its terminals, its agents' panes and its open questions.

    `by` is who is written down as having closed it, when that is not the caller.

    The terminals go first, because one with something running keeps its worktree. Nothing on
    GitHub changes.
    """
    from . import terminals
    require_choice(b.db, me, "close a task")
    db, t = b.db, resolve(b.db, tid)
    seen = b.tree_of(me)
    asked = {r["asker"] for r in db.execute(
        "SELECT asker FROM questions WHERE task_id=? AND state='open'", (t["id"],))}
    if outside(members(db).get(t["id"], []), seen) or (seen is not None and asked - seen):
        raise ValueError(OTHER_TREE)
    shells = terminals.closing(b.h, db, Path(b._primary_checkout()), t["id"])
    for x in shells["close"]:
        b.h.close_pane(x["pane"])
    live = [m["name"] for m in members(db).get(t["id"], []) if not m["closed"]]
    closed = b.cleanup(live, force=True, me=me,
                       keep=[x["pane"] for x in shells["keep"]]) if live else []
    still = [m["name"] for m in members(db).get(t["id"], []) if not m["closed"]]
    if still:
        why = dict(getattr(closed, "refused", []))
        raise ValueError(f"task {t['id']} is still open, because these agents would not "
                         f"close: " + "; ".join(f"{n} ({why.get(n, 'no reason given')})"
                                                for n in still))
    b.drop_task_questions(t, by=me)
    db.execute("UPDATE tasks SET closed_at=?, closed_by=? WHERE id=?",
               (store.now(), by or me, t["id"]))
    ran = [{k: x[k] for k in ("name", "running")} for x in shells["close"]]
    store.log_event(db, kind="task_closed", agent=_by(me), task_id=t["id"],
                    closed=list(closed), terminals=ran, by=by)
    return {"task": t["id"], "title": t["title"], "closed": list(closed), "terminals": ran}


# ---------------------------------------------------------------------------
# GitHub
# ---------------------------------------------------------------------------


def _git(cwd, *args: str) -> Optional[str]:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                       timeout=GH_TIMEOUT)
    return p.stdout if p.returncode == 0 else None


def _gh(args: list[str], cwd, send: Optional[dict] = None) -> tuple[Any, Optional[str]]:
    """`(parsed JSON, None)`, or `(None, why not)`. `send` is a JSON body for `gh api`."""
    try:
        p = subprocess.run(["gh", *args, *(["--input", "-"] if send else [])], cwd=str(cwd),
                           input=json.dumps(send) if send else None, capture_output=True,
                           text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    if p.returncode != 0:
        return None, p.stderr.strip() or f"gh {args[0]} {args[1]} failed"
    return json.loads(p.stdout or "null"), None


def _view(url: str, cwd) -> tuple[Optional[dict], Optional[str]]:
    return _gh(["pr", "view", url, "--json", _VIEW_FIELDS], cwd)


def _epoch(stamp: Optional[str]) -> Optional[int]:
    return int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()) \
        if stamp else None


def _state(pr: dict) -> tuple[str, Optional[int]]:
    """`(open|merged|closed, when it ended)`. `gh pr list` of open ones carries no state."""
    state = (pr.get("state") or "open").lower()
    return state, _epoch(pr.get("mergedAt") or pr.get("closedAt")) if state != "open" else None


def check_result(check: dict) -> str:
    """`passing`, `failing`, `skipped` or `running`, for one check GitHub reports."""
    said = check.get("conclusion") or check.get("state") or check.get("status")
    if said in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "STALE", "ACTION_REQUIRED",
                "STARTUP_FAILURE"):
        return "failing"
    return {"SUCCESS": "passing", "NEUTRAL": "skipped", "SKIPPED": "skipped"}.get(said, "running")


def pr_line(pr: dict) -> dict:
    """What a readout shows of an open pull request."""
    review = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes requested",
              "REVIEW_REQUIRED": "review pending"}.get(pr.get("reviewDecision") or "",
                                                      "no review yet")
    checks = {check_result(c) for c in pr.get("statusCheckRollup") or []}
    check = None if not checks else "checks failing" if "failing" in checks \
        else "checks running" if "running" in checks else "checks passing"
    return {"number": pr["number"], "title": pr["title"], "url": pr["url"],
            "branch": pr["headRefName"], "draft": bool(pr["isDraft"]), "review": review,
            "checks": check, "created_at": pr["createdAt"], "head": pr.get("headRefOid"),
            "base": pr.get("baseRefName")}


def _checked_out(repo) -> dict[Path, str]:
    """`{worktree: the branch it is on}`, for every worktree of the repo."""
    out, path = {}, None
    for line in (_git(repo, "worktree", "list", "--porcelain") or "").splitlines():
        if line.startswith("worktree "):
            path = Path(line[9:]).resolve()
        elif line.startswith("branch refs/heads/"):
            out[path] = line[18:]
    return out


def _worker(db: sqlite3.Connection, tid: str, branch: Optional[str],
            checked_out: dict[Path, str]) -> Optional[str]:
    """The task's main agent working on this branch, its latest if there are several."""
    on = on_branch(open_mains(members(db).get(tid, [])), branch, checked_out)
    return on[-1] if on else None


def open_mains(found: list[dict]) -> list[dict]:
    """The main agents among a task's members that are not closed, oldest first."""
    lead = stages.mains(found)
    return [m for m in found if not m["closed"] and (m["name"], m["spawn"]) in lead]


def on_branch(found: list[dict], branch: Optional[str], checked_out: dict[Path, str]) -> list[str]:
    return [m["name"] for m in found if branch
            and branch in (m["branch"], checked_out.get(Path(m["cwd"] or "/").resolve()))]


def _branches(db: sqlite3.Connection, repo: Path,
              checked_out: dict[Path, str]) -> dict[str, dict[str, int]]:
    """`{branch: {task: when its first agent started}}`, from every spawn in the event log
    and from what each live worktree has checked out now."""
    out: dict[str, dict[str, int]] = {}

    def add(branch: Optional[str], tid: str, at: Optional[int]) -> None:
        if branch:
            tasks = out.setdefault(branch, {})
            tasks[tid] = min(tasks.get(tid, at or 0), at or 0)

    main = Path(store.main_checkout(repo)).resolve()
    for tid, found in members(db).items():
        for m in found:
            add(m["branch"], tid, m["created_at"])
            here = Path(m["cwd"]).resolve() if m["cwd"] else main
            if here != main:
                add(checked_out.get(here), tid, m["created_at"])
    for j in _joins(db).values():
        add(j["branch"], j["task_id"], j["created_at"])
    return out


def _saw(db: sqlite3.Connection, pr: dict, at: int, asked: Optional[str] = None,
         who: Optional[str] = None) -> None:
    """Save what GitHub said at `at` about a linked pull request, unless newer is saved.

    `asked` is the URL it was asked about: a renamed repository answers with another one.
    """
    if asked and asked.lower() != pr["url"].lower():
        db.execute("UPDATE OR IGNORE task_prs SET url=? WHERE url=?", (pr["url"], asked))
        db.execute("DELETE FROM task_prs WHERE url=?", (asked,))
        store.log_event(db, kind="pr_renamed", commit=False, url=pr["url"], was=asked)
    row = _pr_row(db, pr["url"])
    if row is None or row["task_id"] is None or (row["checked_at"] or 0) > at:
        return
    state, ended = _state(pr)
    ours = bool(row["ours"]) if row["ours"] is not None else _ours(pr, who)
    db.execute("UPDATE task_prs SET title=?, branch=?, state=?, ended_at=?, checked_at=? "
               "WHERE url=?", (pr["title"], pr["headRefName"], state, ended, at, pr["url"]))
    if row["ours"] is None and ours is not None:
        db.execute("UPDATE task_prs SET ours=?, stage=CASE WHEN ? THEN stage END WHERE url=?",
                   (ours, ours, pr["url"]))
    if state != row["state"]:
        if state == "merged":
            db.execute("UPDATE task_prs SET stage=?, stage_at=?, stage_assumed=0 "
                       "WHERE url=? AND COALESCE(ours, 1)=1", (stages.DONE, ended, pr["url"]))
        store.log_event(db, kind="pr_reopened" if state == "open" else f"pr_{state}",
                        task_id=row["task_id"], commit=False, url=pr["url"], ended_at=ended,
                        **({"clean": True, "head": pr.get("headRefOid")}
                           if state == "merged" and ours is not False else {}))
        if state == "open":
            now = stages.opening(db, row["task_id"], pr["headRefName"])
            if row["ours"] != 0 and not now["assumed"]:
                stages.set_pr(db, pr["url"], now["stage"], now["at"])
            reopen(db, row["task_id"], commit=False)


def sync(db: sqlite3.Connection, repo: Path) -> dict:
    """Bring the task tables up to date with the running agents and with GitHub.

    Gives running trees a task, asks GitHub about the open pull requests and every linked
    one not yet merged or closed, and links an open one whose branch belongs to exactly one
    task. A failed call changes nothing saved and is returned in `error`. Last, it brings the
    comment on each pull request up to date, and `comments` says which ones could not be.
    """
    at = store.now()
    adopted = adopt(db)
    listed, error = _gh(["pr", "list", "--state", "open", "--limit", str(OPEN_LIMIT),
                         "--json", _LIST_FIELDS], repo)
    if error and ("none of the git remotes" in error or "no git remotes found" in error):
        listed, error = [], None
    listed = listed or []
    urls = {p["url"].lower() for p in listed}
    pending = [r["url"] for r in db.execute(
        "SELECT url FROM task_prs WHERE task_id IS NOT NULL AND state='open'")
        if r["url"].lower() not in urls]
    checked_out = _checked_out(repo)
    branches = _branches(db, repo, checked_out)
    unread = [r["id"] for r in db.execute(
        "SELECT id FROM tasks t WHERE created_by=? AND moved_to IS NULL AND NOT EXISTS "
        "(SELECT 1 FROM events WHERE task_id=t.id AND kind=?)", (BY_SB, HISTORY_READ))]
    old = [(b, tid) for b, tasks in branches.items() if len(tasks) == 1
           for tid in tasks if tid in unread] if not error else []
    with ThreadPoolExecutor(max_workers=8) as pool:
        viewed = list(pool.map(lambda u: _view(u, repo), pending))
        past = list(pool.map(lambda x: _gh(
            ["pr", "list", "--state", "all", "--head", x[0], "--limit", "20", "--json",
             _VIEW_FIELDS], repo), old)) if listed or not error else []
    elsewhere = [pr for pr, _ in viewed if pr]
    rows = {p["url"]: _pr_row(db, p["url"]) for p in listed + elsewhere}
    unsure = [u for u, row in rows.items() if row is None or (row["task_id"] and row["ours"] is None)]
    who = viewer(unsure[0], repo) if unsure else None
    with store.mutation(db):
        for url, (pr, _) in zip(pending, viewed):
            if pr:
                _saw(db, pr, at, asked=url, who=who)
        for pr in listed:
            _saw(db, pr, at, who=who)
        for pr in listed:
            owners = branches.get(pr["headRefName"], {})
            if len(owners) == 1 and not pr["isCrossRepository"] \
                    and _pr_row(db, pr["url"]) is None:
                tid = resolve(db, next(iter(owners)))
                worker = _worker(db, tid["id"], pr["headRefName"], checked_out)
                _save_pr(db, pr, tid["id"], by=None, how="branch", checked_at=at,
                         ours=_ours(pr, who), worker=worker)
                if _epoch(pr["createdAt"]) > (tid["closed_at"] or 0):
                    reopen(db, tid["id"], commit=False)
        stages.settle(db)
        failed = set()
        for (branch, tid), (found, why) in zip(old, past):
            if why:
                failed.add(tid)
            for pr in found or []:
                if not pr["isCrossRepository"] and _pr_row(db, pr["url"]) is None \
                        and _epoch(pr["createdAt"]) >= branches[branch][tid]:
                    _save_pr(db, pr, tid, by=None, how="branch", checked_at=at,
                             ours=_ours(pr, who))
        if not error:
            for tid in set(unread) - failed:
                store.log_event(db, kind=HISTORY_READ, task_id=tid, commit=False)
    loose = {p["url"] for p in listed if _pr_row(db, p["url"]) is None}
    if loose:
        mine, why = _gh(["pr", "list", "--state", "open", "--author", "@me", "--limit",
                         str(OPEN_LIMIT), "--json", "url"], repo)
        error = error or why
        loose &= {p["url"] for p in mine or []}
    for key in (TRIED_AT,) if error else (TRIED_AT, OK_AT):
        db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, str(max(at, _meta(db, key)))))
    db.commit()
    return {"error": error, "adopted": adopted,
            "comments": pr_comment.catch_up(db, repo) if not error else [],
            "prs": [pr_line(p) for p in listed + [p for p in elsewhere
                                                  if _state(p)[0] == "open"]],
            "no_task": [pr_line(p) for p in listed if p["url"] in loose]}
