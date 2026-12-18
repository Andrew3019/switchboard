"""What one agent's page shows, for the agents `sb` has deleted as well."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional

from . import codex, conversation, store, tasks
from .herdr import BLOCKED, WORKING, Herdr, HerdrError

CODEX_SCROLLED = "↓ Back to bottom · esc"
_KEPT = ("name", "session_id", "cwd", "created_at", "role", "parent", "branch", "workspace",
         "about")


def life(db: sqlite3.Connection, name: str, at: Optional[int]) -> Optional[dict]:
    """The agent that had this name at `at`, or the latest one. Names are used again."""
    found: dict[int, dict] = {}
    for e in db.execute("SELECT task_id, payload FROM events WHERE kind IN (?,?) AND "
                        "json_extract(payload, '$.name')=? ORDER BY kind=?",
                        (tasks.JOINED, store.FORGOTTEN, name, store.FORGOTTEN)):
        p = json.loads(e["payload"])
        if p.get("created_at"):
            found[p["created_at"]] = {**{k: p.get(k) for k in _KEPT}, "task_id": e["task_id"],
                                      "deleted": True}
    row = store.get_agent(db, name)
    if row is not None:
        found[row["created_at"]] = {**dict(row), "deleted": False}
    past = [c for c in found if at is None or c <= at] or sorted(found)[:1]
    return found[max(past)] if past else None


def transcript(a: dict, checkout: Path) -> Optional[Path]:
    """The file Claude Code or Codex saved this agent's conversation in, if it is there."""
    if not a["session_id"]:
        return None
    path = codex.rollout_path(a["name"], str(a["session_id"]), checkout)
    if path is None and (d := store.transcript_dir(a["cwd"])) is not None:
        path = d / f"{a['session_id']}.jsonl"
    return path if path is not None and path.is_file() else None


def read(db: sqlite3.Connection, a: dict, checkout: Path, *, before: Optional[int],
         since: Optional[int], around: Optional[int] = None) -> dict:
    """A part of the conversation. `file` changes when the agent moves to another one."""
    path = transcript(a, checkout)
    if path is None:
        return {"file": None, "entries": [], "start": 0, "end": 0}
    mail = conversation.Mail(db, a["name"])
    got = conversation.read(path, mail, before=before, since=since, around=around)
    task = (a.get("task") or "").strip()
    first = next((e for e in got["entries"] if e["kind"] == "user"), None)
    if got["start"] == 0 and first and first["from"] is None:
        if a["deleted"]:
            first["from"] = a["parent"] or "human"
        elif task and task in first["text"]:
            first.update({"from": a["parent"] or "human", "text": task})
    return {"file": path.stem, **got}


def waiting(db: sqlite3.Connection, a: dict) -> list[dict]:
    """What a person sent this agent that it has not read yet."""
    if a["deleted"]:
        return []
    return [dict(r) for r in db.execute(
        "SELECT id, body AS text, created_at AS at FROM messages WHERE to_agent=? AND "
        "from_agent=? AND read_at IS NULL AND created_at>=? ORDER BY id",
        (a["name"], tasks.HUMAN, a["created_at"]))]


def under(agents: list[dict], name: str) -> list[str]:
    """The agents below this one whose pane is open, deepest first."""
    out, level = [], [name]
    while level:
        level = [a["name"] for a in agents if a["parent"] in level
                 and a["name"] != name and a["name"] not in out]
        out = level + out
    panes = {a["name"] for a in agents if not tasks.pane_closed(a)}
    return [n for n in out if n in panes]


def stop(h: Herdr, pane: str, stuck: bool = False) -> bool:
    """Press Esc if this pane is working, at a menu, or `stuck`. -> whether it was pressed.

    In a Codex terminal that is scrolled up, the first Esc only goes back to the bottom.
    """
    a = next((a for a in h.list_agents() if a.pane_id == pane
              and (stuck or a.state in (WORKING, BLOCKED))), None)
    if a is None:
        return False
    if a.raw.get("agent") == codex.PROVIDER \
            and CODEX_SCROLLED in h.read_pane(pane, source="visible"):
        h.pane_keys(pane, "esc")
    h.pane_keys(pane, "esc")
    return True


def wraps_paste(h: Herdr, pane: str, is_agent: bool) -> bool:
    """Is there something here that takes a paste as one piece: an agent or a shell prompt?"""
    try:
        return is_agent or h.pane_shell(pane) is not None or any(
            p["pane_id"] == pane and p.get("agent") for p in h.pane_list())
    except HerdrError:
        return False
