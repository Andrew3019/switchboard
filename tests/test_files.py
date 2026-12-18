"""The Files tab: a task branch's own changes, and nothing outside the task."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from switchboard import files, store, tasks


class FilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.db = store.connect(path=self.repo / ".git" / "agentflow" / "state.db")
        self.addCleanup(self.db.close)
        self.write("app.py", "a = 1\nb = 2\n")
        self.commit("Start")
        self.tid = tasks.create(self.db, title="t", by="human")
        store.create_agent(self.db, name="w", role="worker", task_id=self.tid, branch="work")
        other = tasks.create(self.db, title="o", by="human")
        store.create_agent(self.db, name="o", role="worker", task_id=other, branch="other")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c",
                               "user.email=t@t", *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, path, text):
        (self.repo / path).write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def changed(self, first, last):
        d = files.diff(self.db, self.repo, self.tid, "work", first, last)
        return sorted(line.split(" b/")[-1] for line in d["patch"].splitlines()
                      if line.startswith("diff --git")), d["conflicts"]

    def branch_with_a_conflicting_merge_of_main(self):
        self.git("checkout", "-qb", "work")
        mine = self.commit_file("app.py", "a = 10\nb = 2\n", "Mine")
        self.git("checkout", "-q", "main")
        self.write("app.py", "a = 100\nb = 2\n")
        self.write("login.py", "x\n")
        self.commit("Main moves")
        self.git("checkout", "-q", "work")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "-q", "main")
        self.write("app.py", "a = 110\nb = 2\n")
        merge = self.commit("Merge main")
        after = self.commit_file("notes.md", "n\n", "Notes")
        return mine, merge, after

    def commit_file(self, path, text, message):
        self.write(path, text)
        return self.commit(message)

    def test_main_merged_in_is_left_out_and_a_conflict_takes_the_merge(self):
        mine, merge, after = self.branch_with_a_conflicting_merge_of_main()
        [b] = files.listing(self.db, self.repo, self.tid)["branches"]
        self.assertEqual([(c["sha"], c["main"]) for c in b["commits"]],
                         [(mine, False), (merge, True), (after, False)])
        self.assertEqual(self.changed(mine, after), (["app.py", "notes.md"], []))
        self.assertEqual(self.changed(merge, merge), (["app.py"], ["app.py"]))
        self.assertEqual(self.changed(merge, after), (["app.py", "notes.md"], ["app.py"]))

    def test_only_the_tasks_branches_listed_commits_and_diffed_paths_are_served(self):
        mine, merge, after = self.branch_with_a_conflicting_merge_of_main()
        self.git("checkout", "-qb", "other", "main")
        self.commit_file("o.txt", "o\n", "Other")
        start = self.git("rev-parse", "main~1")
        for branch, first, last in (("other", mine, mine), ("main", mine, mine),
                                    ("work", start, after), ("work", after, mine)):
            with self.assertRaises(files.Refused):
                files.diff(self.db, self.repo, self.tid, branch, first, last)
        self.assertEqual(files.blob(self.db, self.repo, self.tid, "work", mine, after, "new",
                                    "notes.md"), b"n\n")
        with self.assertRaises(files.Refused):
            files.blob(self.db, self.repo, self.tid, "work", mine, after, "new", "login.py")

    def test_main_reached_through_a_helper_is_left_out_and_odd_names_stay_plain(self):
        self.git("checkout", "-qb", "work")
        mine = self.commit_file("my café.txt", "m\n", "Mine")
        self.git("checkout", "-q", "main")
        self.commit_file("login.py", "x\n", "Main moves")
        self.git("checkout", "-qb", "helper", "work")
        self.git("merge", "-q", "--no-ff", "main", "-m", "Helper merges main")
        self.commit_file("help.txt", "h\n", "Help")
        self.git("checkout", "-q", "work")
        self.git("merge", "-q", "--no-ff", "helper", "-m", "Merge helper")
        last = self.git("rev-parse", "HEAD")
        self.assertEqual(self.changed(mine, last), (["help.txt", "my café.txt"], []))
        self.assertEqual(files.blob(self.db, self.repo, self.tid, "work", mine, last, "new",
                                    "my café.txt"), b"m\n")

    def test_a_branch_merged_into_main_keeps_its_commits(self):
        mine, merge, after = self.branch_with_a_conflicting_merge_of_main()
        self.git("checkout", "-q", "main")
        self.git("merge", "-q", "--no-ff", "work", "-m", "Merge pull request")
        [b] = files.listing(self.db, self.repo, self.tid)["branches"]
        self.assertEqual([c["sha"] for c in b["commits"]], [mine, merge, after])
        self.assertEqual(self.changed(mine, after), (["app.py", "notes.md"], []))


if __name__ == "__main__":
    unittest.main()
