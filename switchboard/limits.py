"""How much of the person's own Claude and Codex plans is used, read from the two tools.

Both reads cost no tokens. Only names, percentages and times leave this module: what else the
tools answer, such as an account id, is dropped here and never logged.
"""

from __future__ import annotations

import datetime
import json
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Optional

READ_EVERY = 300
READ_AT_LEAST = 60
TIMEOUT = 45
HOUR = 3600
CLAUDE = ["-p", "/usage", "--output-format", "stream-json", "--verbose",
          "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "",
          "--tools", "", "--safe-mode"]


def _limit(name: str, percent: float, window: int, resets_at: float) -> dict:
    return {"name": name, "percent": round(percent), "window": window, "resets_at": int(resets_at)}


def claude_limits(output: str) -> list[dict]:
    """The limits in what `claude -p /usage` printed, or none when it reports none."""
    found = []
    for line in output.splitlines():
        said = json.loads(line) if line.startswith("{") else {}
        rates = (said.get("usage_report") or {}).get("rate_limits") or {}
        for x in rates.get("limits") or []:
            model = ((x.get("scope") or {}).get("model") or {}).get("display_name")
            name = {"session": "5 hours", "weekly_all": "Week, all models",
                    "weekly_scoped": model and f"Week, {model}"}.get(x["kind"])
            if name and x.get("resets_at"):
                found.append(_limit(
                    name, x["percent"], (5 if x["kind"] == "session" else 168) * HOUR,
                    datetime.datetime.fromisoformat(
                        x["resets_at"].replace("Z", "+00:00")).timestamp()))
    return found


def codex_limits(answer: dict) -> list[dict]:
    """The limits in Codex's answer to `account/rateLimits/read`, named by their length."""
    found = []
    for x in ((answer.get("rateLimits") or {}).get(k) for k in ("primary", "secondary")):
        if x and x.get("windowDurationMins") and x.get("resetsAt"):
            hours = round(x["windowDurationMins"] / 60)
            name = "Week" if hours == 168 else f"{hours} hours" if hours < 48 \
                else f"{round(hours / 24)} days"
            found.append(_limit(name, x["usedPercent"], hours * HOUR, x["resetsAt"]))
    return found


def _read_claude(env: dict, folder: str) -> list[dict]:
    return claude_limits(subprocess.run(
        ["claude", *CLAUDE], cwd=folder, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=TIMEOUT, check=True).stdout)


def _read_codex(env: dict, folder: str) -> list[dict]:
    with subprocess.Popen(["codex", "app-server"], cwd=folder, env=env, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as p:
        late = threading.Timer(TIMEOUT, p.kill)
        late.start()

        def ask(n: int, method: str, params: Optional[dict] = None) -> dict:
            p.stdin.write(json.dumps({"id": n, "method": method, "params": params}) + "\n")
            p.stdin.flush()
            for line in p.stdout:
                said = json.loads(line)
                if said.get("id") == n:
                    if "result" not in said:
                        raise ValueError(f"codex refused {method}")
                    return said["result"]
            raise ValueError("codex stopped answering")

        try:
            ask(0, "initialize", {"clientInfo": {
                "name": "switchboard", "title": None, "version": "1"}})
            p.stdin.write('{"method": "initialized"}\n')
            if ask(1, "account/read", {}).get("account") is None:
                return []
            return codex_limits(ask(2, "account/rateLimits/read"))
        finally:
            late.cancel()


TOOLS: tuple[tuple[str, Callable[[dict, str], list[dict]]], ...] = (
    ("claude", _read_claude), ("codex", _read_codex))


class Limits:
    """The last reading of each tool. Reading happens in the background, and only when asked for."""

    def __init__(self, env: Callable[[], dict]):
        self.env = env
        self.lock = threading.Lock()
        self.began = 0.0
        self.reading = False
        self.last: dict[str, dict] = {}

    def get(self, fresh: bool) -> dict[str, Any]:
        """What is known now. Starts a new reading when the last one is old."""
        with self.lock:
            due = time.time() - self.began >= (READ_AT_LEAST if fresh else READ_EVERY)
            if due and not self.reading:
                self.began, self.reading = time.time(), True
                threading.Thread(target=self._read, daemon=True).start()
            return {"now": int(time.time()), "reading": self.reading,
                    "tools": [self.last[t] for t, _ in TOOLS if t in self.last]}

    def _read(self) -> None:
        try:
            threads = [threading.Thread(target=self._one, args=t, daemon=True) for t in TOOLS]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            with self.lock:
                self.reading = False

    def _one(self, tool: str, read: Callable[[dict, str], list[dict]]) -> None:
        found: list[dict] = []
        if shutil.which(tool):
            try:
                with tempfile.TemporaryDirectory(prefix="sb-limits-") as folder:
                    found = read(self.env(), folder)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                return
        with self.lock:
            if found:
                self.last[tool] = {"tool": tool, "at": int(time.time()), "limits": found}
            else:
                self.last.pop(tool, None)
