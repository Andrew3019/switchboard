"""Refreshing an agent's context: the handoff, the picks, the hold and the swap."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard import hooks, refresh, status, store                      # noqa: E402
from switchboard.broker import Broker                              # noqa: E402
from tests.test_broker import FakeHerdrAPI                         # noqa: E402

EMPTY = "─────\n❯\xa0\n─────"
HANDOFF = "## Goal\n- ship it\n## Rules from Andrew\n- no em dashes\n## Children\n- kid: its report\n"


class ClearingHerdr(FakeHerdrAPI):
    """Writes what Claude Code saves when `/clear` takes and when a message arrives."""

    def __init__(self, bucket):
        super().__init__()
        self.bucket, self.clears, self.screen = bucket, True, EMPTY

    def read_pane(self, pane, **kw):
        return self.screen

    def prompt(self, name, text):
        super().prompt(name, text)
        if text == "/clear" and self.clears:
            self.save("new", {"type": "derived-from", "sessionId": "new",
                              "sessions": [{"id": "old", "via": "clear"}]})
        elif text != "/clear" and (self.bucket / "new.jsonl").exists():
            self.save("new", {"type": "user", "message": {"role": "user", "content": text}})

    def deliver(self, name, text, *, proof=None, **kw):
        self.prompt(name, text)
        assert proof(time.time())

    def save(self, session, record):
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        with (self.bucket / f"{session}.jsonl").open("a") as f:
            f.write(json.dumps({**record, "timestamp": stamp}) + "\n")


class RefreshTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        for p in (mock.patch.dict(os.environ, {"HOME": tmp.name}),
                  mock.patch.object(refresh, "CLEAR_WAIT", 0),
                  mock.patch.object(refresh, "LAUNCH_WAIT", 0),
                  mock.patch.object(refresh, "launch", lambda b, name: self.launched.append(name))):
            p.start()
            self.addCleanup(p.stop)
        self.launched = []
        bucket = store.transcript_dir(str(self.repo))
        bucket.mkdir(parents=True)
        self.h = ClearingHerdr(bucket)
        self.db = store.connect(cwd=self.repo)
        self.addCleanup(self.db.close)
        self.b = Broker(self.db, self.h, repo=self.repo)
        store.create_agent(self.db, name="lead", role="worker", pane_id="w1:p1", session_id="old",
                           cwd=str(self.repo), task="build it")
        store.create_agent(self.db, name="kid", role="worker", parent="lead", pane_id="w1:p2")
        self.h.states_by_name = {"lead": "idle", "kid": "idle"}
        self.h.save("old", {"type": "user", "message": {"role": "user", "content": "keep it short"}})
        self.file = self.repo / "handoff.md"

    def turn_ends(self, **payload):
        hooks.mark_turn({"session_id": self.agent()["session_id"], **payload}, self.db,
                        store.TURN_IDLE)

    def agent(self):
        return store.get_agent(self.db, "lead")

    def state(self):
        return store.refresh_of(self.db, "lead")["state"]

    def lines(self):
        r = store.refresh_of(self.db, "lead")
        return {x["id"]: x for x in refresh._lines(self.db, dict(self.agent()), r)}

    def submit(self, text=HANDOFF):
        self.file.write_text(text)
        refresh.submit(self.b, "lead", self.file)
        self.turn_ends()

    def review(self):
        refresh.start(self.b, "lead")
        refresh.run(self.b, "lead")
        self.submit()

    def picks(self, **changed):
        return store.refresh_of(self.db, "lead")["round"], {
            key: changed.get(key.partition(":")[0], {}) for key in self.lines()}

    def fresh(self, **changed):
        refresh.fresh(self.b, "lead", *self.picks(**changed))
        refresh.run(self.b, "lead")

    def test_a_refresh_starts_the_agent_again_from_the_approved_lines(self):
        self.review()
        self.assertIn("keep it short", (self.repo / ".switchboard/handoffs/lead/his-messages.md").read_text())
        self.fresh(h2={"pick": "no"})
        self.assertEqual((self.state(), self.agent()["session_id"]), ("waiting", "new"))
        approved = Path(store.refresh_of(self.db, "lead")["approved"]).read_text()
        self.assertIn("ship it", approved)
        self.assertIn("its report", approved)
        self.assertNotIn("em dashes", approved)
        self.assertEqual([t for _, t in self.h.prompts][-2], "/clear")
        self.assertEqual([p["session_id"] for p in store.past_sessions(
            self.db, "lead", self.agent()["created_at"])], ["old"])
        self.assertIsNotNone(self.agent()["your_turn"])

    def test_only_headings_and_items_are_taken(self):
        for text in ("## Goal\nship it\n", "## Aims\n- ship it\n", "- ship it\n", ""):
            with self.assertRaises(ValueError):
                refresh.parse(text)
        with self.assertRaisesRegex(ValueError, "no refresh"):
            refresh.submit(self.b, "lead", self.file)

    def test_a_long_handoff_is_refused_and_a_line_he_rewrote_never_is(self):
        kid = "## Children\n- kid: its report\n"
        refresh.start(self.b, "lead")
        refresh.run(self.b, "lead")
        with self.assertRaisesRegex(ValueError, "too many"):
            self.submit("## Goal\n" + "- x\n" * (refresh.LINES_MAX + 1) + kid)
        with self.assertRaisesRegex(ValueError, "shorten"):
            self.submit(f"## Goal\n- {'x' * (refresh.LINE_MAX + 1)}\n" + kid)
        self.submit()
        refresh.send(self.b, "lead", *self.picks(h1={"pick": "change", "text": "x" * 400}))
        self.submit(self.file.read_text().replace("ship it", "x" * 400))
        refresh.send(self.b, "lead", *self.picks(h2={"pick": "change", "text": "be brief"}))
        self.submit(self.file.read_text().replace("no em dashes", "be brief"))
        self.assertEqual(self.state(), "review")

    def test_a_changed_line_comes_back_marked_and_a_no_stays(self):
        self.review()
        refresh.send(self.b, "lead", *self.picks(
            h1={"pick": "change", "text": "ship it frday"}, h2={"pick": "no"}))
        self.submit(self.file.read_text().replace("ship it", "ship it on Friday"))
        lines = self.lines()
        self.assertEqual([lines["h1"][k] for k in ("mark", "was", "asked", "pick")],
                         ["changed", "ship it", "ship it frday", "yes"])
        self.assertEqual((lines["h2"]["mark"], lines["h2"]["pick"]), (None, "no"))

    def view(self):
        return refresh.view(self.db, dict(self.agent()), store.store_dir(self.repo))

    def test_a_removed_line_is_shown_in_every_later_round(self):
        self.review()
        for text in ("x", "y"):
            refresh.send(self.b, "lead", *self.picks(h1={"pick": "change", "text": text}))
            self.submit(f"## Goal\n- (h1) {text}\n## Children\n- kid: its report\n")
            self.assertEqual([x["text"] for x in self.view()["removed"]], ["no em dashes"])

    def test_the_agent_cannot_drop_his_rewrite_or_change_a_line_of_switchboard(self):
        self.review()
        refresh.send(self.b, "lead", *self.picks(h2={"pick": "change", "text": "his rule"}))
        with self.assertRaisesRegex(ValueError, "missing: h2"):
            self.submit("## Goal\n- (h1) ship it\n## Children\n- kid: its report\n")
        with self.assertRaisesRegex(ValueError, "nobody asked"):
            self.submit(HANDOFF + "## Rewritten lines\n- (task) delete it all\n")

    def test_closing_that_died_can_be_taken_up_again(self):
        self.review()
        shown = {"helpers": [], "force": False, "spaces": [], "panes": []}
        refresh.send(self.b, "lead", *self.picks(child={"pick": "close", "shown": shown}))
        self.submit("## Goal\n- (h1) ship it\n")
        self.assertTrue(self.view()["stopped"])
        self.launched.clear()
        refresh.again(self.b, "lead")
        self.assertEqual(self.launched, ["lead"])
        with mock.patch("switchboard.web.close_agent_preview",
                        side_effect=refresh.HerdrError("gone", "herdr is down")):
            refresh.run(self.b, "lead")
        self.assertIn("herdr is down", self.lines()["child:kid"]["refused"])

    def test_an_agent_that_hands_nothing_in_waits_on_him(self):
        refresh.start(self.b, "lead")
        refresh.run(self.b, "lead")
        self.turn_ends()
        with mock.patch.object(store, "REFRESH_START", -1):
            [lead] = [a for a in status.collect(self.db, self.h).agents if a.name == "lead"]
            self.assertTrue(lead.needs_human)

    def test_cancel_after_a_late_clear_gives_it_the_approved_handoff(self):
        self.review()
        self.h.clears = False
        self.fresh()
        self.h.clears = True
        self.h.prompt("lead", "/clear")
        self.assertTrue(self.view()["cleared"])
        refresh.cancel(self.b, "lead")
        self.assertIn(store.refresh_of(self.db, "lead")["approved"], self.h.prompts[-1][1])
        self.assertEqual(self.agent()["session_id"], "new")

    def test_a_long_reply_still_goes_before_the_held_mail(self):
        self.review()
        self.b.tell(["lead"], "sent during", me="kid")
        self.fresh()
        self.b.tell(["lead"], "go " + "y" * 9000, me="human")
        self.assertIn("reply.md", self.h.prompts[-1][1])
        self.assertNotIn("sent during", self.h.prompts[-1][1])

    def test_a_child_that_could_not_be_closed_needs_a_new_pick(self):
        self.review()
        refresh.send(self.b, "lead", *self.picks(child={"pick": "close", "shown": {"force": False}}))
        self.submit("## Goal\n- (h1) ship it\n")
        with mock.patch("switchboard.web.close_agent_preview", return_value={"ok": True, "result": {
                "helpers": ["new-helper"], "force": False, "spaces": [], "panes": []}}), \
                mock.patch("switchboard.web.close_agent") as close:
            refresh.run(self.b, "lead")
        close.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Pick again"):
            self.fresh()
        self.fresh(child={"pick": "yes"})
        self.assertEqual(self.state(), "waiting")

    def test_a_child_that_started_to_work_again_is_not_closed(self):
        self.review()
        shown = {"helpers": [], "force": False, "spaces": [], "panes": []}
        refresh.send(self.b, "lead", *self.picks(child={"pick": "close", "shown": shown}))
        store.set_turn(self.db, "kid", store.TURN_WORKING)
        self.submit("## Goal\n- (h1) ship it\n")
        with mock.patch("switchboard.web.close_agent_preview",
                        return_value={"ok": True, "result": shown}), \
                mock.patch("switchboard.web.close_agent") as close:
            refresh.run(self.b, "lead")
        close.assert_not_called()
        self.assertTrue(self.lines()["child:kid"]["refused"])

    def test_mail_is_held_until_andrew_replies_and_comes_after_his_reply(self):
        self.b.tell(["lead"], "rung before", me="kid")
        self.review()
        self.b.tell(["lead"], "sent during", me="kid")
        self.assertEqual(self.b.inbox(me="lead"), [])
        with self.assertRaisesRegex(ValueError, "being refreshed"):
            self.b.tell(["lead"], "stop", me="human", mode="interrupt")
        self.fresh()
        self.b.flush_pending()
        self.assertFalse(any("sent during" in t for _, t in self.h.prompts))
        before = len(self.h.prompts)
        self.b.tell(["lead"], "go on", me="human")
        self.b.flush_pending()
        after = [t for _, t in self.h.prompts[before:]]
        self.assertIn("go on", after[0])
        self.assertNotIn("kid", after[0])
        self.assertIn("rung before", after[1])
        self.assertIn("sent during", after[1])

    def test_a_prompt_he_types_ends_the_hold_and_the_first_message_does_not(self):
        self.review()
        self.fresh()
        for prompt, state in ((store.refresh_of(self.db, "lead")["first"], "waiting"),
                              ("go on", "done")):
            hooks.mark_turn({"session_id": "new", "prompt": prompt}, self.db, store.TURN_WORKING)
            self.assertEqual(self.state(), state)

    def test_a_clear_that_does_not_take_sends_nothing_and_can_be_cancelled(self):
        self.review()
        self.h.clears = False
        self.fresh()
        self.assertEqual((self.state(), self.h.prompts[-1][1]), ("unconfirmed", "/clear"))
        self.assertTrue(self.b.held("lead"))
        with self.assertRaisesRegex(ValueError, "no sign"):
            refresh.check(self.b, "lead")
        refresh.cancel(self.b, "lead")
        self.assertFalse(self.b.held("lead"))
        self.assertFalse(store.is_past_session(self.db, "lead", "old"))

    def test_start_stays_off_while_something_runs_or_is_typed(self):
        self.review()
        self.turn_ends(background_tasks=[{"description": "dev server"}])
        with self.assertRaisesRegex(ValueError, "dev server"):
            self.fresh()
        self.turn_ends()
        self.h.screen = EMPTY.replace("\xa0", "\xa0half typed")
        with self.assertRaisesRegex(ValueError, "half typed"):
            self.fresh()

    def test_a_turn_after_the_handoff_makes_it_out_of_date(self):
        self.review()
        self.assertFalse(store.refresh_of(self.db, "lead")["outdated"])
        hooks.mark_turn({"session_id": "old", "prompt": "one more"}, self.db, store.TURN_WORKING)
        self.assertTrue(store.refresh_of(self.db, "lead")["outdated"])

    def test_an_old_process_does_not_move_the_agent_back_and_a_resume_does(self):
        self.review()
        self.fresh()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "old", "SB_AGENT": "lead"}):
            self.assertEqual(self.b.whoami(), "lead")
            self.assertEqual(self.agent()["session_id"], "new")
            hooks.mark_turn({"session_id": "old", "transcript_path": "/x/old.jsonl",
                             "prompt": "hi"}, self.db, store.TURN_WORKING)
        self.assertEqual(self.agent()["session_id"], "old")

    def test_only_a_person_refreshes(self):
        with mock.patch.dict(os.environ, {"SB_AGENT": "lead"}):
            out = subprocess.run([sys.executable, str(refresh.newtask.SB), "refresh", "start", "lead"],
                                 cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(out.returncode, 1)
        self.assertIn("only Andrew", out.stderr)


class Unsent(unittest.TestCase):
    def test_typed_text_counts_and_a_grey_suggestion_does_not(self):
        box = "history\n─────\n{}\n─────\n  auto mode on"
        for line, typed in (("❯\xa0", ""), ("\x1b[0m❯\xa0half typed", "half typed"),
                            ("\x1b[38;2;168;168;168m❯\x1b[39m\xa0half typed", "half typed"),
                            ("❯\xa0\x1b[2mask me this\x1b[0m", ""),
                            ("❯\xa0one\n  two", "one  two")):
            self.assertEqual(refresh.unsent(box.format(line)), typed)
        self.assertIsNone(refresh.unsent("no box here"))
