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
import time
from pathlib import Path
from typing import Optional

from . import collector, pulls, stages, store, tasks

WORK = "work"
TIMEOUT = 30
GH_AGAIN = 60
_PR_HEADS: dict[str, tuple[Optional[str], float, Optional[str]]] = {}


class Refused(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _run(cwd, *args: str, index: Optional[str] = None, codes=(0,)) -> subprocess.CompletedProcess:
    env = collector.fleet_env()
    env.pop("GIT_DIR", None)
    if index:
        env["GIT_INDEX_FILE"] = index
    p = subprocess.run(["git", "-C", str(cwd), "-c", "core.quotePath=false", *args],
                       capture_output=True, env=env,
                       timeout=TIMEOUT)
    if p.returncode not in codes:
        raise Refused(500, f"git {args[0]} failed: {p.stderr.decode(errors='replace').strip()}")
    return p


def _git(cwd, *args: str, **kw) -> str:
    return _run(cwd, *args, **kw).stdout.decode(errors="replace")


def _rev(cwd, ref: str) -> Optional[str]:
    p = _run(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", codes=(0, 1))
    return p.stdout.decode().strip() or None


def _names(db: sqlite3.Connection, checkout: Path, tid: str) -> tuple[list[str], dict, dict]:
    """The task's branch names, oldest first, each worktree's branch, and each branch's
    latest pull request."""
    checked = tasks._checked_out(checkout)
    main = Path(store.main_checkout(checkout)).resolve()
    out: list[Optional[str]] = []
    for m in tasks.members(db).get(tid, []):
        here = Path(m["cwd"]).resolve() if m["cwd"] else main
        out += [m["branch"], checked.get(here) if here != main else None]
    rows = db.execute("SELECT branch, url FROM task_prs WHERE task_id=? ORDER BY linked_at",
                      (tid,)).fetchall()
    out += [r["branch"] for r in rows]
    return [b for b in dict.fromkeys(out) if b], checked, {r["branch"]: r["url"] for r in rows}


def _pr_head(checkout: Path, url: str) -> Optional[str]:
    """The newest commit of a pull request whose branch is gone, as GitHub has it. A failed
    ask is tried again after `GH_AGAIN` seconds."""
    sha, at, why = _PR_HEADS.get(url, (None, 0.0, None))
    if not sha and time.time() - at > GH_AGAIN:
        got, why = tasks._gh(["pr", "view", url, "--json", "headRefOid"], checkout)
        sha = (got or {}).get("headRefOid")
        _PR_HEADS[url] = (sha, time.time(), why)
    if not sha:
        raise Refused(502, f"its branch is gone and GitHub did not give its head: {why}")
    return _rev(checkout, sha)


def _is_ancestor(cwd, a: str, b: str) -> bool:
    return not _run(cwd, "merge-base", "--is-ancestor", a, b, codes=(0, 1)).returncode


def _merge_base(cwd, a: str, b: str) -> Optional[str]:
    return _run(cwd, "merge-base", a, b, codes=(0, 1)).stdout.decode().strip() or None


def _tip(cwd, main: str) -> Optional[str]:
    """The default branch's newest commit: the local one, or origin's when it is ahead."""
    local, origin = _rev(cwd, f"refs/heads/{main}"), _rev(cwd, f"refs/remotes/origin/{main}")
    if local and origin and _is_ancestor(cwd, local, origin):
        return origin
    return local or origin


def _base(cwd, tip: str, head: str) -> tuple[Optional[str], str]:
    """Where the branch left the default branch, and the default branch as the branch knew
    it: its tip, or its commit before the branch was merged into it."""
    if not _is_ancestor(cwd, head, tip):
        return _merge_base(cwd, tip, head), tip
    holds = set(_git(cwd, "rev-list", "--ancestry-path", f"{head}..{tip}").split())
    path = [c for c in _git(cwd, "rev-list", "--first-parent", tip, f"^{head}").split() if c in holds]
    merged = _git(cwd, "rev-list", "--parents", "-n1", path[-1]).split() if path else []
    if len(merged) < 3:
        return head, tip
    return _merge_base(cwd, merged[1], head), merged[1]


def _work(worktree: Path) -> Optional[str]:
    """The tree of a worktree's uncommitted edits, new files included, or None when clean."""
    with tempfile.TemporaryDirectory() as d:
        index = os.path.join(d, "index")
        _run(worktree, "read-tree", "HEAD", index=index)
        _run(worktree, "add", "-A", "--ignore-errors", index=index, codes=(0, 1))
        tree = _git(worktree, "write-tree", index=index).strip()
    return None if tree == _git(worktree, "rev-parse", "HEAD^{tree}").strip() else tree


def _branch(checkout: Path, name: str, main: str, worktree: Optional[Path],
            pr: Optional[str]) -> Optional[dict]:
    head = _rev(checkout, f"refs/heads/{name}") or _rev(checkout, f"refs/remotes/origin/{name}") \
        or (pr and _pr_head(checkout, pr))
    tip = _tip(checkout, main)
    if not head or not tip:
        return None
    base, trunk = _base(checkout, tip, head)
    commits = []
    for line in _git(checkout, "log", "--first-parent", "--reverse", "-z",
                     "--format=%H %P%x01%s", f"^{base}" if base else head, head).split("\0"):
        if line:
            shas, _, subject = line.partition("\x01")
            sha, *parents = shas.split()
            commits.append({"sha": sha, "subject": subject, "parents": parents})
    fork = commits[0]["parents"][:1] if commits else []
    on_main = set(_git(checkout, "rev-list", "--first-parent", trunk,
                       *(f"^{p}" for p in fork)).split())
    for c in commits:
        parents = c.pop("parents")
        c.update(merge=len(parents) > 1, main=len(parents) > 1 and parents[1] in on_main,
                 parent=parents[0] if parents else None)
    work, error = None, None
    try:
        work = _work(worktree) if worktree and worktree.is_dir() else None
    except Refused as e:
        error = f"Uncommitted changes cannot be read: {e}"
    return {"name": name, "head": head, "trunk": trunk, "commits": commits, "work": work,
            "error": error}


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
    names, checked, prs = _names(db, checkout, tid)
    main = stages.default_branch(checkout) or "main"
    where = {b: p for p, b in checked.items()}
    out, errors = [], []
    for name in names:
        try:
            if name == main or not (b := _branch(checkout, name, main, where.get(name), prs.get(name))):
                continue
        except Refused as e:
            errors.append(f"{name}: {e}")
            continue
        b["to"], b["pr"] = _receiver(db, tid, name, checked)
        out.append(b)
    found = tasks.members(db).get(tid, [])
    return {"main": main, "branches": out, "errors": errors,
            "agents": [m["name"] for m in found if not m["closed"]],
            "mains": [m["name"] for m in tasks.open_mains(found)]}


def _without_main(cwd, before: str, main: str) -> tuple[str, list[str]]:
    """`before` with the default branch's `main` merged in. A path that conflicts takes
    the default branch's version, and is named."""
    p = _run(cwd, "merge-tree", "-z", "--write-tree", "--name-only", "--no-messages", before,
             main, codes=(0, 1))
    tree, *rest = p.stdout.decode(errors="replace").split("\0")
    conflicts = list(dict.fromkeys(rest[:rest.index("")] if "" in rest else rest))
    if not conflicts:
        return tree, []
    with tempfile.TemporaryDirectory() as d:
        index = os.path.join(d, "index")
        _run(cwd, "read-tree", tree, index=index)
        for path in conflicts:
            entry = _git(cwd, "ls-tree", main, "--", path).split("\t")[0].split()
            if entry:
                _run(cwd, "update-index", "--add", "--cacheinfo",
                     f"{entry[0]},{entry[2]},{path}", index=index)
            else:
                _run(cwd, "update-index", "--force-remove", "--", path, index=index)
        return _git(cwd, "write-tree", index=index).strip(), conflicts


def span(db: sqlite3.Connection, checkout: Path, tid: str, branch: str, first: str,
         last: str) -> dict:
    """The two trees a run of the branch's listed commits is compared between."""
    names, checked, prs = _names(db, checkout, tid)
    main = stages.default_branch(checkout) or "main"
    b = branch in names and branch != main and _branch(
        checkout, branch, main, {v: k for k, v in checked.items()}.get(branch), prs.get(branch))
    if not b:
        raise Refused(404, f"{branch} is not a branch of this task")
    run = b["commits"] + ([{"sha": WORK, "main": False}] if b["work"] else [])
    ids = [c["sha"] for c in run]
    if first not in ids or last not in ids or ids.index(first) > ids.index(last):
        raise Refused(404, "those commits are not listed for this branch")
    i, j = ids.index(first), ids.index(last)
    before = b["head"] if first == WORK else run[i]["parent"]
    after = b["work"] if last == WORK else last
    if before is None:
        empty = _git(checkout, "hash-object", "-t", "tree", "/dev/null").strip()
        return {"before": empty, "after": after, "conflicts": []}
    seen = _merge_base(checkout, b["head"] if last == WORK else last, b["trunk"])
    conflicts: list[str] = []
    if seen and not _is_ancestor(checkout, seen, before):
        before, conflicts = _without_main(checkout, before, seen)
    return {"before": before, "after": after, "conflicts": conflicts}


def diff(db: sqlite3.Connection, checkout: Path, tid: str, branch: str, first: str,
         last: str) -> dict:
    s = span(db, checkout, tid, branch, first, last)
    patch = _git(checkout, "diff", "-M", "--no-color", "--no-ext-diff", "--no-textconv",
                 "--src-prefix=a/", "--dst-prefix=b/", s["before"], s["after"])
    words = _git(checkout, "diff", "-M", "--name-status", "-z", s["before"], s["after"]).split("\0")
    names = []
    while len(words) > 1:
        status, words = words[0], words[1:]
        n = 2 if status[0] in "RC" else 1
        if status[0] == "T":
            names += [{"status": "D", "old": words[0], "new": words[0]},
                      {"status": "A", "old": words[0], "new": words[0]}]
        else:
            names.append({"status": status[0], "old": words[0], "new": words[n - 1]})
        words = words[n:]
    return {**s, "patch": patch, "names": names}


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
