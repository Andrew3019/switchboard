"""Lines per task, read from a real git repo."""

import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from switchboard import store, tasks, work_lines

URL = "https://github.com/o/r/pull/"


class LinesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.main = self.root / "main"
        self.main.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "T")
        self.git("config", "user.email", "t@example.com")
        self.git("remote", "add", "origin", "git@github.com:o/r.git")
        self.commit(self.main, "one", **{"a.py": "1\n2\n"})
        self.push("main")
        path = self.root / "state.db"
        self.db = store.connect(path=path)
        self.addCleanup(self.db.close)
        self.repo = SimpleNamespace(id="r", git_dir=self.main / ".git", checkout=self.main,
                                    db_path=path)
        self.tid = tasks.create(self.db, title="Export", by="human")
        self.open = []
        self.tree = self.root / "work"
        self.git("worktree", "add", "-q", "-b", "work", str(self.tree))
        store.create_agent(self.db, name="lead", role="worker", task_id=self.tid, pane_id="p1",
                           cwd=str(self.tree), branch="work")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.main), *args], check=True,
                              capture_output=True, text=True).stdout

    def commit(self, cwd, message, **files):
        for name, text in files.items():
            (cwd / name).parent.mkdir(parents=True, exist_ok=True)
            (cwd / name).write_text(text)
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", message, cwd=cwd)

    def push(self, branch):
        """Put the branch where a fetch would, with no remote to talk to."""
        self.git("update-ref", f"refs/remotes/origin/{branch}", branch)

    def pr(self, number, state, branch="work", base="main"):
        ended = int(time.time()) if state == "merged" else None
        self.db.execute("INSERT OR REPLACE INTO task_prs(url, task_id, number, branch, state, "
                        "ended_at) VALUES(?, ?, ?, ?, ?, ?)",
                        (f"{URL}{number}", self.tid, number, branch, state, ended))
        self.db.commit()
        self.open = [p for p in self.open if p["url"] != f"{URL}{number}"]
        if state == "open":
            self.open.append({"url": f"{URL}{number}", "base": base})

    def rows(self, tid=None):
        return work_lines.Lines().read(self.repo, self.open).get(tid or self.tid, [])

    def read(self):
        return {r["url"]: r["lines"] for r in self.rows()}

    def test_open_work_counts_uncommitted_and_new_files_by_kind(self):
        self.commit(self.tree, "two", **{"a.py": "1\n", "tests/test_a.py": "1\n2\n"})
        (self.tree / "a.py").write_text("1\n3\n4\n")
        (self.tree / "new.py").write_text("1\n2")
        (self.tree / "bin").write_bytes(b"\0\n\n")
        (self.tree / "uv.lock").write_text("1\n2\n3\n")
        want = [[4, 1], [2, 0], [3, 0]]
        self.assertEqual(self.read(), {None: want})
        self.pr(1, "open")
        self.assertEqual(self.read(), {f"{URL}1": want})

    def test_merged_work_is_counted_once_and_later_work_apart(self):
        for how in ("merge", "squash"):
            with self.subTest(how):
                number = {"merge": 1, "squash": 2}[how]
                self.commit(self.tree, how, **{f"{how}.py": "1\n2\n3\n"})
                if how == "merge":
                    self.git("merge", "-q", "--no-ff", "-m",
                             "Merge pull request #1 from o/work", "work")
                else:
                    self.git("merge", "-q", "--squash", "work")
                    self.git("commit", "-qm", "Work (#2)")
                self.push("main")
                self.pr(number, "merged")
                self.assertEqual(self.read()[f"{URL}{number}"], [[3, 0], [0, 0], [0, 0]])
                self.assertNotIn(None, self.read())
                (self.tree / "later.py").write_text("1\n")
                self.assertEqual(self.read()[None], [[1, 0], [0, 0], [0, 0]])
                (self.tree / "later.py").unlink()

    def test_a_stack_of_two_is_counted_once(self):
        self.commit(self.tree, "low", **{"low.py": "1\n2\n"})
        self.push("work")
        self.git("branch", "top", "work")
        tree = self.root / "top"
        self.git("worktree", "add", "-q", str(tree), "top")
        self.commit(tree, "top", **{"top.py": "1\n2\n3\n"})
        self.push("top")
        low, top = [[2, 0], [0, 0], [0, 0]], [[3, 0], [0, 0], [0, 0]]
        self.pr(1, "open")
        self.pr(2, "open", "top", "work")
        self.assertEqual(self.read(), {f"{URL}1": low, f"{URL}2": top})
        self.open[1]["base"] = None
        self.assertEqual(self.read(), {f"{URL}1": low, f"{URL}2": None})

        self.git("merge", "-q", "--no-ff", "-m", "Merge pull request #2 from o/top", "top",
                 cwd=self.tree)
        self.push("work")
        self.pr(2, "merged", "top")
        self.git("merge", "-q", "--no-ff", "-m", "Merge pull request #1 from o/work", "work")
        self.push("main")
        self.pr(1, "merged")
        both = [[5, 0], [0, 0], [0, 0]]
        rows = self.rows()
        self.assertEqual([(r["url"], r["lines"], r.get("exclude")) for r in rows],
                         [(f"{URL}1", both, None), (f"{URL}2", top, True)])

    def test_a_worktree_two_tasks_share_gives_its_uncommitted_lines_to_neither(self):
        other = tasks.create(self.db, title="Import", by="human")
        store.create_agent(self.db, name="guest", role="worker", task_id=other, pane_id="p2",
                           cwd=str(self.tree), branch="work")
        self.assertEqual((self.rows(), self.rows(other)), ([], []))
        self.commit(self.tree, "two", **{"b.py": "1\n"})
        self.pr(1, "open")
        self.assertEqual(self.rows(other), [])
        (self.tree / "c.py").write_text("1\n2\n")
        mine, = self.rows()
        self.assertEqual((mine["lines"], mine["reason"]),
                         ([[1, 0], [0, 0], [0, 0]], work_lines.SHARED))
        theirs, = self.rows(other)
        self.assertEqual((theirs["lines"], theirs["reason"]), (None, work_lines.SHARED))

    def test_a_branch_in_the_middle_of_a_rebase_or_merge_is_blank(self):
        self.commit(self.tree, "two", **{"a.py": "mine\n"})
        self.commit(self.main, "three", **{"a.py": "theirs\n"})
        self.push("main")
        self.pr(1, "open")
        for doing in ("rebase", "merge"):
            with self.subTest(doing):
                with self.assertRaises(subprocess.CalledProcessError):
                    self.git(doing, "main", cwd=self.tree)
                row, = self.rows()
                self.assertEqual((row["lines"], row["reason"]),
                                 (None, f"In the middle of a {doing}"))
                self.git(doing, "--abort", cwd=self.tree)
                self.assertEqual(self.read(), {f"{URL}1": [[1, 2], [0, 0], [0, 0]]})

    def test_what_git_cannot_say_is_empty_and_not_zero(self):
        self.pr(7, "merged")
        self.assertEqual(self.read(), {f"{URL}7": None})
        self.pr(7, "open")
        self.assertEqual(self.read(), {f"{URL}7": None})


if __name__ == "__main__":
    unittest.main()
