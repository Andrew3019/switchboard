"""An agent's saved conversation as entries a page can draw.

Reads the file Claude Code or Codex writes. A position in it is a byte offset, so a page can
ask for what came before or after without the file being read again. Any record that is not
known here becomes an entry that names it.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator, Optional

from . import codex
from .broker import RING_COVERED, RING_OPEN
from .output import _record_time, _text_of, as_sent, same_words

BLOCK = 512 * 1024
TEXT_MAX = 20_000
LEAD = 20                       # entries shown before the one that was asked for
FROM = re.compile(r"\[sb: from ([\w-]+)[^\]\n]*\]\s*")
TAGGED = re.compile(r"\s*<(task-notification|command-name|command-message|local-command-stdout|"
                    r"local-command-stderr|bash-input|bash-stdout|bash-stderr)>")
COMMAND = {k: re.compile(rf"<command-{k}>(.*?)</command-{k}>", re.S) for k in ("name", "args")}
TAGS = re.compile(r"</?[a-z-]+>")
NOTES = {"task-notification": "A background task reported", "bash-input": "Command typed",
         "command-name": "Command typed", "command-message": "Command typed"}
BOOKKEEPING = frozenset({
    "turn_duration", "stop_hook_summary", "compact_boundary", "deferred_tools_record",
    "environment", "silent_turn_reminder", "prompt_snapshot", "deferred_tools_delta",
    "mcp_instructions_delta", "skill_listing", "date", "model", "agent_listing_delta",
    "session_context", "credential_org", "remote_session_change", "auto_mode",
    "compact_file_reference", "instructions", "edited_text_file", "file", "hook_success",
    "hook_blocking_error",
    "nested_memory", "thinking_drop", "command_permissions", "diagnostics",
    "total_tokens_reminder", "task_status", "hook_additional_context", "invoked_skills"})


class Mail:
    """What `sb` put into one agent's session, so each message is drawn as it was written."""

    def __init__(self, db: sqlite3.Connection, agent: str):
        self.rings: dict[str, list[dict]] = {}
        by_id, seen = {}, set()
        for e in db.execute("SELECT id, kind, payload, created_at FROM events WHERE agent=? "
                            "AND kind IN (?,?) ORDER BY id", (agent, RING_OPEN, RING_COVERED)):
            p = json.loads(e["payload"])
            if e["kind"] == RING_COVERED:
                ring, ids = by_id.get(p["ring"]), p["ids"]
            else:
                ring = by_id[e["id"]] = {"at": e["created_at"], "ids": []}
                self.rings.setdefault(same_words(as_sent(p["text"])), []).append(ring)
                ids = [*p.get("inline_ids", ()), *p.get("notice_ids", ())]
            if ring:
                ring["ids"] += [i for i in ids if i not in seen]
                seen.update(ids)
        self.messages = {r["id"]: r for r in db.execute(
            "SELECT id, from_agent, body, created_at FROM messages WHERE to_agent=?", (agent,))}

    def sent(self, text: str, at: Optional[float]) -> Optional[list[sqlite3.Row]]:
        """The messages this text carried, or None when no ring of ours sent it."""
        rings = self.rings.get(same_words(text))
        if not rings:
            return None
        ring = next((r for r in reversed(rings) if at is None or r["at"] <= at + 5), rings[0])
        return [self.messages[i] for i in ring["ids"] if i in self.messages]


def _cut(text: str) -> str:
    return text if len(text) <= TEXT_MAX else (
        f"{text[:TEXT_MAX]}\n\n(cut here: {len(text) - TEXT_MAX} more characters)")


def _put_to_agent(text: str, at: Optional[float], mail: Mail) -> Iterator[dict]:
    """Entries for text that went into the session as a message."""
    text = as_sent(text)
    sent = mail.sent(text, at)
    if sent:
        for m in sent:
            body = FROM.sub("", m["body"], count=1) if FROM.match(m["body"]) else m["body"]
            yield {"kind": "user", "from": m["from_agent"], "message": m["id"], "text": body}
        return
    if sent is not None:
        yield {"kind": "note", "title": "sb reminded it to read its inbox", "text": text}
        return
    if m := TAGGED.match(text):
        clean = TAGS.sub("", text).strip()
        if m[1] in ("command-name", "command-message"):
            named = [COMMAND[k].search(text) for k in COMMAND]
            clean = " ".join(x[1].strip() for x in named if x and x[1].strip())
        title = NOTES.get(m[1], "Command output")
        if title != "Command typed" and (len(clean) > 120 or "\n" in clean):
            yield {"kind": "note", "title": title, "text": clean}
        else:
            yield {"kind": "note", "title": f"{title}: {clean}", "text": None}
        return
    if text.startswith("[Request interrupted by user"):
        yield {"kind": "note", "title": "Stopped", "text": None}
        return
    parts = FROM.split(text)
    if parts[0].strip():
        yield {"kind": "user", "from": None, "text": parts[0].strip()}
    for who, body in zip(parts[1::2], parts[2::2]):
        yield {"kind": "user", "from": who, "text": body.strip()}


def _result(content: Any) -> str:
    if not isinstance(content, list):
        return _text_of(content)
    return "\n".join(b["text"] if b.get("type") == "text" else
                     f"(a {b.get('type')}, shown in the terminal only)" for b in content)


def _claude(rec: dict, mail: Mail) -> Iterator[dict]:
    kind, at = rec.get("type"), _record_time(rec)
    if kind in ("user", "assistant"):
        if rec.get("isMeta") or rec.get("isSidechain"):
            return
        content = rec["message"]["content"]
        if rec.get("isCompactSummary"):
            yield {"kind": "note", "title": "Earlier messages were summed up for the agent",
                   "text": _text_of(content)}
            return
        for b in [{"type": "text", "text": content}] if isinstance(content, str) else content:
            t = b.get("type")
            if t == "text":
                if not b["text"].strip():
                    continue
                if kind == "user":
                    yield from _put_to_agent(b["text"], at, mail)
                else:
                    yield {"kind": "agent", "text": b["text"]}
            elif t == "tool_use":
                yield {"kind": "step", "step": b["id"], "tool": b["name"],
                       "input": b.get("input") or {}}
            elif t == "tool_result":
                yield {"kind": "result", "step": b["tool_use_id"],
                       "text": _result(b.get("content")), "failed": bool(b.get("is_error"))}
            elif t not in ("thinking", "redacted_thinking"):
                yield {"kind": "unknown", "title": t}
        return
    sub = rec.get("subtype") or (rec.get("attachment") or {}).get("type") or kind
    if sub == "queued_command":
        prompt = rec["attachment"].get("prompt")
        yield from _put_to_agent(_text_of(prompt), at, mail)
    elif sub == "local_command":
        yield from _put_to_agent(rec["content"], at, mail)
    elif kind == "system" and sub not in BOOKKEEPING and rec.get("content"):
        yield {"kind": "note", "title": sub.replace("_", " ").capitalize(),
               "text": TAGS.sub("", str(rec["content"]))}
    elif "uuid" in rec and sub not in BOOKKEEPING:
        yield {"kind": "unknown", "title": sub}


def _codex(rec: dict, mail: Mail, exec_mode: bool) -> Iterator[dict]:
    p, at = rec.get("payload") or {}, _record_time(rec)
    if rec["type"] != "event_msg":
        return
    kind = p.get("type")
    if kind == "error":
        yield {"kind": "note", "title": "Error", "text": str(p.get("message") or "")}
    elif kind == "task_complete" and p.get("error"):
        yield {"kind": "note", "title": "Error", "text": p["error"]["message"]}
    elif kind == "turn_aborted":
        yield {"kind": "note", "title": "Stopped", "text": None}
    elif exec_mode and kind in ("user_message", "agent_message") and p.get("message"):
        yield from _put_to_agent(p["message"], at, mail) if kind == "user_message" \
            else [{"kind": "agent", "text": p["message"]}]
    if kind != "item_completed":
        return
    item = p["item"]
    t, step = item["type"], item.get("id")
    if t in ("UserMessage", "AgentMessage"):
        text = codex.content_text(item.get("content"))
        if t == "AgentMessage":
            yield {"kind": "agent", "text": text}
        elif text.strip():
            yield from _put_to_agent(text, at, mail)
        return
    if t in ("Reasoning", "ContextCompaction"):
        return
    said: dict[str, Any] = {k: v for k, v in item.items() if k not in ("type", "id")}
    out, failed = "", item.get("status") == "failed"
    if t == "CommandExecution":
        cmd = item.get("command")
        said = {"command": cmd[-1] if isinstance(cmd, list) else str(cmd or "")}
        out, failed = item.get("aggregated_output") or "", bool(item.get("exit_code"))
    elif t == "FileChange":
        said = {"file_path": ", ".join(item.get("changes") or {}), "changes": item.get("changes")}
        out = item.get("stderr") or item.get("stdout") or ""
    elif t == "McpToolCall":
        got = item.get("result") or {}
        said = item.get("arguments") or {}
        out, failed = _result(got.get("content")), bool(got.get("isError"))
        t = f"{item.get('server')} {item.get('tool')}"
    elif t not in ("WebSearch", "Extension", "ImageView"):
        yield {"kind": "unknown", "title": t}
        return
    yield {"kind": "step", "step": step, "tool": t, "input": said}
    yield {"kind": "result", "step": step, "text": out, "failed": failed}


def _shown(e: dict) -> dict:
    if e.get("text"):
        e["text"] = _cut(e["text"])
    if "input" in e:
        e["input"] = {k: _cut(v if isinstance(v, str) else json.dumps(v, indent=2))
                      for k, v in e["input"].items()}
    return e


def _entries(data: bytes, start: int, mail: Mail, exec_mode: bool) -> list[list[dict]]:
    """The entries of each record in `data`, which begins at `start` in the file."""
    out, pos = [], start
    for raw in data.splitlines(keepends=True):
        here, pos = pos, pos + len(raw)
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        try:
            found = list(_codex(rec, mail, exec_mode) if "payload" in rec
                         else _claude(rec, mail))
        except (KeyError, TypeError, AttributeError, IndexError):
            found = [{"kind": "unknown", "title": str(rec.get("type"))}]
        at = _record_time(rec)
        out.append([{**_shown(e), "id": f"{here}.{i}", "at": int(at) if at else None}
                    for i, e in enumerate(found)])
    return [x for x in out if x]


def search(path: Path, mail: Mail, words: str) -> Optional[dict]:
    """Where a person or the agent last said `words`: `{at, id, offset, text, count}`, or None."""
    words = words.lower()
    raw = json.dumps(words, ensure_ascii=False)[1:-1].encode()
    data = path.read_bytes()
    low = data.lower()
    exec_mode = b'"item_completed"' not in data[:BLOCK]
    last, count, pos = None, 0, low.find(raw)
    while pos >= 0:
        start = data.rfind(b"\n", 0, pos) + 1
        end = data.find(b"\n", pos) + 1 or len(data)
        for e in (e for x in _entries(data[start:end], start, mail, exec_mode) for e in x):
            text = e.get("text") or ""
            if e["kind"] in ("user", "agent") and (here := text.lower().find(words)) >= 0:
                count += 1
                lead = max(0, here - 40)
                last = {"at": e["at"], "id": e["id"], "offset": start,
                        "text": ("..." if lead else "") + " ".join(text[lead:here + 160].split())}
        pos = low.find(raw, end)
    return last and {**last, "count": count}


def read(path: Path, mail: Mail, *, before: Optional[int] = None, since: Optional[int] = None,
         around: Optional[int] = None, count: int = 100) -> dict:
    """`{entries, start, end}`: everything saved after `since`, or the newest `count` entries
    saved before `before`, or everything from a little before `around`. `start` is 0 once there
    is nothing earlier."""
    if around is not None:
        ahead = read(path, mail, before=around, count=LEAD) if around else \
            {"entries": [], "start": 0}
        rest = read(path, mail, since=around)
        return {"entries": ahead["entries"] + rest["entries"], "start": ahead["start"],
                "end": rest["end"]}
    with path.open("rb") as f:
        size = f.seek(0, 2)

        def span(lo: int, hi: int) -> bytes:
            f.seek(lo)
            return f.read(hi - lo)

        head = span(0, min(size, BLOCK))
        exec_mode = b'"item_completed"' not in head
        if since is not None:
            data = span(since, size) if since < size else b""
            data = data[:data.rfind(b"\n") + 1]
            found = _entries(data, since, mail, exec_mode)
            return {"entries": [e for x in found for e in x], "start": None,
                    "end": since + len(data)}
        hi = min(before, size) if before is not None else size
        if before is None:
            lo = hi
            while lo and b"\n" not in span(lo, hi):
                lo = max(0, lo - BLOCK)
            hi = lo + span(lo, hi).rfind(b"\n") + 1
        lo, step, found = hi, BLOCK, []
        while lo and sum(e["kind"] != "result" for x in found for e in x) < count:
            lo = max(0, lo - step)
            step *= 2
            data = span(lo, hi)
            cut = data.find(b"\n") + 1 if lo else 0
            found = _entries(data[cut:], lo + cut, mail, exec_mode)
        total, keep = 0, len(found)
        while keep and total < count:
            keep -= 1
            total += sum(e["kind"] != "result" for e in found[keep])
        kept = found[keep:]
        start = int(kept[0][0]["id"].split(".")[0]) if kept and (keep or lo) else 0
        return {"entries": [e for x in kept for e in x], "start": start, "end": hi}
