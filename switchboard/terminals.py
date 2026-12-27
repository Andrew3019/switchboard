"""Terminals: the herdr panes that hold no agent of ours, and the task each belongs to.

Nothing here is saved. herdr says which checkout it made a pane's space for, git says which
branch is checked out there, and the task log says which tasks had an agent on it.
"""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import store, tasks
from .herdr import Herdr, HerdrError

BOARD = "switchboard.board"
BOARD_KEY = "board_pane:"


@dataclass
class Known:
    """What one repo's store and git say that places a pane."""
    id: str
    checkout: Path
    branches: dict[Path, str]
    agents: list[dict]
    boards: set[str]
    tasks: list[dict]
    spaces: dict[Path, set[str]] = field(default_factory=dict)


def known(db: sqlite3.Connection, rid: str, checkout: Path) -> Known:
    checkout = checkout.resolve()
    spaces: dict[Path, set[str]] = {}
    for w in store.all_workspaces(db):
        if w["checkout"]:
            spaces.setdefault(Path(w["checkout"]).resolve(), set()).add(w["name"])
    return Known(rid, checkout, {checkout: "", **tasks._checked_out(checkout)},
                 [dict(r) for r in db.execute("SELECT * FROM agents")],
                 {r["value"] for r in db.execute("SELECT value FROM meta WHERE key LIKE ?",
                                                 (BOARD_KEY + "%",))},
                 tasks.load(db), spaces)


def command(process: dict) -> str:
    """A process as a person would have typed it."""
    argv = process.get("argv") or shlex.split(process.get("name") or "")
    if not argv:
        return "something"
    if len(argv) > 1 and re.match(r"(node|python[\d.]*|ruby|bash|sh)\Z",
                                  os.path.basename(argv[0])) and not argv[1].startswith("-"):
        argv = argv[1:]
    return " ".join([os.path.basename(argv[0]), *argv[1:]])


def in_front(h: Herdr, pane: str) -> Optional[str]:
    """What runs in front of this pane's shell, or None when nothing does."""
    info = h.pane_process(pane)
    front = [p for p in info.get("foreground_processes") or []
             if p.get("pid") != info.get("shell_pid")]
    lead = next((p for p in front if p["pid"] == info.get("foreground_process_group_id")),
                front[0] if front else None)
    return command(lead) if lead else None


def running_in(h: Herdr, pane: str) -> Optional[str]:
    """`in_front`, or None as well when herdr cannot say."""
    try:
        return in_front(h, pane)
    except HerdrError:
        return None


def last_lines(h: Herdr, pane: str, count: int = 7) -> list[str]:
    """The last lines this pane printed that are not blank, or none when it cannot be read."""
    try:
        text = h.read_pane(pane, lines=60, source="recent-unwrapped")
    except HerdrError:
        return []
    return [line.rstrip() for line in text.splitlines() if line.strip()][-count:]


def _tasks_on(k: Known, where: Path) -> list[dict]:
    """The tasks that had an agent in this worktree, newest first."""
    branch, names = k.branches.get(where), k.spaces.get(where, ())
    return [t for t in k.tasks if any(
        (branch and m["branch"] == branch) or (m["workspace"] and m["workspace"] in names)
        or (m["cwd"] and Path(m["cwd"]).resolve() == where) for m in t["agents"])]


def place(panes: Iterable[dict], checkouts: dict[str, dict], repos: list[Known]) -> list[dict]:
    """Every pane that is no agent's and no status panel's, with the open tasks it is in.

    A terminal in a repo's main checkout is in no task, whatever its agents did there.
    """
    panes = list(panes)
    held = {a["terminal_id"] for k in repos for a in k.agents if a["terminal_id"]}
    out = []
    for p in panes:
        space = checkouts.get(p["workspace_id"]) or {}
        folder = p.get("foreground_cwd") or p.get("cwd") or ""
        home = Path(space.get("checkout_path") or p.get("cwd") or "/").resolve()
        where, k = next(((home, k) for k in repos if space
                         and k.checkout == Path(space["repo_root"]).resolve()), None) or max(
            ((w, k) for k in repos for w in k.branches if home.is_relative_to(w)),
            key=lambda x: len(x[0].parts), default=(home, None))
        if any(p["pane_id"] in r.boards for r in repos) and not p.get("agent") \
                or p.get("agent") and p["terminal_id"] in held:
            continue
        left = not p.get("agent") and any(
            a["pane_id"] == p["pane_id"] and a["cwd"]
            and Path(a["cwd"]).resolve() == Path(p.get("cwd") or "/").resolve()
            for r in repos for a in r.agents)
        main = k is not None and where == k.checkout
        on = _tasks_on(k, where) if k and not main else []
        open_ = [t["id"] for t in on if not t["finished"]]
        done = None if open_ or not on else {x: on[0][x] for x in ("id", "title")}
        out.append({
            "id": p["terminal_id"], "pane": p["pane_id"], "workspace": p["workspace_id"],
            "name": p.get("label") or f"Terminal {p['pane_id'].rpartition('p')[2]}",
            "named": bool(p.get("label")), "folder": folder, "worktree": str(where),
            "branch": (k.branches.get(where) or None) if k else None, "main": main,
            "repo": k.id if k else None, "tasks": open_, "finished": done,
            "agent": p.get("agent"), "state": p.get("agent_status") if p.get("agent") else None,
            "left_by_agent": left, "running": None})
    return out


def listing(h: Herdr, repos: list[Known]) -> list[dict]:
    """`place` for herdr's panes as they are now, with what runs in each.

    The empty shell an agent left behind is not a terminal of anybody's.
    """
    found = place(h.pane_list(), h.checkouts(), repos)
    for t in found:
        t["running"] = running_in(h, t["pane"])
    return [t for t in found if BOARD not in (t["running"] or "")
            and (t["running"] or not t["left_by_agent"])]


def closing(h: Herdr, db: sqlite3.Connection, checkout: Path, tid: str) -> dict:
    """The terminals closing a task takes, the ones it leaves for another open task, and the rest.

    The terminal the caller is typing in is in none of them.
    """
    here = os.environ.get("HERDR_PANE_ID")
    try:
        found = listing(h, [known(db, "", checkout)])
    except HerdrError as e:
        if e.code != "server_not_running":
            raise
        found = []
    found = [t for t in found if t["pane"] != here]
    return {"close": [t for t in found if t["tasks"] == [tid]],
            "keep": [t for t in found if tid in t["tasks"] and t["tasks"] != [tid]],
            "other": [t for t in found if tid not in t["tasks"]]}


def agent_pane(h: Herdr, agent) -> Optional[str]:
    """The pane this agent is in now, or None. A name alone proves nothing: two repos can
    each have an agent of that name."""
    for a in h.list_agents():
        if a.terminal_id and a.terminal_id == agent["terminal_id"]:
            return a.pane_id
        if not agent["terminal_id"] and a.name == agent["name"] \
                and a.pane_id == agent["pane_id"]:
            return a.pane_id
    return None


def open_in(h: Herdr, folder: Path, main: Path) -> dict:
    """A new shell in this checkout's space, made if it has none. -> its pane as herdr lists it."""
    space = next((w for w, c in h.checkouts().items()
                  if Path(c["checkout_path"]).resolve() == folder), None)
    if space:
        pane = h.create_tab(cwd=str(folder), workspace=space)
    else:
        pane = h.open_worktree(path=str(folder), cwd=str(main))["root_pane"]["pane_id"]
    return next(p for p in h.pane_list() if p["pane_id"] == pane)
