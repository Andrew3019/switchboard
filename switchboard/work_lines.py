"""Lines each task added and removed, read from git alone: no network, and nothing written."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from . import collector, store, tasks

if TYPE_CHECKING:
    from .web import Repo

GIT_TIMEOUT = 30.0
MERGE_SLACK = 300

_DIFF = ("diff", "--numstat", "-z", "-M", "--diff-algorithm=default", "--no-ext-diff",
         "--no-textconv")
_LOCK_FILES = {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum",
               "bun.lockb", "packages.lock.json", "gradle.lockfile"}
_BUILT = re.compile(r"(^|/)(([^/]*[_-])?dist|node_modules|__generated__|\.next)/")
_TESTS = re.compile(r"(^|/)(tests?|__tests__|e2e)/|(^|/)(test_[^/]*|conftest\.py)$"
                    r"|[._-](test|spec)\.[^/.]+$|Tests?\.(java|kt|cs|swift)$")

Files = list[tuple[str, int, int]]


class GitError(Exception):
    """Git could not answer, so the number it was asked for is unknown."""


def _git(cwd: Path, *args: str, stdin: Optional[str] = None) -> str:
    try:
        p = subprocess.run(["git", "-C", str(cwd), *args], input=stdin, capture_output=True,
                           text=True, errors="surrogateescape", timeout=GIT_TIMEOUT,
                           env={**collector.fleet_env(), "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(str(e)) from e
    if p.returncode != 0:
        raise GitError(p.stderr.strip())
    return p.stdout


def _numstat(text: str) -> Files:
    """`git diff --numstat -z`: a rename leaves the path empty and adds the old and new ones."""
    out, fields = [], iter(text.split("\0"))
    for field in fields:
        if not field:
            continue
        added, removed, path = field.split("\t", 2)
        if not path:
            next(fields)
            path = next(fields)
        if added != "-":
            out.append((path, int(added), int(removed)))
    return out


def _kind(path: str, mark: str) -> int:
    """0 code and docs, 1 tests, 2 generated. `mark` is the file's `linguist-generated`."""
    name = path.rsplit("/", 1)[-1]
    if mark in ("set", "true"):
        return 2
    if mark not in ("unset", "false") and (
            name in _LOCK_FILES or name.endswith(".lock") or _BUILT.search(path)):
        return 2
    return 1 if _TESTS.search(path) else 0


def _split(cwd: Path, files: Files) -> list[list[int]]:
    out = [[0, 0], [0, 0], [0, 0]]
    if files:
        said = _git(cwd, "check-attr", "-z", "--stdin", "linguist-generated",
                    stdin="".join(f"{path}\0" for path, _, _ in files)).split("\0")
        marks = dict(zip(said[0::3], said[2::3]))
        for path, added, removed in files:
            kind = out[_kind(path, marks.get(path, ""))]
            kind[0] += added
            kind[1] += removed
    return out


class Lines:
    """Reads a repo's tasks. Keep one: it remembers what cannot change between reads."""

    def __init__(self):
        self._merges: dict[tuple[Path, str], str] = {}
        self._said: dict[tuple, str] = {}
        self._splits: dict[tuple, list[list[int]]] = {}
        self._new: dict[str, tuple[tuple[int, int], Optional[int]]] = {}

    def read(self, repo: "Repo") -> dict[str, list[dict]]:
        """`{task: [{url, lines, merged}]}`, with `lines` None where git could not say.

        `lines` is `[added, removed]` for code and docs, for tests, and for generated files.
        An entry with no `url` is all the task's work that is on no pull request.
        """
        db = store.connect(path=repo.db_path, readonly=True)
        try:
            if not tasks.ready(db):
                return {}
            prs = [dict(r) for r in db.execute(
                "SELECT url, task_id, number, branch, state, ended_at FROM task_prs "
                "WHERE task_id IS NOT NULL ORDER BY number")]
            try:
                view = _Refs(repo.checkout, prs)
                self._find_merges(repo, view, prs)
            except GitError:
                view = None
            owners = tasks._branches(db, repo.checkout, view.checked_out) if view else {}
        finally:
            db.close()
        by_task: dict[str, list[dict]] = {}
        for p in prs:
            by_task.setdefault(p["task_id"], []).append(p)
        if view is None:
            return {tid: [_row(p, None) for p in mine] for tid, mine in by_task.items()}
        owned: dict[str, set[str]] = {}
        for branch, by in owners.items():
            if len(by) == 1:
                owned.setdefault(next(iter(by)), set()).add(branch)
        out = {}
        for tid in owned.keys() | by_task.keys():
            elsewhere = {p["branch"] for p in prs if p["task_id"] != tid}
            rows = self._task(repo, view, by_task.get(tid, []), owned.get(tid, set()) - elsewhere)
            if rows:
                out[tid] = rows
        return out

    def _ask(self, repo: "Repo", *args: str) -> str:
        """A git question about commits only, so its answer never changes."""
        key = (repo.git_dir, *args)
        if key not in self._said:
            self._said[key] = _git(repo.checkout, *args)
        return self._said[key]

    def _find_merges(self, repo: "Repo", view: "_Refs", prs: list[dict]) -> None:
        """Find the commit GitHub made for each merged pull request, by its number and time."""
        left = {p["number"]: p for p in prs if p["state"] == "merged" and p["ended_at"]
                and view.has(p["url"]) and (repo.git_dir, p["url"]) not in self._merges}
        if not left or not view.remote:
            return
        since = min(p["ended_at"] for p in left.values()) - MERGE_SLACK
        for line in _git(repo.checkout, "log", f"--remotes={view.remote}", f"--since=@{since}",
                         "--format=%H %ct %s").splitlines():
            commit, at, subject = line.split(" ", 2)
            said = re.match(r"Merge pull request #(\d+) from ", subject) \
                or re.search(r"\(#(\d+)\)$", subject)
            p = said and left.get(int(said[1]))
            if p and abs(int(at) - p["ended_at"]) <= MERGE_SLACK:
                self._merges[(repo.git_dir, p["url"])] = commit

    def _task(self, repo: "Repo", view: "_Refs", prs: list[dict], owned: set[str]
              ) -> list[dict]:
        lines: dict[str, Optional[list]] = {}
        seen: list[str] = []
        live: dict[str, str] = {}
        merged: dict[str, Optional[str]] = {}
        for p in sorted(prs, key=lambda p: (p["state"] == "open", p["number"]), reverse=True):
            if p["state"] == "merged":
                commit = self._merges.get((repo.git_dir, p["url"]))
                merged.setdefault(p["branch"], commit)
                lines[p["url"]] = self._try(self._merged, repo, view, p, commit, seen)
            elif view.has(p["url"]) and p["branch"] not in {*live.values(), *merged}:
                live[p["url"]] = p["branch"]

        def ahead(branch: str) -> int:
            return int(self._ask(repo, "rev-list", "--count", f"{view.base}..{view.tip(branch)}"))

        for url, branch in live.items():
            if view.tip(branch) and view.base and branch != view.default:
                # An open one with nothing ahead was merged, and the store has not heard yet.
                if self._try(ahead, branch):
                    lines[url] = self._try(self._branch, repo, view, branch, [])
                seen.append(view.tip(branch))
        loose = []
        for branch in sorted((b for b in owned - set(live.values()) if view.base
                              and b != view.default and view.tip(b)),
                             key=lambda b: (self._try(ahead, b) or 0, b)):
            tip = view.tip(branch)
            kept = branch in merged and self._try(self._squashed, repo, tip, merged[branch])
            loose.append(self._try(self._branch, repo, view, branch, [tip] if kept else seen))
            seen.append(tip)
        rows = [_row(p, lines.get(p["url"])) for p in prs]
        if None in loose:
            rows.append({"url": None, "lines": None, "merged": None})
        elif any(n for found in loose for kind in found for n in kind):
            rows.append({"url": None, "merged": None, "lines": [
                [sum(found[k][i] for found in loose) for i in (0, 1)] for k in range(3)]})
        return rows

    @staticmethod
    def _try(read, *args):
        try:
            return read(*args)
        except GitError:
            return None

    def _merged(self, repo: "Repo", view: "_Refs", p: dict, commit: Optional[str],
                seen: list[str]) -> Optional[list]:
        """A merged pull request: from its merge, or from its branch until that is fetched."""
        if commit:
            parents = self._ask(repo, "rev-parse", f"{commit}^@").split()
            if len(parents) == 1:
                return self._between(repo, parents[0], commit)
            seen.append(parents[1])
            start = self._ask(repo, "merge-base", *parents).strip()
            return self._between(repo, start, parents[1])
        tip = view.tip(p["branch"]) if view.has(p["url"]) else None
        if not tip or not view.base or not p["ended_at"] \
                or int(self._ask(repo, "show", "-s", "--format=%ct", tip)) > p["ended_at"]:
            return None
        start = self._ask(repo, "merge-base", tip, view.base).strip()
        if start == tip:
            return None
        seen.append(tip)
        return self._between(repo, start, tip)

    def _squashed(self, repo: "Repo", tip: str, commit: Optional[str]) -> bool:
        """Was the branch merged as a new commit it has not taken in? Then its own commits
        are already counted, and only its uncommitted work is new."""
        if not commit:
            return True
        return len(self._ask(repo, "rev-parse", f"{commit}^@").split()) == 1 \
            and self._ask(repo, "merge-base", commit, tip).strip() != commit

    def _branch(self, repo: "Repo", view: "_Refs", branch: str,
                seen: list[str]) -> list[list[int]]:
        """A branch's own work: what neither the default branch nor `seen` has."""
        tip = view.tip(branch)
        others = [view.base, *dict.fromkeys(seen)]
        starts = self._ask(repo, "merge-base", *(["--all"] if seen else []), tip,
                           *others).split()
        tree = view.trees.get(branch)
        tracked, new = self._uncommitted(tree) if tree else (False, [])
        if len(starts) == 1 and not tracked and not new:
            return self._between(repo, starts[0], tip)
        if len(starts) == 1:
            files = _numstat(_git(tree, *_DIFF, starts[0]))
        else:
            files = _numstat(self._ask(repo, "log", "--no-merges", "--format=", *_DIFF[1:], tip,
                                       "--not", *others))
            if tracked:
                files += _numstat(_git(tree, *_DIFF, tip))
        return _split(tree or repo.checkout, files + new)

    def _between(self, repo: "Repo", start: str, end: str) -> list[list[int]]:
        key = (repo.git_dir, start, end)
        if key not in self._splits:
            self._splits[key] = _split(repo.checkout, _numstat(
                _git(repo.checkout, *_DIFF, start, end)))
        return self._splits[key]

    def _uncommitted(self, tree: Path) -> tuple[bool, Files]:
        """Did any file git knows change, and the lines of each file it does not know."""
        tracked, new = False, []
        for entry in _git(tree, "status", "--porcelain", "-z", "--no-renames",
                          "--untracked-files=all").split("\0"):
            if entry.startswith("??"):
                added = self._count(tree / entry[3:])
                if added:
                    new.append((entry[3:], added, 0))
            elif entry:
                tracked = True
        return tracked, new

    def _count(self, path: Path) -> Optional[int]:
        """Lines of a new file as git would count them, None for a binary or a folder."""
        try:
            s = os.lstat(path)
            if stat.S_ISLNK(s.st_mode):
                return 1
            if not stat.S_ISREG(s.st_mode):
                return None
            key, was = (s.st_mtime_ns, s.st_size), self._new.get(str(path))
            if was and was[0] == key:
                return was[1]
            with path.open("rb") as f:
                block = f.read(1 << 20)
                count, last = None if b"\0" in block[:8000] else 0, b"\n"
                while block and count is not None:
                    count, last = count + block.count(b"\n"), block[-1:]
                    block = f.read(1 << 20)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise GitError(str(e)) from e
        if count is not None and last != b"\n":
            count += 1
        self._new[str(path)] = (key, count)
        return count


def _row(p: dict, lines: Optional[list]) -> dict:
    day = time.strftime("%Y-%m-%d", time.localtime(p["ended_at"])) \
        if p["state"] == "merged" and p["ended_at"] else None
    return {"url": p["url"], "lines": lines, "merged": day}


class _Refs:
    """The repo's branches and worktrees now, and the remote its pull requests are on."""

    def __init__(self, checkout: Path, prs: list[dict]):
        self.checkout = checkout
        self.refs = dict(line.split(" ") for line in _git(
            checkout, "for-each-ref", "--format=%(refname) %(objectname)",
            "refs/heads", "refs/remotes").splitlines())
        remotes = {}
        for line in _git(checkout, "remote", "-v").splitlines():
            name, url = line.split("\t")
            url = url.rsplit(" (", 1)[0].removesuffix("/").removesuffix(".git")
            remotes.setdefault("/".join(re.split(r"[/:]", url)[-2:]).lower(), name)
        self.slug = next((s for p in prs if (s := _slug(p["url"])) in remotes), None)
        self.remote = remotes[self.slug] if self.slug else "origin"
        base = self._default()
        self.base = self.refs.get(base)
        self.default = base and base.removeprefix(f"refs/remotes/{self.remote}/") \
            .removeprefix("refs/heads/")
        self.checked_out: dict[Path, str] = {}
        for block in _git(checkout, "worktree", "list", "--porcelain").split("\n\n"):
            found = dict(line.partition(" ")[::2] for line in block.splitlines())
            if "branch" in found:
                self.checked_out[Path(found["worktree"]).resolve()] = \
                    found["branch"].removeprefix("refs/heads/")
        main = Path(store.main_checkout(checkout)).resolve()
        self.trees = {b: p for p, b in self.checked_out.items() if p != main and p.is_dir()}

    def _default(self) -> Optional[str]:
        head = f"refs/remotes/{self.remote}/HEAD"
        if head in self.refs:
            return _git(self.checkout, "symbolic-ref", head).strip()
        return next((r for where in (f"refs/remotes/{self.remote}", "refs/heads")
                     for b in ("main", "master") if (r := f"{where}/{b}") in self.refs), None)

    def has(self, url: str) -> bool:
        """Is this a pull request of this repo, and not one linked from another?"""
        return self.slug is not None and _slug(url) == self.slug

    def tip(self, branch: str) -> Optional[str]:
        """The branch's newest commit: the worktree's, else GitHub's copy unless ours is ahead."""
        here = self.refs.get(f"refs/heads/{branch}")
        there = self.refs.get(f"refs/remotes/{self.remote}/{branch}")
        if not here or not there or here == there or branch in self.trees:
            return here or there
        return here if _git(self.checkout, "merge-base", here, there).strip() == there else there


def _slug(url: str) -> str:
    """`owner/repo` of a pull request's URL."""
    return "/".join(url.split("/")[-4:-2]).lower()
