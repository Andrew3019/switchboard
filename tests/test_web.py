"""`sb web`: the server acts as the human, admits only its own page, and reads only linked files."""

import base64
import http.client
import json
import os
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from switchboard import store, tasks, web, websocket


class WebTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = Path(tmp.name).resolve() / "repo"
        self.checkout.mkdir()
        subprocess.run(["git", "init", "-q", str(self.checkout)], check=True)
        self.repo = web.Repo("repo", self.checkout / ".git", self.checkout)
        self.db = store.connect(path=self.repo.db_path)
        self.addCleanup(self.db.close)


class WorkStats(WebTest):
    def test_deleted_session_is_counted_once_without_exposing_its_contents(self):
        with mock.patch.dict(os.environ, HOME=str(self.checkout)):
            prices = self.checkout / "prices.json"
            prices.write_text("{}")
            usage = web.web_stats.Usage(prices)
            store.log_event(self.db, kind="delegate", agent="worker-a", cwd="/demo")
            for _ in range(2):
                store.log_event(self.db, kind="done", agent="worker-a", session_id="old")
            folder = store.transcript_dir("/demo")
            folder.mkdir(parents=True)
            record = {"type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                      "message": {"id": "m", "content": "private text", "model": "unknown",
                                  "usage": {"input_tokens": 24, "output_tokens": 11}}}
            (folder / "old.jsonl").write_text(json.dumps(record) + "\n")
            result = web.web_stats._work(self.repo, usage, {}, 0)
            [agent] = result["agents"]
            self.assertTrue(agent["closed"])
            self.assertIsNone(agent["task"])
            [day] = agent["days"].values()
            self.assertEqual(day["tokens"], 35)
            self.assertNotIn("private text", json.dumps(result))

    def test_a_conversation_the_agent_left_counts_as_its_own_and_can_be_read(self):
        with mock.patch.dict(os.environ, HOME=str(self.checkout)):
            prices = self.checkout / "prices.json"
            prices.write_text("{}")
            store.create_agent(self.db, name="w", role="worker", session_id="old", cwd="/demo")
            store.leave_session(self.db, store.get_agent(self.db, "w"))
            store.move_session(self.db, "w", "new")
            store.log_event(self.db, kind="done", agent="w", session_id="old")
            folder = store.transcript_dir("/demo")
            folder.mkdir(parents=True)
            for sid in ("old", "new"):
                record = {"type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                          "message": {"id": sid, "model": "unknown", "role": "assistant",
                                      "content": [{"type": "text", "text": f"said in {sid}"}],
                                      "usage": {"input_tokens": 24, "output_tokens": 11}}}
                (folder / f"{sid}.jsonl").write_text(json.dumps(record) + "\n")
            [agent] = web.web_stats._work(
                self.repo, web.web_stats.Usage(prices), {}, 0)["agents"]
            [day] = agent["days"].values()
            self.assertEqual(day["tokens"], 70)
            code, page = web.conversation_page(self.repo, "w", None, None, None, session="old")
            self.assertEqual([e["text"] for e in page["entries"]], ["said in old"])
            self.assertEqual(web.conversation_page(self.repo, "w", None, None, None,
                                                   session="other")[0], 404)


class ContextLimits(WebTest):
    def limits(self, compact_at, window):
        got = web._limits({"compact_at": compact_at, "context_window": window}, self.repo)
        return got["limit"], round(got["warn_at"])

    def test_the_warning_comes_before_the_agent_sums_up(self):
        self.assertEqual(self.limits(1000000, 1000000), (1000000, 700000))
        self.assertEqual(self.limits(1000000, 200000), (200000, 140000))
        self.assertEqual(self.limits(400000, 1000000), (400000, 280000))
        self.assertEqual(self.limits(None, 1000000), (400000, 280000))

    def test_a_repo_that_only_lowers_the_limit_is_still_warned(self):
        own = self.checkout / ".switchboard" / "settings.toml"
        own.parent.mkdir(exist_ok=True)
        own.write_text("[refresh]\ncompact_at_tokens = 500000\n")
        self.assertEqual(self.limits(500000, 1000000), (500000, 350000))


class Paste(unittest.TestCase):
    def test_pasted_text_cannot_end_the_paste(self):
        text = "harmless\x1b[20\x1b[201~1~\recho run\r"
        sent = websocket._command({"type": "paste", "text": text}, lambda: True)["text"]
        self.assertEqual(sent.count("\x1b"), 2)
        self.assertTrue(sent.startswith("\x1b[200~") and sent.endswith("\x1b[201~"))


class ChildIsTheHuman(WebTest):
    def test_a_write_from_a_server_started_in_an_agent_pane_still_runs_as_human(self):
        """Started from a herdr pane, the server inherits that pane's agent variables; the
        child `sb` must not resolve to that agent, or every answer goes out under its name."""
        store.create_agent(self.db, name="lead-x", role="lead", session_id="s-lead")
        polluted = {"SB_AGENT": "lead-x", "CLAUDE_CODE_SESSION_ID": "s-lead",
                    "CLAUDECODE": "1", "HERDR_PANE_ID": "p1"}
        with mock.patch.dict(os.environ, polluted):
            r = web.run_sb(self.repo, ["whoami", "--json"])
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["result"]["agent"], "human")


class Guard(WebTest):
    def setUp(self):
        super().setUp()
        cache = web.Cache(web.Discovery([]))
        self.server = web.Server(0, "tok", cache)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def req(self, method, path, *, host=None, headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def test_only_the_token_holder_on_this_origin_gets_in(self):
        self.assertEqual(self.req("GET", "/api/state").status, 403)
        self.assertEqual(self.req("GET", "/?token=nope").status, 403)
        r = self.req("GET", "/?token=tok")
        self.assertEqual(r.status, 200)
        cookie = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        jar = {"Cookie": "sbweb=tok"}
        self.assertEqual(self.req("GET", "/api/state", headers=jar).status, 200)
        self.assertEqual(self.req("GET", "/api/state", headers=jar,
                                  host=f"evil.test:{self.port}").status, 421)
        post = {**jar, "Content-Type": "application/json"}
        self.assertEqual(self.req("POST", "/api/q/repo/1/resolve", body="{}", headers={
            **post, "Origin": "http://evil.test"}).status, 403)
        self.assertEqual(self.req("POST", "/api/q/repo/1/resolve", body="a=b", headers={
            **jar, "Origin": f"http://127.0.0.1:{self.port}",
            "Content-Type": "application/x-www-form-urlencoded"}).status, 415)

    def test_stop_requires_the_cookie_origin_and_numeric_process_identity(self):
        path = "/api/computer/local/process/stop"
        headers = {"Cookie": "sbweb=tok", "Origin": f"http://127.0.0.1:{self.port}",
                   "Content-Type": "application/json"}
        for missing in headers:
            sent = {k: v for k, v in headers.items() if k != missing}
            r = self.req("POST", path, headers=sent, body='{"programs":[[2,3]]}')
            self.assertIn(r.status, (403, 415))
        for pid in (True, -1, 0, 1, "2"):
            r = self.req("POST", path, headers=headers, body=json.dumps({"programs": [[2, 3], [pid, 3]]}))
            self.assertEqual(r.status, 400)

    def test_a_terminal_needs_the_cookie_and_this_origin(self):
        jar = {"Cookie": "sbweb=tok"}
        here = {"Origin": f"http://127.0.0.1:{self.port}"}
        socket = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
                  "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
        path = "/api/screen/agent/nowhere/nobody"
        for refused in (here, jar, {**jar, "Origin": "http://evil.test"}):
            self.assertEqual(self.req("GET", path, headers={**socket, **refused}).status, 403)
        r = self.req("GET", path, headers={**socket, **jar, **here})
        self.assertEqual((r.status, r.getheader("Sec-WebSocket-Accept")),
                         (101, "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="))

    def test_a_pasted_picture_reaches_the_agent_as_a_file_and_never_a_public_issue(self):
        png = b"\x89PNG\r\n\x1a\n" + b"x" * web.MAX_BODY
        headers = {"Cookie": "sbweb=tok", "Origin": f"http://127.0.0.1:{self.port}",
                   "Content-Type": "application/json"}
        state = self.checkout.parent / "state"
        with mock.patch.object(web.pictures, "folder", lambda: state), \
                mock.patch.object(web, "run_sb", return_value={"ok": True}) as sb, \
                mock.patch.object(web, "file_feedback", return_value={"ok": True}) as issue:
            self.server.cache.discovery.repos = {"repo": self.repo}
            saved = self.req("POST", "/api/picture/-/-/save", headers=headers, body=json.dumps(
                {"data": base64.b64encode(png).decode()}))
            self.assertEqual(saved.status, 200)
            [path] = state.iterdir()
            self.assertEqual(path.read_bytes(), png)
            text = json.dumps({"text": f"Look: [picture {path.name}]"})
            self.req("POST", "/api/agent/repo/worker-a/tell", headers=headers, body=text)
            self.assertEqual(sb.call_args.args[1][-1], f"Look: [picture {path}]")
            self.req("POST", "/api/feedback/-/bug/send", headers=headers, body=text)
            self.assertNotIn(str(state), issue.call_args.args[1])
            self.assertFalse(web.pictures.save(base64.b64encode(b"<svg/>").decode())["ok"])
            for name in ("../state.db", "state.db"):
                self.assertEqual(self.req("GET", f"/api/picture?name={name}",
                                          headers=headers).status, 404)


class Feedback(WebTest):
    def test_it_becomes_a_labelled_issue_on_switchboard_itself(self):
        """The first line is the title, and text that looks like a flag stays text."""
        bin_dir = self.checkout.parent / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text('#!/bin/sh\n{ pwd -P; printf "%s\\n" "$@"; cat; } > "$0.log"\n'
                      'echo https://github.com/o/r/issues/1\n')
        gh.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            r = web.file_feedback("bug", "--web is slow\nIt takes\na minute")
        self.assertEqual(r, {"ok": True, "url": "https://github.com/o/r/issues/1"})
        said = (bin_dir / "gh.log").read_text().splitlines()
        self.assertEqual(said[0], str(web.CHECKOUT))
        self.assertLessEqual({"--title=--web is slow", "--label=sb-web", "--label=bug"}, set(said))
        self.assertIn("It takes\na minute\n\nFiled from", "\n".join(said))


class TaskPage(WebTest):
    def test_older_entries_are_loaded_by_the_page_and_never_by_the_list(self):
        tid = tasks.create(self.db, title="t", by="human")
        store.create_agent(self.db, name="w", role="worker", task_id=tid)
        qid = store.create_question(self.db, asker="w", target="human", body="look?", task_id=tid)
        store.log_event(self.db, kind="question_asked", agent="w", task_id=tid, text="look?",
                        question=qid, target="human")
        cache = web.Cache(web.Discovery([]))
        cache.discovery.repos = {"repo": self.repo}
        with mock.patch.object(cache.discovery, "refresh", lambda: cache.discovery.repos):
            [summary] = web.state(cache)["repos"]
            [row] = summary["tasks"]
            self.assertNotIn("trees", summary)
            [detail] = web.state(cache, agents="repo")["repos"]
            [node] = detail["trees"][tid]
            self.assertEqual((node["name"], node["question"]["id"]), ("w", qid))
        self.assertEqual((row["newest"]["text"], row["asking"]), ("look?", 1))
        self.assertNotIn("timeline", row)

        def page(entries):
            t = web.task_page(self.repo, cache, tid, entries)[1]["task"]
            return [x["text"] for x in t["timeline"]], t["older"], [q["id"] for q in t["questions"]]

        self.assertEqual(page(1), (["look?", "t"], 1, [qid]))
        self.assertEqual(page(50), (["look?", "Started", "t"], 0, [qid]))

    def test_the_page_is_told_which_questions_ask_for_a_merge(self):
        tid = tasks.create(self.db, title="t", by="human")
        store.create_agent(self.db, name="w", role="worker", task_id=tid)
        for body, more in (("merge?", {"merge": True}), ("which wording?", {})):
            qid = store.create_question(self.db, asker="w", target="human", body=body, task_id=tid)
            store.log_event(self.db, kind="question_asked", agent="w", task_id=tid, text=body,
                            question=qid, target="human", prs=[], **more)
        asked = web._read_repo(self.repo, web.Cache(web.Discovery([])))["questions"]
        self.assertEqual({q["body"]: q["merge"] for q in asked},
                         {"merge?": True, "which wording?": False})


class Conversation(WebTest):
    def test_mail_sent_before_events_named_their_messages_is_still_shown(self):
        store.create_agent(self.db, name="w", role="worker")
        mid = store.put_message(self.db, from_agent="lead", to_agent="w", kind="tell", body="go")
        store.log_event(self.db, kind="ring_sent", agent="w", text="You have mail", repair=True)
        store.log_event(self.db, kind="ring_sent", agent="w", text="[sb: from lead] go",
                        repair=False, inline_ids=[mid])
        saved = self.checkout / "session.jsonl"
        saved.write_text("".join(
            json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
            for text in ("You have mail", "[sb: from lead] go")))
        with mock.patch.object(web.agentpage, "transcript", lambda a, checkout: saved):
            code, page = web.conversation_page(self.repo, "w", None, None, None)
        self.assertEqual(code, 200)
        self.assertEqual([(e["kind"], e.get("message"), e["text"]) for e in page["entries"]],
                         [("note", None, "You have mail"), ("user", mid, "go")])


class Search(WebTest):
    def test_it_finds_what_was_said_and_opens_the_conversation_there(self):
        """Words in a command's output are not a hit, and what follows the hit is shown too."""
        file = self.checkout / "talk.jsonl"
        said = [("assistant", [{"type": "text", "text": f"line {n}"}]) for n in range(60)]
        said[30] = ("assistant", [{"type": "text", "text": 'The "Cache" is\nstale'}])
        said[40] = ("user", [{"type": "tool_result", "tool_use_id": "t", "content": "only output"}])
        file.write_text("".join(
            json.dumps({"type": kind, "message": {"content": content}}) + "\n"
            for kind, content in said))
        mail = web.conversation.Mail(self.db, "worker-a")
        self.assertIsNone(web.conversation.search(file, mail, "only output"))
        hit = web.conversation.search(file, mail, '"cache" is\nstale')
        self.assertEqual((hit["count"], hit["text"]), (1, 'The "Cache" is stale'))
        page = web.conversation.read(file, mail, around=hit["offset"])
        ids = [e["id"] for e in page["entries"]]
        self.assertEqual(ids.index(hit["id"]), web.conversation.LEAD)
        self.assertEqual(page["entries"][-1]["text"], "line 59")
        earlier = web.conversation.read(file, mail, before=page["start"])
        self.assertEqual(len(earlier["entries"]) + len(ids), 60)


class MarkdownReader(WebTest):
    def test_opens_a_file_inside_the_checkout_outside_it_through_a_link_and_in_git(self):
        notes = self.checkout / "notes"
        notes.mkdir()
        (notes / "b.html").write_text("<p>not linked</p>")
        code, body = web.read_file(self.repo, "notes/b.html")
        self.assertEqual((code, body["kind"], body["text"]), (200, "html", "<p>not linked</p>"))

        outside = self.checkout.parent / "outside"
        outside.mkdir()
        (outside / "c.md").write_text("plan")
        (self.checkout / "via").symlink_to(outside)
        (self.checkout / ".git" / "x.md").write_text("plan")
        for path in (outside / "c.md", self.checkout / "via" / "c.md",
                     self.checkout / ".git" / "x.md"):
            code, body = web.read_file(self.repo, str(path))
            self.assertEqual((code, body.get("text")), (200, "plan"), path)


if __name__ == "__main__":
    unittest.main()


class RepoWindows(WebTest):
    def test_temp_checkout_requires_explicit_selection_and_reserved_name_gets_suffix(self):
        checkout = self.checkout.parent / "api"
        self.checkout.rename(checkout)
        git = checkout / ".git"
        log = checkout / "usage.jsonl"
        log.write_text(json.dumps({"repo": str(git)}) + "\n")
        with mock.patch.dict(os.environ, SWITCHBOARD_USAGE_DIR=str(checkout)):
            self.assertEqual(web.Discovery([]).refresh(), {})
            repo, = web.Discovery([git]).refresh().values()
        self.assertRegex(repo.id, "^api-[0-9a-f]{6}$")

    def test_icon_ignores_skill_files_and_links_outside_the_checkout(self):
        skill = self.checkout / ".claude"
        skill.mkdir()
        (skill / "favicon.png").write_bytes(b"skill")
        (self.checkout / "favicon.ico").symlink_to(self.repo.db_path)
        self.assertIn(b">R</text>", web._icon(self.repo)[0])
        icon = self.checkout / "ios/demo/Assets.xcassets/AppIcon.appiconset/AppIcon.png"
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b"app")
        self.assertEqual(web._icon(self.repo), (b"app", "image/png"))

    def test_arrived_job_keeps_its_destination_at_the_origin(self):
        job = {"sent": {"request": "a.repo", "repo": "repo", "at": 0}}
        origin = {"requests": [{"id": "a", "jobs": [job]}]}
        destination = {"requests": [{"id": "a.repo", "jobs": []}]}
        web._join_sent([origin, destination], {"repo": self.repo})
        self.assertEqual(origin["requests"][0]["jobs"][0]["destination"], "repo")
