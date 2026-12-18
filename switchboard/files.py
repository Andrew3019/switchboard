"""The Files tab of `sb web`: a task's branches, their commits, and what a run of them changed.

Only the task's own branches, the commits listed for them and the paths in a diff are served.
A merge of the default branch into a task branch is left out of a diff, so the diff shows
the branch's own work only.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from . import collector, pulls, stages, store, tasks

WORK = "work"
TIMEOUT = 30


class Refused(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _run(cwd, *args: str, index: Optional[str] = None, codes=(0,)) -> subprocess.CompletedProcess:
    env = collector.fleet_env()
    env.pop("GIT_DIR", None)
    if index:
        env["GIT_INDEX_FILE"] = index
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, env=env,
                       timeout=TIMEOUT)
    if p.returncode not in codes:
        raise Refused(500, f"git {args[0]} failed: {p.stderr.decode(errors='replace').strip()}")
    return p


def _git(cwd, *args: str, **kw) -> str:
    return _run(cwd, *args, **kw).stdout.decode(errors="replace")


def _rev(cwd, ref: str) -> Optional[str]:
    p = _run(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", codes=(0, 1))
    return p.stdout.decode().strip() or None


def _names(db: sqlite3.Connection, checkout: Path, tid: str) -> tuple[list[str], dict]:
    """The task's branch names, oldest first, and each worktree's branch."""
    checked = tasks._checked_out(checkout)
    main = Path(store.main_checkout(checkout)).resolve()
    out: list[Optional[str]] = []
    for m in tasks.members(db).get(tid, []):
        here = Path(m["cwd"]).resolve() if m["cwd"] else main
        out += [m["branch"], checked.get(here) if here != main else None]
    out += [r["branch"] for r in db.execute(
        "SELECT branch FROM task_prs WHERE task_id=? ORDER BY linked_at", (tid,))]
    return [b for b in dict.fromkeys(out) if b], checked


def _base(cwd, tip: str, head: str) -> str:
    """Where the branch left the default branch, also once it is merged into it."""
    if _run(cwd, "merge-base", "--is-ancestor", head, tip, codes=(0, 1)).returncode:
        return _git(cwd, "merge-base", tip, head).strip()
    holds = set(_git(cwd, "rev-list", "--ancestry-path", f"{head}..{tip}").split())
    path = [c for c in _git(cwd, "rev-list", "--first-parent", tip, f"^{head}").split() if c in holds]
    if not path:
        return head
    merged = _git(cwd, "rev-list", "--parents", "-n1", path[-1]).split()
    if len(merged) < 3:
        return head
    return _git(cwd, "merge-base", merged[1], head).strip()


def _work(worktree: Path) -> Optional[str]:
    """The tree of a worktree's uncommitted edits, new files included, or None when clean."""
    with tempfile.TemporaryDirectory() as d:
        index = os.path.join(d, "index")
        _run(worktree, "read-tree", "HEAD", index=index)
        _run(worktree, "add", "-A", index=index)
        tree = _git(worktree, "write-tree", index=index).strip()
    return None if tree == _git(worktree, "rev-parse", "HEAD^{tree}").strip() else tree


def _branch(checkout: Path, name: str, main: str, worktree: Optional[Path]) -> Optional[dict]:
    head = _rev(checkout, f"refs/heads/{name}") or _rev(checkout, f"refs/remotes/origin/{name}")
    tip = _rev(checkout, f"refs/heads/{main}") or _rev(checkout, f"refs/remotes/origin/{main}")
    if not head or not tip:
        return None
    base = _base(checkout, tip, head)
    commits = []
    for line in _git(checkout, "log", "--first-parent", "--reverse", "-z",
                     "--format=%H %P%x01%s", f"{base}..{head}").split("\0"):
        if line:
            shas, _, subject = line.partition("\x01")
            sha, *parents = shas.split()
            commits.append({"sha": sha, "subject": subject, "parents": parents})
    fork = commits[0]["parents"][:1] if commits else []
    on_main = set(_git(checkout, "rev-list", "--first-parent", tip,
                       *(f"^{p}" for p in fork)).split())
    for c in commits:
        parents = c.pop("parents")
        c.update(merge=len(parents) > 1, main=len(parents) > 1 and parents[1] in on_main,
                 parent=parents[0] if parents else None)
    work = _work(worktree) if worktree and worktree.is_dir() else None
    return {"name": name, "head": head, "base": base, "commits": commits, "work": work}


def _receiver(db: sqlite3.Connection, tid: str, name: str, checked: dict) -> tuple:
    """The agent a review of this branch goes to, and the open pull request it goes through."""
    rows = db.execute("SELECT * FROM task_prs WHERE task_id=? AND branch=? AND state='open' "
                      "ORDER BY linked_at DESC", (tid, name)).fetchall()
    if rows and stages.ready(db):
        past = stages.History(db)
        return pulls.receiver(past, rows[0], checked), rows[0]["url"]
    return tasks._worker(db, tid, name, checked), None


def listing(db: sqlite3.Connection, checkout: Path, tid: str) -> dict:
    """Every branch of the task with its commits, and who a review of each goes to."""
    names, checked = _names(db, checkout, tid)
    main = stages.default_branch(checkout) or "main"
    where = {b: p for p, b in checked.items()}
    out = []
    for name in names:
        if name == main or not (b := _branch(checkout, name, main, where.get(name))):
            continue
        b["to"], b["pr"] = _receiver(db, tid, name, checked)
        out.append(b)
    agents = [m["name"] for m in tasks.members(db).get(tid, []) if not m["closed"]]
    return {"main": main, "branches": out, "agents": agents}


def _without_main(cwd, before: str, merge: str) -> tuple[str, list[str]]:
    """`before` with main's side of `merge` merged in. A path that conflicts takes the
    merge commit's version, and is named."""
    second = _git(cwd, "rev-parse", f"{merge}^2").strip()
    p = _run(cwd, "merge-tree", "--write-tree", "--name-only", "--no-messages", before, second,
             codes=(0, 1))
    tree, *conflicts = [x for x in p.stdout.decode().splitlines() if x]
    if not conflicts:
        return tree, []
    with tempfile.TemporaryDirectory() as d:
        index = os.path.join(d, "index")
        _run(cwd, "read-tree", tree, index=index)
        for path in dict.fromkeys(conflicts):
            entry = _git(cwd, "ls-tree", merge, "--", path).split("\t")[0].split()
            if entry:
                _run(cwd, "update-index", "--add", "--cacheinfo",
                     f"{entry[0]},{entry[2]},{path}", index=index)
            else:
                _run(cwd, "update-index", "--force-remove", "--", path, index=index)
        return _git(cwd, "write-tree", index=index).strip(), list(dict.fromkeys(conflicts))


def span(db: sqlite3.Connection, checkout: Path, tid: str, branch: str, first: str,
         last: str) -> dict:
    """The two trees a run of the branch's listed commits is compared between."""
    names, checked = _names(db, checkout, tid)
    main = stages.default_branch(checkout) or "main"
    b = branch in names and branch != main and _branch(
        checkout, branch, main, {v: k for k, v in checked.items()}.get(branch))
    if not b:
        raise Refused(404, f"{branch} is not a branch of this task")
    run = b["commits"] + ([{"sha": WORK, "main": False}] if b["work"] else [])
    ids = [c["sha"] for c in run]
    if first not in ids or last not in ids or ids.index(first) > ids.index(last):
        raise Refused(404, "those commits are not listed for this branch")
    i, j = ids.index(first), ids.index(last)
    before = b["head"] if first == WORK else run[i]["parent"]
    if before is None:
        before = _git(checkout, "hash-object", "-t", "tree", "/dev/null").strip()
    after = b["work"] if last == WORK else last
    merges = [c["sha"] for c in run[i:j + 1] if c["main"]]
    before, conflicts = _without_main(checkout, before, merges[-1]) if merges else (before, [])
    return {"before": before, "after": after, "conflicts": conflicts}


def diff(db: sqlite3.Connection, checkout: Path, tid: str, branch: str, first: str,
         last: str) -> dict:
    s = span(db, checkout, tid, branch, first, last)
    patch = _git(checkout, "diff", "-M", "--no-color", "--no-ext-diff", "--no-textconv",
                 s["before"], s["after"])
    return {**s, "patch": patch}


def blob(db: sqlite3.Connection, checkout: Path, tid: str, branch: str, first: str, last: str,
         side: str, path: str) -> bytes:
    """One side of one file in the diff of a run."""
    s = span(db, checkout, tid, branch, first, last)
    listed = _git(checkout, "diff", "--no-renames", "--name-only", "-z", s["before"], s["after"])
    if path not in listed.split("\0") or side not in ("old", "new"):
        raise Refused(404, "that file is not in this diff")
    p = _run(checkout, "cat-file", "blob", f"{s['before' if side == 'old' else 'after']}:{path}",
             codes=(0, 128))
    if p.returncode:
        raise Refused(404, "that side of the file is empty")
    return p.stdout
