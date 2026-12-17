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

SHARED = "More than one task uses this worktree, so its uncommitted lines are left out"


class Unknown(Exception):
    """A number that cannot be read. The message says why, for the page."""


class GitError(Unknown):
    """Git could not answer."""

    def __init__(self, detail: str):
        super().__init__("Git could not read these lines")
        self.detail = detail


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
        self._landed: set[tuple[Path, str]] = set()
        self._said: dict[tuple, str] = {}
        self._splits: dict[tuple, list[list[int]]] = {}
        self._new: dict[str, tuple[tuple[int, int], Optional[int]]] = {}

    def read(self, repo: "Repo", open_prs: list[dict]) -> dict[str, list[dict]]:
        """`{task: [{url, lines, merged, reason?, exclude?}]}`, `lines` None where unknown.

        `open_prs` is `pulls` as `tasks.sync` returned them, for the branch each one targets.
        `lines` is `[added, removed]` for code and docs, for tests, and for generated files.
        An entry with no `url` is the task's work on no pull request: one for what could be
        read, and one without `lines` for what could not. `exclude` marks a pull request
        merged into another branch, whose lines count with that branch.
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
            return {tid: [_row(p, None, str(GitError(""))) for p in mine]
                    for tid, mine in by_task.items()}
        targets = {p["url"].lower(): p.get("base") for p in open_prs}
        used: dict[str, set[str]] = {}
        for branch, by in owners.items():
            for tid in by:
                used.setdefault(tid, set()).add(branch)
        out = {}
        for tid in used.keys() | by_task.keys():
            others = {b for b, by in owners.items() if by.keys() - {tid}}
            elsewhere = {p["branch"] for p in prs if p["task_id"] != tid}
            rows = self._task(repo, view, by_task.get(tid, []), targets, used.get(tid, set()),
                              others | elsewhere, elsewhere)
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

    def _task(self, repo: "Repo", view: "_Refs", prs: list[dict],
              targets: dict[str, Optional[str]], used: set[str], shared: set[str],
              elsewhere: set[str]) -> list[dict]:
        """One task's rows. Other tasks use the branches in `shared`, and have a pull request
        for those in `elsewhere`."""
        rows, seen, taken = [], [], set()
        merged: dict[str, Optional[str]] = {}
        for p in prs:
            tip = view.tip(p["branch"]) if view.has(p["url"]) else None
            if p["state"] == "merged":
                commit = self._merges.get((repo.git_dir, p["url"]))
                merged[p["branch"]] = commit
                lines, reason = _try(self._merged, repo, commit, seen)
                landed, unsure = _try(self._on_default, repo, view.base, commit) \
                    if lines else (None, None)
                rows.append(_row(p, None if unsure else lines, reason or unsure))
                if landed is False:
                    rows[-1].update(exclude=True, reason="Merged into another branch, so its "
                                                         "lines count with that one")
            else:
                taken.add(p["branch"])
                lines, reason = _try(self._open, repo, view, p, targets.get(p["url"].lower()),
                                     p["branch"] in shared)
                tree = view.trees.get(p["branch"])
                if lines and tree and p["branch"] in shared:
                    changed, why_not = _try(self._uncommitted, tree)
                    reason = why_not or (SHARED if any(changed) else None)
                rows.append(_row(p, lines, reason))
            if tip and not merged.get(p["branch"]):
                seen.append(tip)

        def ahead(branch: str) -> int:
            return int(self._ask(repo, "rev-list", "--count", f"{view.base}..{view.tip(branch)}"))

        loose, why = [], []
        for branch in sorted((b for b in used - taken if view.base
                              and b != view.default and view.tip(b)),
                             key=lambda b: (_try(ahead, b)[0] or 0, b)):
            tip = view.tip(branch)
            kept = branch in elsewhere or (
                branch in merged and _try(self._squashed, repo, tip, merged[branch])[0])
            lines, reason = _try(self._branch, repo, view, branch, [view.base],
                                 [tip] if kept else seen)
            if lines and branch in shared and _any(lines):
                lines, reason = None, SHARED
            if lines:
                loose.append(lines)
            elif reason not in why:
                why.append(reason)
            seen.append(tip)
        known = [[sum(found[k][i] for found in loose) for i in (0, 1)] for k in range(3)]
        if _any(known):
            rows.append({"url": None, "lines": known, "merged": None})
        if why:
            rows.append({"url": None, "lines": None, "merged": None, "reason": ". ".join(why)})
        return rows

    def _merged(self, repo: "Repo", commit: Optional[str], seen: list[str]
                ) -> list[list[int]]:
        if not commit:
            raise Unknown("Its merge is not in this copy of the repo")
        parents = self._ask(repo, "rev-parse", f"{commit}^@").split()
        if len(parents) == 1:
            return self._between(repo, parents[0], commit)
        seen.append(parents[1])
        return self._between(repo, self._ask(repo, "merge-base", *parents).strip(), parents[1])

    def _on_default(self, repo: "Repo", base: Optional[str], commit: str) -> bool:
        """Was this merge made on the default branch itself, not on a branch it took in?"""
        if not base:
            raise Unknown("The default branch is not in this copy of the repo")
        key = (repo.git_dir, commit)
        if key not in self._landed and commit in _git(
                repo.checkout, "rev-list", "--first-parent", base, "--not",
                f"{commit}^1").split():
            self._landed.add(key)
        return key in self._landed

    def _open(self, repo: "Repo", view: "_Refs", p: dict, target: Optional[str],
              shared: bool) -> list[list[int]]:
        """An open pull request against the branch it targets, as GitHub compares it."""
        if not view.has(p["url"]):
            raise Unknown("It is in another repo")
        if p["state"] == "closed":
            raise Unknown("Closed without a merge")
        if not target:
            raise Unknown("Its target branch is not known yet")
        tip, bases = view.tip(p["branch"]), view.copies(target)
        if not tip or not bases:
            raise Unknown("Its branch or target is not in this copy of the repo")
        if tip == self._ask(repo, "merge-base", tip, *bases).strip():
            raise Unknown("Its commits are already in the branch it targets")
        return self._branch(repo, view, p["branch"], bases, [], committed=shared)

    def _squashed(self, repo: "Repo", tip: str, commit: Optional[str]) -> bool:
        """Was the branch merged as a new commit it has not taken in? Then its own commits
        are already counted, and only its uncommitted work is new."""
        if not commit:
            return True
        return len(self._ask(repo, "rev-parse", f"{commit}^@").split()) == 1 \
            and self._ask(repo, "merge-base", commit, tip).strip() != commit

    def _branch(self, repo: "Repo", view: "_Refs", branch: str, bases: list[str],
                seen: list[str], committed: bool = False) -> list[list[int]]:
        """A branch's own work: what neither `bases` nor `seen` has. `committed` leaves out
        what is only in its worktree."""
        if branch in view.busy:
            raise Unknown(f"In the middle of a {view.busy[branch]}")
        tip = view.tip(branch)
        others = [*bases, *dict.fromkeys(seen)]
        starts = self._ask(repo, "merge-base", *(["--all"] if seen else []), tip,
                           *others).split()
        tree = None if committed else view.trees.get(branch)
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


def _try(read, *args, **kw) -> tuple:
    """`(what it read, None)`, or `(None, why not)`."""
    try:
        return read(*args, **kw), None
    except Unknown as e:
        return None, str(e)


def _any(lines: list[list[int]]) -> bool:
    return any(n for kind in lines for n in kind)


def _row(p: dict, lines: Optional[list], reason: Optional[str]) -> dict:
    day = time.strftime("%Y-%m-%d", time.localtime(p["ended_at"])) \
        if p["state"] == "merged" and p["ended_at"] else None
    return {"url": p["url"], "lines": lines, "merged": day,
            **({"reason": reason} if reason else {})}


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
        self.busy: dict[str, str] = {}
        for block in _git(checkout, "worktree", "list", "--porcelain").strip().split("\n\n"):
            found = dict(line.partition(" ")[::2] for line in block.splitlines())
            tree = Path(found["worktree"]).resolve()
            branch, doing = _underway(tree)
            branch = found.get("branch", branch)
            if branch:
                self.checked_out[tree] = branch.removeprefix("refs/heads/")
                if doing:
                    self.busy[self.checked_out[tree]] = doing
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

    def copies(self, branch: str) -> list[str]:
        """GitHub's copy of a branch, then ours, which may have commits not pushed yet."""
        there = self.refs.get(f"refs/remotes/{self.remote}/{branch}")
        here = self.refs.get(f"refs/heads/{branch}")
        return [there, here] if there and here else [there] if there else []

    def tip(self, branch: str) -> Optional[str]:
        """The branch's newest commit: the worktree's, else GitHub's copy unless ours is ahead."""
        here = self.refs.get(f"refs/heads/{branch}")
        there = self.refs.get(f"refs/remotes/{self.remote}/{branch}")
        if not here or not there or here == there or branch in self.trees:
            return here or there
        return here if _git(self.checkout, "merge-base", here, there).strip() == there else there


def _underway(tree: Path) -> tuple[Optional[str], Optional[str]]:
    """The branch a rebase in this worktree took off it, and `rebase` or `merge` if one is on."""
    where = tree / ".git"
    if where.is_file():
        where = tree / where.read_text().removeprefix("gitdir:").strip()
    for name in ("rebase-merge", "rebase-apply"):
        if (where / name).is_dir():
            head = where / name / "head-name"
            branch = head.read_text().strip() if head.is_file() else ""
            return branch if branch.startswith("refs/heads/") else None, "rebase"
    return None, "merge" if (where / "MERGE_HEAD").is_file() else None


def _slug(url: str) -> str:
    """`owner/repo` of a pull request's URL."""
    return "/".join(url.split("/")[-4:-2]).lower()
