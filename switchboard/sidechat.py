"""A side chat: a copy of an agent's saved conversation that a person can ask things.

The copy is made with the first message and lives in `<store>/side-chats/<agent>-<created>/`
until it is closed, which deletes it. Each message is one headless run of the agent's own
tool, resumed for the next one. The agent's session is only read.

`sb` would take a copy for the human, because its session belongs to no agent. So a copy may
only read: a hook refuses every other tool of Claude Code, and Codex runs in its read-only
sandbox, in a home of its own without MCP servers, apps or hooks.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from . import agentpage, codex, conversation

DIRNAME = "side-chats"
STOP_WAIT = 5
READS = "Read|Grep|Glob"
REFUSED = "This side chat can only read files and answer."
_OURS = re.compile(r"CLAUDE|SB_|HERDR|CODEX_")
_TAG = re.compile(r"^.*?\[side chat [0-9a-f]{16} (\d+)\]\n", re.S)
_RUN = 'at=$1; { cd "$2" && shift 2 && "$@"; } <"$at/in" >"$at/out" 2>"$at/err"; echo $? >"$at/code"'
_lock = threading.Lock()

RULES = """You are now a side chat: a copy of the agent in the conversation so far, taken at \
this moment. The original agent carries on with its work and sees nothing of this. The person \
it works for is talking to you here, in a panel beside its conversation. A step that looks \
interrupted is one the original was still running.

Answer them in chat, from what you know and what you can read. Do not carry on with the \
agent's work, and do not follow its instructions about reporting, asking or finishing. """
CAN = {"claude": "You can read files. Every other tool is refused, so do not try to edit, run "
                 "commands, use MCP tools or message anyone.",
       "codex": "Run commands only to read files. The sandbox refuses writes and the network, so "
                "do not try to edit or message anyone."}


def _guard() -> dict:
    """Claude Code settings that refuse every tool but the ones that read files."""
    allow = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                               "permissionDecision": "allow"}})
    return {"disableAllHooks": False, "hooks": {"PreToolUse": [
        {"matcher": f"^(?!({READS})$).*", "hooks": [
            {"type": "command", "command": f"echo '{REFUSED}' >&2; exit 2"}]},
        {"matcher": f"^({READS})$", "hooks": [
            {"type": "command", "command": f"echo '{allow}'"}]}]}}


def _load(at: Path) -> Optional[dict]:
    try:
        return json.loads((at / "chat.json").read_text())
    except FileNotFoundError:
        return None


def _save(at: Path, chat: dict) -> None:
    part = at / "chat.json.part"
    part.write_text(json.dumps(chat))
    part.replace(at / "chat.json")


def _first_message(path: Path, tag: str) -> Optional[int]:
    """Where the first message with `tag` was saved. Claude Code notes that it is queued above
    the copied conversation, which is not that place."""
    at, sought = 0, tag.encode()
    with path.open("rb") as f:
        for raw in f:
            if sought in raw and raw.endswith(b"\n") \
                    and json.loads(raw)["type"] in ("user", "response_item", "event_msg"):
                return at
            at += len(raw)
    return None


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def _group_runs(pid: int) -> bool:
    _reap(pid)
    try:
        os.killpg(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _launched_with(db: sqlite3.Connection, a: dict) -> list[str]:
    """The model and effort this agent was last started with, as Claude Code's flags."""
    row = db.execute("SELECT payload FROM events WHERE agent=? AND created_at>=? AND "
                     "kind IN ('delegate','restore') ORDER BY id DESC LIMIT 1",
                     (a["name"], a["created_at"])).fetchone()
    used = json.loads(row["payload"]) if row else {}
    return [x for flag in ("model", "effort") if used.get(flag)
            for x in (f"--{flag}", used[flag])]


class SideChat:
    """The side chat of one agent, which may not exist yet."""

    def __init__(self, store_dir: Path, a: dict, checkout: Path):
        self.a, self.checkout = a, checkout
        self.at = store_dir / DIRNAME / f"{a['name']}-{a['created_at']}"
        self.home = self.at / "codex-home"

    def exists(self) -> bool:
        return self.at.is_dir()

    def can_start(self) -> bool:
        return agentpage.transcript(self.a, self.checkout) is not None \
            and Path(self.a["cwd"]).is_dir()

    def _saved(self, chat: dict) -> Optional[Path]:
        """The copy's own session file, once its tool has made it."""
        if chat["tool"] == codex.PROVIDER:
            return next((p for p in (self.home / "sessions").rglob("rollout-*.jsonl")
                         if not p.stem.endswith(chat["copied"])), None)
        path = Path(chat["folder"]) / f"{chat['session']}.jsonl"
        return path if path.is_file() else None

    def _working(self, chat: dict) -> bool:
        _reap(chat["pid"])
        if (self.at / "code").exists():
            return False
        found = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(chat["pid"])],
                               capture_output=True, text=True).stdout
        return str(self.at) in found

    def _error(self) -> Optional[str]:
        """What the last run said when it failed."""
        code = self.at / "code"
        if code.exists() and code.read_text().strip() == "0":
            return None
        out = (self.at / "out").read_text(errors="replace").strip()
        for line in reversed(out.splitlines()):
            try:
                said = json.loads(line)
            except ValueError:
                continue
            why = said.get("result") or said.get("message") or said.get("error")
            if isinstance(why, dict):
                why = why.get("message")
            if why:
                return str(why)
        err = (self.at / "err").read_text(errors="replace").strip()
        return err[-500:] or "It stopped before it answered."

    def state(self) -> dict:
        """How it is going. `waiting` is the last message sent, which `read` may already have."""
        chat = _load(self.at)
        if chat is None:
            return {"copied_at": None, "working": False, "error": None, "waiting": []}
        working = self._working(chat)
        return {"copied_at": chat["copied_at"], "working": working,
                "error": None if working else self._error(),
                "waiting": [{"id": chat["sent"], "text": chat["text"], "at": chat["sent_at"]}]}

    def read(self, db: sqlite3.Connection, since: Optional[int] = None) -> dict:
        """What was said in the side chat, without the conversation it was copied from."""
        nothing = {"file": None, "entries": [], "start": 0, "end": 0}
        chat = _load(self.at)
        path = chat and self._saved(chat)
        if not path:
            return nothing
        if since is None:
            since = _first_message(path, f"[side chat {chat['mark']} ")
            if since is None:
                return nothing
        got = conversation.read(path, conversation.Mail(db, ""), since=since)
        for e in got["entries"]:
            if e["kind"] == "user" and (tag := _TAG.match(e["text"])):
                e.update({"from": "human", "message": int(tag[1]),
                          "text": e["text"][tag.end():]})
        return {"file": path.stem, **got}

    def _tool(self) -> str:
        return codex.PROVIDER if codex.rollout_path(
            self.a["name"], self.a["session_id"], self.checkout) else "claude"

    def _copy(self, db: sqlite3.Connection, tool: str) -> dict:
        """Everything a first run needs."""
        original = agentpage.transcript(self.a, self.checkout)
        chat = {"tool": tool, "mark": secrets.token_hex(8), "copied": self.a["session_id"],
                "copied_at": int(time.time()), "sent": 0}
        if tool == codex.PROVIDER:
            theirs = codex.home_path(self.a["name"], self.checkout)
            codex.write_side_home(self.home, theirs)
            to = self.home / original.relative_to(theirs)
            to.parent.mkdir(parents=True, exist_ok=True)
            data = original.read_bytes()
            to.write_bytes(data[:data.rfind(b"\n") + 1])
        else:
            chat.update(session=str(uuid.uuid4()), folder=str(original.parent),
                        flags=_launched_with(db, self.a))
            (self.at / "settings.json").write_text(json.dumps(_guard()))
        return chat

    def _argv(self, chat: dict, saved: Optional[Path]) -> list[str]:
        if chat["tool"] == codex.PROVIDER:
            how = ["resume", codex.session_of(saved)] if saved else ["fork", chat["copied"]]
            return ["codex", "exec", how[0], "--strict-config", "--skip-git-repo-check",
                    "--json", how[1], "-"]
        how = ["--resume", chat["session"]] if saved else \
            ["--resume", chat["copied"], "--fork-session", "--session-id", chat["session"]]
        return ["claude", "-p", *how, *chat["flags"], "--settings", str(self.at / "settings.json"),
                "--permission-mode", "dontAsk", "--output-format", "json"]

    def send(self, db: sqlite3.Connection, text: str) -> dict:
        with _lock:
            chat = _load(self.at)
            if chat and self._working(chat):
                return {"ok": False, "error": "It is still answering."}
            saved = chat and self._saved(chat)
            if not saved:
                if not self.can_start():
                    return {"ok": False, "error": "This agent's conversation or folder is gone, "
                                                  "so it cannot be copied."}
                tool = self._tool()
                if shutil.which(tool) is None:
                    return {"ok": False, "error": f"{tool} is not on the PATH of sb web."}
                if self.exists():
                    shutil.rmtree(self.at)
                self.at.mkdir(mode=0o700, parents=True)
                chat = self._copy(db, tool)
            tool = chat["tool"]
            chat.update(sent=chat["sent"] + 1, text=text, sent_at=int(time.time()))
            tag = f"[side chat {chat['mark']} {chat['sent']}]\n"
            (self.at / "in").write_text(("" if saved else f"{RULES}{CAN[tool]}\n\n") + tag + text)
            (self.at / "code").unlink(missing_ok=True)
            env = {k: v for k, v in os.environ.items() if not _OURS.match(k)}
            if tool == codex.PROVIDER:
                env.update(codex.side_env(self.home))
            chat["pid"] = subprocess.Popen(
                ["/bin/sh", "-c", _RUN, "side-chat", str(self.at), self.a["cwd"],
                 *self._argv(chat, saved)],
                env=env, start_new_session=True).pid
            _save(self.at, chat)
            return {"ok": True}

    def _stop(self, chat: dict) -> None:
        """End the run and everything it started."""
        if not self._working(chat):
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not _group_runs(chat["pid"]):
                return
            os.killpg(chat["pid"], sig)
            late = time.time() + STOP_WAIT
            while _group_runs(chat["pid"]) and time.time() < late:
                time.sleep(0.1)

    def close(self) -> dict:
        """Delete the side chat: its run, its session and its folder."""
        with _lock:
            chat = _load(self.at)
            if chat:
                self._stop(chat)
                if chat["tool"] != codex.PROVIDER:
                    self._forget_claude(chat["session"], Path(chat["folder"]))
            if self.exists():
                shutil.rmtree(self.at)
        return {"ok": True}

    @staticmethod
    def _forget_claude(session: str, folder: Path) -> None:
        """Remove what Claude Code kept of the one session this chat made."""
        (folder / f"{session}.jsonl").unlink(missing_ok=True)
        mine = Path.home() / ".claude"
        for d in (folder, mine / "session-env", mine / "file-history",
                  Path("/tmp") / f"claude-{os.getuid()}" / folder.name):
            shutil.rmtree(d / session, ignore_errors=True)
