"""Argument validation, and the CLI boundary that applies it.

Two things are being protected. herdr's agent-name rule (`[a-z][a-z0-9_-]{0,31}`), and
its refusal of a newline in ANY agent argument — both of which otherwise surface far from
the flag that caused them, or as a shell that hangs for the full timeout.
"""

from __future__ import annotations

import inspect
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from switchboard import store, validate  # noqa: E402
from switchboard.cli import _validate, build_parser  # noqa: E402


def parse(argv):
    return build_parser().parse_args(argv)


class AgentNameTest(unittest.TestCase):
    def test_herdrs_rule_is_the_rule(self):
        for good in ("main", "w", "qa-bot-1", "worker_2", "a" * 32):
            self.assertEqual(validate.agent_name(good), good)

    def test_illegal_names_are_refused(self):
        for bad in ("QA", "1st", "-lead", "has space", "accént", "a" * 33, "", "  "):
            with self.assertRaises(validate.Invalid, msg=bad):
                validate.agent_name(bad)

    def test_the_error_names_the_rule_and_offers_a_fix(self):
        with self.assertRaises(validate.Invalid) as e:
            validate.agent_name("QA Bot", "--name")
        msg = str(e.exception)
        self.assertIn("--name", msg)
        self.assertIn("[a-z][a-z0-9_-]{0,31}", msg)
        self.assertIn("'qa-bot'", msg)          # the suggestion is itself legal

    def test_too_long_says_so_rather_than_blaming_the_characters(self):
        with self.assertRaises(validate.Invalid) as e:
            validate.agent_name("a" * 40)
        self.assertIn("over the 32", str(e.exception))


class SlugTest(unittest.TestCase):
    def test_a_role_a_human_would_write_becomes_a_legal_name(self):
        self.assertEqual(validate.slug_name("QA Bot"), "qa-bot")
        self.assertEqual(validate.slug_name("Reviewer #2!"), "reviewer-2")
        self.assertEqual(validate.slug_name("feature/api-v2"), "feature-api-v2")

    def test_reserve_holds_room_for_the_suffix_the_caller_will_add(self):
        long = "x" * 60
        got = validate.slug_name(long, reserve=len("-lead"))
        self.assertEqual(len(got), 32 - len("-lead"))
        self.assertRegex(got + "-lead", validate.AGENT_NAME)

    def test_every_slug_is_a_legal_agent_name(self):
        for raw in ("QA Bot", "2fa", "---", "a" * 99, "Ünicode Ünly", "x/y\\z"):
            self.assertEqual(validate.agent_name(validate.slug_name(raw)),
                             validate.slug_name(raw))


class LineTest(unittest.TestCase):
    def test_a_newline_is_refused_with_the_reason(self):
        with self.assertRaises(validate.Invalid) as e:
            validate.line("do this\nand that", "task")
        msg = str(e.exception)
        self.assertIn("task", msg)
        self.assertIn("single line", msg)
        self.assertIn("invalid_agent_argument", msg)   # what herdr would have said

    def test_the_cap_is_enforced_and_names_the_alternative(self):
        with self.assertRaises(validate.Invalid) as e:
            validate.line("x" * (validate.MAX_TEXT + 1), "task")
        self.assertIn("4000", str(e.exception))
        self.assertIn("path", str(e.exception))
        self.assertEqual(len(validate.line("x" * validate.MAX_TEXT, "task")),
                         validate.MAX_TEXT)

    def test_control_characters_are_refused(self):
        with self.assertRaises(validate.Invalid):
            validate.line("hello\x00world", "task")
        with self.assertRaises(validate.Invalid):
            validate.line("clear\x1b[2Jscreen", "task")


class ReasonTest(unittest.TestCase):
    """`sb ask human "<question>"`. The one rule here that is ours: the human never reads
    this field, so a question big enough to BE the message is an answer sent nowhere — and
    the agent cannot tell, because the ask succeeded."""

    def test_the_cap_is_far_below_ordinary_text(self):
        """Sized off the caps, not literals: a report must not fit, and a real reason
        must never be near the edge."""
        self.assertLess(validate.MAX_QUESTION_LINE, validate.MAX_TEXT)
        self.assertEqual(len(validate.reason("x" * validate.MAX_QUESTION_LINE)),
                         validate.MAX_QUESTION_LINE)
        with self.assertRaises(validate.Invalid):
            validate.reason("x" * (validate.MAX_QUESTION_LINE + 1))

    def test_a_report_flattened_onto_one_line_is_still_refused(self):
        """The actual misuse, and its second act. A multi-paragraph answer was refused for
        its newlines, so it was flattened into one run-on line and got through. Both
        shapes must fail, or the newline check only teaches the workaround."""
        report = ("Findings: the spawn path drops every system prompt but the last. "
                  "Questions: 1. do we fix spawn first? I recommend yes. "
                  "2. do we ship the prompts anyway? I recommend no. ") * 3
        for shape in (report, report.replace(". ", ".\n\n", 4)):
            with self.assertRaises(validate.Invalid, msg=shape[:40]):
                validate.reason(shape)

    def test_both_refusals_name_the_chat_and_forbid_shortening(self):
        """The error is the only teaching moment that cannot be forgotten, so it carries
        the fix. It must NOT blame herdr's newline rule: that reads as a formatting
        complaint, and the answer to a formatting complaint is to flatten and resend."""
        for bad in ("stuck\nbadly", "x" * (validate.MAX_QUESTION_LINE + 1)):
            with self.assertRaises(validate.Invalid) as e:
                validate.reason(bad)
            msg = str(e.exception)
            self.assertIn("chat", msg)              # where the message actually goes
            self.assertIn("shorten", msg)           # and the wrong way out of the refusal
            self.assertNotIn("invalid_agent_argument", msg)
            self.assertNotIn("herdr", msg)

    def test_the_refusal_does_not_hand_back_a_shape_to_copy(self):
        """Read at the moment the agent is composing for a human, so anything copyable in
        it anchors harder than the protocol does (DESIGN-TRUTH 2026-08-14: none of the
        human-facing rules may become something to copy). It says where the message goes,
        never what is in it, and offers no specimen call to imitate."""
        with self.assertRaises(validate.Invalid) as e:
            validate.reason("x" * (validate.MAX_QUESTION_LINE + 1))
        msg = str(e.exception)
        for shape in ("numbered", "findings", "recommend", "options"):
            self.assertNotIn(shape, msg.lower())
        self.assertNotIn('"', msg)                  # no worked example of the call

class RefNameTest(unittest.TestCase):

    def test_git_would_reject_these_so_we_do_first(self):
        for bad in ("", "  ", "has space", "a..b", "-lead", "/abs", ".hidden",
                    "trailing/", "ends.", "work.lock", "a//b", "head@{0}", "@",
                    "star*", "colon:name", "x" * 300, "nl\nname"):
            with self.assertRaises(validate.Invalid, msg=bad):
                validate.ref_name(bad)

    def test_the_error_says_it_is_a_branch_name_and_suggests_one(self):
        with self.assertRaises(validate.Invalid) as e:
            validate.ref_name("My Feature")
        msg = str(e.exception)
        self.assertIn("git branch name", msg)
        self.assertIn("my-feature", msg)


class TargetTest(unittest.TestCase):

    def test_a_typo_is_caught_at_the_boundary(self):
        with self.assertRaises(validate.Invalid):
            validate.targets(["worker-1", "Reviewer"])

class CliBoundaryTest(unittest.TestCase):
    """`_validate` runs on the parsed namespace before anything is spawned or written."""

    def bad(self, argv):
        with self.assertRaises(validate.Invalid, msg=" ".join(argv)):
            _validate(parse(argv))

    def test_delegate_rejects_a_multi_line_task(self):
        self.bad(["delegate", "step one\nstep two"])

    def test_delegate_points_to_a_task_file_and_checks_it_is_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "brief.md"
            path.write_text("step one\nstep two\n", encoding="utf-8")
            args = parse(["delegate", "--task-file", str(path), "--about", "a job"])
            _validate(args)
            resolved = path.resolve()
            self.assertEqual(args.task_file, str(resolved))
            self.assertEqual(args.task, f"Read and follow the full brief in {resolved}.")

            missing = Path(directory) / "missing.md"
            with self.assertRaises(validate.Invalid) as error:
                _validate(parse(["delegate", "--task-file", str(missing)]))
            self.assertIn("--task-file", str(error.exception))
            self.assertIn("cannot read", str(error.exception))

    def test_delegate_task_file_accepts_a_positional_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "brief.md"
            path.write_text("the full file task", encoding="utf-8")
            args = parse(["delegate", "inline summary", "--task-file", str(path), "--about", "a job"])
            _validate(args)
            self.assertEqual(args.task,
                             f"inline summary — full brief: {path.resolve()}")

    def test_delegate_name_help_explains_one_quoted_argument(self):
        parser = build_parser()
        subparsers = next(action for action in parser._actions
                          if "delegate" in (getattr(action, "choices", None) or {}))
        help_text = " ".join(subparsers.choices["delegate"].format_help().split())
        self.assertIn("ONE quoted argument", help_text)
        self.assertIn('--name "api client"', help_text)
        self.assertIn("contents are not injected", help_text)

    def test_delegate_takes_a_topic_in_prose_and_refuses_only_a_multi_line_one(self):
        """`--name` is the SUBJECT, not the name — `Broker._compose_name` puts the role in
        front of it and slugs the pair, so spaces and capitals are its job and not this
        boundary's. What is still refused here is what herdr refuses in any argument."""
        args = parse(["delegate", "do it", "--name", "  QA Bot  ", "--about", "a job"])
        _validate(args)
        self.assertEqual(args.name, "QA Bot")
        self.bad(["delegate", "do it", "--name", "two\nlines"])

    def test_delegate_rejects_a_multi_line_ad_hoc_role_prompt(self):
        self.bad(["delegate", "do it", "--as", "you are\na reviewer"])
        self.bad(["delegate", "do it", "--with", "be terse\nand fast"])

    def test_delegate_normalises_what_it_accepts(self):
        args = parse(["delegate", "  do it  ", "--with", " be terse ", "--about", "a job"])
        _validate(args)
        self.assertEqual(args.task, "do it")
        self.assertEqual(args.with_, ["be terse"])

    def test_empty_strings_are_caught_for_every_verb_that_takes_prose(self):
        self.bad(["delegate", "   "])
        self.bad(["done", "   ", "--verified", "not verified", "--not-done", "nothing outstanding"])
        self.bad(["ask", "human", "\t"])
        self.bad(["tell", "worker-1", "  "])

    def test_done_refuses_a_report_missing_either_of_its_other_two_fields(self):
        """#329: the command enforces what was verified and what was not done."""
        self.bad(["done", "fixed it"])
        self.bad(["done", "fixed it", "--verified", "pytest tests/test_x.py"])
        self.bad(["done", "fixed it", "--not-done", "nothing outstanding"])
        self.bad(["done", "fixed it", "--verified", " ", "--not-done", "nothing outstanding"])

    def test_done_delivers_all_three_fields_on_one_line(self):
        args = parse(["done", " fixed it ", "--verified", "pytest tests/test_x.py",
                      "--not-done", "the docs pass"])
        _validate(args)
        self.assertEqual(args.summary, "fixed it | verified: pytest tests/test_x.py | "
                                       "not done: the docs pass")

    def test_done_and_a_question_must_be_one_line(self):
        self.bad(["done", "fixed it\nand tested it", "--verified", "not verified", "--not-done", "nothing outstanding"])
        self.bad(["ask", "human", "stuck\nbadly"])

    def test_a_question_to_a_person_refuses_a_line_shaped_like_a_report(self):
        """A summary of any length is legal; a question put to a person is not. The verb is
        where the misuse is visible, so this must fail before anything is written."""
        long = "the whole answer, " * 40
        self.bad(["ask", "human", long])
        args = parse(["done", long, "--verified", "not verified", "--not-done", "nothing outstanding"])
        _validate(args)                              # `done` is a report and may be long
        self.assertTrue(args.summary.startswith(long.strip() + " | verified: "))
        args = parse(["ask", "human", "  need a decision on the auth split  ",
                      "--about", "a", "--context", "x", "--blocked", "b", "--catch-up", "c",
                      "--recommend", "d"])
        _validate(args)
        self.assertEqual(args.question, "need a decision on the auth split")

    def test_a_question_to_a_person_carries_its_parts(self):
        """`questions.parts` is what the `sb web` page reads, so its shape is pinned: the
        recommended option first, a file link stored absolute, anything else refused."""
        self.bad(["ask", "human", "which branch?", "--about", "a", "--context", "x",
                  "--blocked", "b", "--catch-up", "c"])              # no --recommend
        self.bad(["ask", "human", "which branch?", "--about", "a", "--blocked", "b",
                  "--catch-up", "c", "--recommend", "d"])            # no --context
        with tempfile.TemporaryDirectory() as directory:
            note = Path(directory) / "note.md"
            note.write_text("x", encoding="utf-8")
            argv = ["ask", "human", "which branch?", "--about", "the auth\nsplit",
                    "--context", "finding one\n\nfinding two", "--blocked", "b", "--catch-up", "c", "--option", "B",
                    "--recommend", "A | because", "--link", "Note | note.md",
                    "--link", "https://example.com/pr/1"]
            with mock.patch("os.getcwd", return_value=directory):
                args = parse(argv)
                _validate(args)
                for bad in ("javascript:alert(1)", "missing.md"):
                    self.bad(argv[:-1] + [bad])
        self.assertEqual(args.parts["about"], "the auth\nsplit")
        self.assertEqual(args.parts["context"], "finding one\n\nfinding two")
        self.assertEqual(args.parts["options"],
                         [{"label": "A", "detail": "because", "recommended": True},
                          {"label": "B", "detail": None, "recommended": False}])
        self.assertEqual(args.parts["links"],
                         [{"title": "Note", "target": str(note.resolve()), "kind": "file"},
                          {"title": None, "target": "https://example.com/pr/1",
                           "kind": "url"}])

    def test_an_answer_may_be_several_lines_and_a_delegate_needs_about(self):
        args = parse(["answer", "1", "yes\nand use main"])
        _validate(args)
        self.assertIn("\n", args.answer)
        with mock.patch.dict(os.environ, {"SB_AGENT": "lead-x"}):
            self.bad(["delegate", "do it", "--name", "x"])
        with mock.patch.dict(os.environ, clear=True):
            _validate(parse(["delegate"]))
        # Not `sb start`: only a human runs it, and they are who `--about` is written for.
        _validate(parse(["start", "--name", "lore2"]))
        self.bad(["start", "--about", "two\nlines"])
        self.bad(["delegate", "do it", "--name", "x", "--about", "two\nlines"])

    def test_a_question_to_an_agent_is_capped_like_a_message(self):
        """The short cap is about what a PERSON reads off a board row. An agent-targeted
        question is delivered as ordinary mail and takes the ordinary message cap."""
        long = "the whole answer, " * 40
        args = parse(["ask", "worker-1", long])
        _validate(args)
        self.assertEqual(args.question, long.strip())

    def test_a_message_body_may_wrap_but_a_task_may_not(self):
        args = parse(["tell", "worker-1", "line one\nline two"])
        _validate(args)                      # stored and read back via `sb inbox`
        self.assertIn("\n", args.message)
        self.bad(["delegate", "line one\nline two"])

    def test_recipients_are_checked_before_the_message_is_written(self):
        self.bad(["tell", "No-Such-Agent", "anyone home?"])
        self.bad(["tell", "worker-1", "Reviewer", "hi"])   # last positional is the message

    def test_parent_and_human_stay_addressable(self):
        for who in ("parent", "human"):
            args = parse(["tell", who, "what now?"])
            _validate(args)
            self.assertEqual(args.who, [who])

    def test_workspace_names_are_branch_names(self):
        """`sb workspace close` and `--workspace` are what name one now: `sb workspace
        new` is deleted, and the rule it was held to travels to the verbs that stayed."""
        self.bad(["workspace", "close", "My Feature"])
        self.bad(["delegate", "t", "--workspace", "no space"])
        args = parse(["workspace", "close", "feature/api-v2"])
        _validate(args)
        self.assertEqual(args.name, "feature/api-v2")

    def test_the_interrupt_verb_is_gone_and_the_mode_replaces_it(self):
        """Item 3.2. Interrupting is a delivery mode of `tell`, and DESIGN-TRUTH's
        rejected list says the verb is not a second way to spell it. Both halves are
        checked here: an agent typing the old verb is told plainly by argparse, and the
        capability it used to reach is still reachable."""
        with self.assertRaises(SystemExit):
            parse(["interrupt", "worker-1", "stop"])
        args = parse(["tell", "worker-1", "stop", "--interrupt"])
        _validate(args)
        self.assertEqual(args.mode, "interrupt")

    def test_the_ask_verb_does_not_wait(self):
        """Item 3.6 removed an `sb ask` that BLOCKED its caller in a poll loop, which is
        the one thing DESIGN-TRUTH forbids outright — no agent ever waits on another agent.
        #325 gave the name back to a verb that records a durable Question and returns; this
        pins that it is the second one, by the shape of its signature."""
        _validate(parse(["ask", "worker-1", "ready?"]))
        from switchboard import broker as broker_mod
        sig = inspect.signature(broker_mod.Broker.ask)
        self.assertEqual([p for p in sig.parameters if p != "self"],
                         ["target", "body", "parts", "me", "task", "stage", "prs"])
        self.assertNotIn("timeout", sig.parameters)

    def test_agent_lookups_are_checked_too(self):
        self.bad(["restore", "Not A Name"])
        self.bad(["tell", "Worker", "stop", "--interrupt"])
        self.bad(["tell", "worker-1", "stop\nnow", "--interrupt"])
        self.bad(["inspect", "worker-1", "-n", "0"])
        self.bad(["log", "--agent", "Worker"])

    def test_verbs_with_nothing_to_check_are_untouched(self):
        for argv in (["status"], ["inbox"], ["doctor"], ["init"], ["presets"],
                     ["cleanup"], ["start", "--about", "a job"], ["start"]):
            _validate(parse(argv))           # must not raise


if __name__ == "__main__":
    unittest.main()
