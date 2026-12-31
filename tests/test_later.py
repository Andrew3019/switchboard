"""Later: a note depends on nothing that gets deleted, and nothing is shown or started twice."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from switchboard import later, newtask, store
from switchboard.broker import Broker
from tests.test_broker import FakeHerdrAPI


def note(title, **more):
    return {"title": title, "text": f"{title}, in full.", "brief": "All of it.", "files": [],
            "links": [], **more}


class LaterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo, self.tree = self.root / "repo", self.root / "tree"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty",
                 "-m", "x")
        self.git("worktree", "add", "-q", "-b", "work", str(self.tree))
        self.launched = []
        for p in (mock.patch.dict(os.environ, {"HOME": str(self.root)}),
                  mock.patch.object(later, "launch", lambda b, nid: self.launched.append(nid)),
                  mock.patch("switchboard.capacity.refusal", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)
        self.db = store.connect(cwd=self.repo)
        self.addCleanup(self.db.close)
        self.b = Broker(self.db, FakeHerdrAPI(), repo=self.repo)
        store.create_agent(self.db, name="w", role="worker", session_id="s", cwd=str(self.tree))
        self.said = store.transcript_dir(str(self.tree)) / "s.jsonl"
        self.said.parent.mkdir(parents=True)
        self.lines = [json.dumps({"type": "user", "message": {"content": t}}) + "\n"
                      for t in ("first", "second", "third")]
        self.said.write_text("".join(self.lines) + '{"type": "assis')

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, text=True,
                              capture_output=True).stdout.strip()

    def write(self, nid, *answers, checks=None):
        """Let the copy answer, with a fresh agent that asks nothing unless `checks` says so."""
        answers = iter(answers)
        with mock.patch.object(later, "_copy_says", lambda *a: next(answers)), \
                mock.patch.object(later, "_elsewhere", lambda *a: ""), \
                mock.patch.object(later, "_fresh_says", lambda *a: checks or {"questions": []}):
            later.run(self.b, nid)

    def titles(self):
        return [x["title"] for x in later.listed(self.db)[0]]

    def test_a_note_outlives_the_worktree_and_the_conversation_it_is_from(self):
        (self.tree / "loose.txt").write_text("not committed")
        (self.tree / "results.md").write_text("300k won")
        before = subprocess.run(["git", "-C", str(self.tree), "status", "--porcelain"],
                                capture_output=True, text=True).stdout
        r = later.save_quote(self.b, "w", None, "second", "", "your message",
                             entry=f"{len(self.lines[0])}.0")
        self.assertEqual(before, subprocess.run(["git", "-C", str(self.tree), "status",
                                                 "--porcelain"], capture_output=True,
                                                text=True).stdout)
        self.write(r["id"], {"he_asked": True, "notes": [
            note("Limits", files=[{"path": "results.md", "what": "The results"}])]})
        self.git("worktree", "remove", "--force", str(self.tree))
        self.said.unlink()
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("gc", "-q", "--prune=now")
        [x] = later.listed(self.db)[0]
        kept = {f["name"]: f for f in x["files"]}
        self.assertEqual(Path(kept["Conversation"]["path"]).read_text(), "".join(self.lines[:2]))
        self.assertEqual(Path(kept["results.md"]["path"]).read_text(), "300k won")
        self.assertEqual(self.git("show", f"{later.REF}{r['id']}:loose.txt"), "not committed")

    def test_an_agent_cannot_fill_the_list_with_things_nobody_asked_for(self):
        r = later.save_words(self.b, "w", "tidy a comment", suggest=True)
        self.assertEqual(self.titles(), [])
        self.assertIsNone(later.save_words(self.b, "w", "another", suggest=True))
        said = {"he_asked": False, "notes": [note("Tidy")]}
        self.write(r["id"], said, checks={"questions": [], "show": False, "why": "small"})
        self.assertEqual(self.titles(), [])
        self.assertFalse(later.folder(self.repo, r["id"]).exists())
        r = later.save_words(self.b, "w", "as he asked: a rewrite", suggest=False)
        self.write(r["id"], said, checks={"questions": [], "show": True, "why": "large"})
        again = later.save_words(self.b, "w", "as he asked: another", suggest=False)
        self.write(again["id"], said, checks={"questions": [], "show": True, "why": "large"})
        [x] = later.listed(self.db)[0]
        self.assertTrue(x["suggested"])
        with mock.patch.object(store, "now", lambda: x["at"] + later.SUGGESTED_FOR + 60):
            self.assertEqual(self.titles(), [])

    def test_start_gives_a_fresh_agent_his_words_first_and_undo_puts_the_note_back(self):
        r = later.save_words(self.b, "w", "save both", suggest=False)
        notes = [note("One"), note("Two")]
        self.write(r["id"], {"he_asked": True, "notes": notes})
        self.assertEqual(self.titles(), ["One", "Two"])
        later.keep(self.b, r["id"])
        later.edit(self.b, r["id"], "One", "Only the small part.")
        with self.assertRaises(ValueError):
            later.start(self.b, later.listed(self.db)[0][1]["id"], talk=False)
        later.start(self.b, r["id"], talk=False)
        self.assertEqual(self.titles(), ["Two"])
        with self.assertRaises(ValueError):
            later.start(self.b, r["id"], talk=False)
        [name] = [a["name"] for a in self.db.execute("SELECT name FROM agents WHERE name!='w'")]
        brief = (self.repo / ".switchboard" / "briefs" / name / "brief.md").read_text()
        self.assertLess(brief.index("Only the small part."), brief.index("One, in full."))
        self.assertLess(brief.index("One, in full."), brief.index("All of it."))
        with mock.patch.object(newtask.Request, "_undo_agent", lambda *a: ("Stopped it.", [])):
            newtask.Request(self.b, f"later-{r['id']}-1").undo(0)
        self.assertEqual(self.titles(), ["One", "Two"])

    def test_a_change_that_fails_loses_neither_his_edits_nor_what_he_asked(self):
        r = later.save_words(self.b, "w", "save it", suggest=False)
        self.write(r["id"], {"he_asked": True, "notes": [note("One")]})
        later.edit(self.b, r["id"], "One ", "His own line.")
        later.change(self.b, r["id"], "shorter title")
        with mock.patch.object(later, "_copy_says", side_effect=ValueError("no login")):
            later.run(self.b, r["id"])
        [x] = later.listed(self.db)[0]
        self.assertEqual((x["title"], x["text"], x["writing"], x["unchanged"]),
                         ("One ", "His own line.", False, "shorter title"))
        later.change(self.b, r["id"], "shorter title")
        self.write(r["id"], note("1", text="His own line."))
        brief = later._brief(self.b, later.get(self.db, r["id"]), False)
        self.assertIn("One, in full.", brief)
        later.undo(self.b, r["id"])
        self.assertEqual(self.titles(), ["One "])


if __name__ == "__main__":
    unittest.main()
