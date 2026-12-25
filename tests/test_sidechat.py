"""The side chat: a copy that can only read, and that closing removes without touching the agent."""

import json
import os
import re
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from switchboard import codex, sidechat, store, web
from tests.test_web import WebTest

CLAUDE = """#!/usr/bin/env python3
import json, os, sys
arg = lambda k: sys.argv[sys.argv.index(k) + 1]
new = "--fork-session" in sys.argv
session = arg("--session-id") if new else arg("--resume")
text, folder = sys.stdin.read(), os.environ["FOLDER"]
said = lambda kind, t: json.dumps({"type": kind, "message": {"content": t}}) + "\\n"
with open(f"{folder}/{session}.jsonl", "a") as f:
    if new:
        f.write(json.dumps({"type": "queue-operation", "content": text}) + "\\n")
        f.write(open(f"{folder}/{arg('--resume')}.jsonl").read())
    f.write(said("user", text) + said("assistant", "sure"))
json.dump([sys.argv, dict(os.environ)], open(f"{folder}/ran.json", "w"))
"""


class Claude(WebTest):
    def test_a_copy_answers_as_nobody_and_closing_leaves_the_agents_session_alone(self):
        home = self.checkout.parent
        bin_ = home / "bin"
        bin_.mkdir()
        (bin_ / "claude").write_text(CLAUDE)
        (bin_ / "claude").chmod(0o755)
        env = {"HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}", "SB_AGENT": "w",
               "HERDR_PANE_ID": "p", "CLAUDE_CODE_SESSION_ID": "agent", "SB_WEB_TOKEN": "t"}
        with mock.patch.dict(os.environ, env):
            folder = store.transcript_dir(str(self.checkout))
            folder.mkdir(parents=True)
            os.environ["FOLDER"] = str(folder)
            store.create_agent(self.db, name="w", role="worker", session_id="agent",
                               cwd=str(self.checkout))
            own = folder / "agent.jsonl"
            own.write_text(json.dumps({"type": "user", "message": {"content": "the task"}}) + "\n")
            before = own.read_bytes()

            def chat(do, arg=None):
                code, got = web.side_chat(self.repo, "w", None, do, arg)
                self.assertEqual(code, 200)
                return got

            for text in ("why?", "and then?"):
                self.assertEqual(chat("send", text), {"ok": True})
                late = time.time() + 20
                while chat("state")["working"] and time.time() < late:
                    time.sleep(0.05)
            self.assertIsNone(chat("state")["error"])
            self.assertEqual([e["text"] for e in chat("read")["entries"]],
                             ["why?", "sure", "and then?", "sure"])
            argv, ran_in = json.loads((folder / "ran.json").read_text())
            self.assertFalse((set(env) - {"HOME", "PATH"}) & set(ran_in))
            self.assertIn("--settings", argv)
            self.assertEqual(len(list(folder.glob("*.jsonl"))), 2)
            self.assertEqual(chat("close"), {"ok": True})
        self.assertEqual(list(folder.glob("*.jsonl")), [own])
        self.assertEqual(own.read_bytes(), before)
        self.assertFalse(any((self.repo.db_path.parent / sidechat.DIRNAME).iterdir()))


class OnlyReads(unittest.TestCase):
    def test_every_tool_but_the_ones_that_read_files_is_refused(self):
        refuse, allow = sidechat._guard()["hooks"]["PreToolUse"]
        self.assertIn("exit 2", refuse["hooks"][0]["command"])
        for tool in ("Bash", "Write", "Agent", "mcp__x__Read", "ReadMcpResourceTool", "Read"):
            reads = tool == "Read"
            self.assertEqual(bool(re.search(refuse["matcher"], tool)), not reads, tool)
            self.assertEqual(bool(re.search(allow["matcher"], tool)), reads, tool)

    def test_a_codex_copy_keeps_the_model_and_nothing_that_could_act(self):
        with tempfile.TemporaryDirectory() as tmp:
            theirs, home = Path(tmp) / "agent", Path(tmp) / "side" / "codex-home"
            theirs.mkdir()
            (theirs / "AGENTS.md").write_text("rules")
            (theirs / "config.toml").write_text(
                'model = "m"\nsandbox_mode = "workspace-write"\n'
                '[mcp_servers.x]\ncommand = "x"\n[[hooks.Stop]]\nmatcher = "*"\n')
            codex.write_side_home(home, theirs)
            made = tomllib.loads((home / "config.toml").read_text())
        self.assertEqual((made["model"], made["sandbox_mode"]), ("m", "read-only"))
        self.assertFalse({"mcp_servers", "hooks"} & set(made))
        self.assertFalse(made["features"]["apps"] or made["agents"]["enabled"])
