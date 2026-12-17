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

    def pr(self, number, state):
        ended = int(time.time()) if state == "merged" else None
        self.db.execute("INSERT OR REPLACE INTO task_prs(url, task_id, number, branch, state, "
                        "ended_at) VALUES(?, ?, ?, 'work', ?, ?)",
                        (f"{URL}{number}", self.tid, number, state, ended))
        self.db.commit()

    def read(self):
        return {r["url"]: r["lines"] for r in
                work_lines.Lines().read(self.repo).get(self.tid, [])}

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

    def test_what_git_cannot_say_is_empty_and_not_zero(self):
        self.pr(7, "merged")
        self.assertEqual(self.read(), {f"{URL}7": None})
        self.pr(7, "open")
        self.assertEqual(self.read(), {f"{URL}7": None})


if __name__ == "__main__":
    unittest.main()
