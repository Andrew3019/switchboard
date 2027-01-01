"""Later: notes a person keeps for work that is not for now.

A note is a title, the parts in `PARTS` that have something in them, and questions with a box for
his answer. The table `laters` holds it, and `<store>/later/<id>/` holds
what a fresh agent needs to pick it up: the conversation up to the save, the files the note names,
and a list of the code, whose commit is kept at `refs/sb/later/<id>`. None of it depends on a
worktree or on a tool's own conversation files, because both get deleted.

An agent's note is written by a copy of that agent in a detached `sb later-note run`, which only
reads. The agent goes on with its work. The copy writes what Andrew reads first, and the page shows
that while the brief, the files and a check by a fresh agent follow. They only ever add. `store.mutation` guards every change, and a lock in the
note's folder says that a process is working on it.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Optional

from . import (agentpage, codex, config, dispatcher, models, newtask, output, pictures, refresh, roles,
               sidechat, stages, store, tasks)
from .herdr import PERMISSION_MODE

if TYPE_CHECKING:
    from .broker import Broker

WRITING, NEW, KEPT, STARTING, GONE = "writing", "new", "kept", "starting", "gone"
LISTED = (WRITING, NEW, KEPT)
ID = re.compile(r"[0-9a-f]{8}")
REQUEST = "later-"
REF = "refs/sb/later/"
CONVERSATION = "conversation.jsonl"
SAID = "his-messages.md"
SUGGESTED_FOR = 14 * 86400
TITLE_MAX = 80
FILE_MAX = 20_000_000
RUN_TIMEOUT = 900
LAUNCH_WAIT = 30
TRIES = 3
SAID_MAX = 20_000
QUESTIONS = 2
BLOCK = 1024 * 1024
PARTS = {"what": "What this is", "asked": "You asked for", "known": "What we know",
         "list": "The list", "decided": "You decided", "stands": "Where it stands"}
KEPT_BY_UNDO = ("title", "parts", "questions", "brief", "files")
PICTURE = re.compile(rf"\[picture (/[^\]]+/{pictures.NAME.pattern})\]")


# What a note has before anything is known of it. `rev` goes up with every change of its words,
# `written` is the parts before Andrew edited them, `rest` is true while the brief and the files are
# still to come, `busy` is what he asked to change, `was` is what undoing that change puts back, and
# `before` is the state undoing a removal does.
BLANK = {"n": 0, "rev": 0, "tries": 0, "starts": 0, "title": "", "parts": {}, "questions": [],
         "brief": "", "written": None, "rest": False, "talk": False, "suggested": False,
         "busy": None, "was": None, "before": None,
         "line": None, "changes": 0, "unchanged": None, "agent": None, "agent_at": None, "task": None, "seen": None, "entry": None,
         "ask": None, "until": None, "cwd": None, "head": None, "session": None, "tool": None,
         "flags": (), "lost": (), "request": None}


# -- the rows --------------------------------------------------------------


def _split(text: str, written: str) -> tuple[dict, list]:
    """The parts and the questions of a note saved as one text, going only by its own labels."""
    parts: dict[str, list] = {k: [] for k in PARTS}
    questions: list[dict] = []
    label, said = "Question for you:", "You said:"
    asks = [p[len(label):].strip() for p in re.split(r"\n\s*\n", written) if p.startswith(label)]
    quoting = False
    for p in re.split(r"\n\s*\n", text.strip()):
        if p.startswith(label):
            p = p[len(label):].strip()
            ask = next((a for a in asks if p.startswith(a)), p.partition("\n")[0])
            questions.append({"ask": ask, "answer": " ".join(p[len(ask):].split())})
        elif questions and not p.startswith(said):
            questions[-1]["answer"] = " ".join([*questions[-1]["answer"].split(), *p.split()])
        elif quoting or re.search(r"\byou (said|added|answered|wrote)\b", p, re.I):
            quoting ^= len(re.findall('["\u201c\u201d]', p)) % 2
            parts["asked"].append(p.removeprefix(said).strip())
        elif all(re.match(r"\d+\. ", x) for x in p.splitlines()) and p:
            parts["list"].append(p)
        else:
            parts["what"].append(p)
    return {k: "\n\n".join(v) for k, v in parts.items()}, questions


def _in_parts(r: dict) -> dict:
    """A note saved before notes had parts, in parts."""
    if "text" in r:
        text, written = r.pop("text"), r.get("written")
        if r.get("agent") or r.get("brief"):
            r["parts"], r["questions"] = _split(text, written or text)
            if written is not None:
                r["written"] = _split(written, written)[0]
        else:
            r["parts"] = {"what": text}
            r["written"] = written and {"what": written}
    return r


def _read(row: sqlite3.Row) -> dict:
    r = {**BLANK, **_in_parts(json.loads(row["record"])), "id": row["id"], "state": row["state"],
         "created_at": row["created_at"]}
    if r["was"] and "text" in r["was"]:
        was = _in_parts({**r["was"], "agent": r["agent"]})
        r["was"] = {k: was.get(k, []) for k in KEPT_BY_UNDO}
    return r


def get(db: sqlite3.Connection, nid: str) -> dict:
    row = db.execute("SELECT * FROM laters WHERE id=?", (nid,)).fetchone()
    if row is None:
        raise KeyError(f"there is no note {nid} in Later")
    return _read(row)


def _put(db: sqlite3.Connection, r: dict) -> None:
    kept = {k: v for k, v in r.items() if k not in ("id", "state", "created_at")}
    db.execute("INSERT OR REPLACE INTO laters(id, state, created_at, record) VALUES(?,?,?,?)",
               (r["id"], r["state"], r["created_at"], json.dumps(kept)))


def _free(r: dict, states: tuple[str, ...]) -> dict:
    """The note, if it is in one of `states` and nothing is rewriting it."""
    if r["state"] not in states or r["busy"]:
        raise ValueError("The note is being written." if r["busy"] or r["state"] == WRITING
                         else "The note is not in Later any more.")
    return r


def _change(db: sqlite3.Connection, nid: str, states: tuple[str, ...], **fields: Any) -> dict:
    """Set `fields` on a note in one of `states` that nothing is rewriting."""
    with store.mutation(db):
        r = _free(get(db, nid), states)
        r.update(fields)
        _put(db, r)
    return r


def _ignored(r: dict) -> bool:
    return r["suggested"] and r["state"] == NEW and store.now() - r["touched_at"] > SUGGESTED_FOR


def _all(db: sqlite3.Connection, *states: str) -> list[dict]:
    return [_read(row) for row in db.execute(
        f"SELECT * FROM laters WHERE state IN ({','.join('?' * len(states))})", states)]


def listed(db: sqlite3.Connection) -> tuple[list[dict], Optional[dict]]:
    """The notes the page shows, newest first, and the line about what was done last."""
    try:
        rows = [_read(r) for r in db.execute("SELECT * FROM laters")]
    except sqlite3.OperationalError:            # a readonly reader of a store older than the table
        return [], None
    shown = [r for r in rows if r["state"] in LISTED and not _ignored(r)
             and not (r["suggested"] and r["state"] == WRITING)]
    shown.sort(key=lambda r: (-r["created_at"], r["n"], r["id"]))
    line = max((r["line"] | {"id": r["id"]} for r in rows if r["line"]),
               key=lambda x: x["at"], default=None)
    if line and store.now() - line["at"] > newtask.SHOWN_FOR:
        line = None
    if line and line["until"] and store.now() > line["until"]:
        line["undo"] = None
    return [{"id": r["id"], "title": r["title"], "parts": r["parts"],
             "questions": r["questions"], "at": r["created_at"],
             "kept": r["state"] == KEPT, "suggested": r["suggested"], "rev": r["rev"],
             "changes": r["changes"], "unchanged": r["unchanged"],
             "writing": r["state"] == WRITING or bool(r["busy"]),
             "agent": r["agent"], "agent_at": r["agent_at"], "task": r["task"],
             "entry": r["entry"], "files": r["files"]} for r in shown], line


def _line(did: str, lead: str, title: str, tail: str, *, undo: bool,
          until: Optional[int] = None) -> dict:
    return {"did": did, "lead": lead, "title": title, "tail": tail, "at": time.time(),
            "undo": did if undo else None, "until": until}


def _new(**fields: Any) -> dict:
    now = store.now()
    return {**BLANK, "files": [], "id": secrets.token_hex(4), "state": WRITING, "created_at": now,
            "touched_at": now, "at": now, **fields}


# -- what is saved with a note ----------------------------------------------


def folder(repo: Path, nid: str) -> Path:
    return store.store_dir(repo) / "later" / nid


def _clone(src: Path, dst: Path) -> None:
    """Copy a file or a folder, sharing its blocks where the disk can."""
    if sys.platform == "darwin" and subprocess.run(
            ["cp", "-cR", str(src), str(dst)], capture_output=True).returncode == 0:
        return
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copyfile(src, dst)


def _resumed_from(rec: dict) -> bool:
    """Is this the Codex record of a message or of what a tool answered?"""
    kind = (rec.get("payload") or {}).get("type") or ""
    return rec["type"] == "response_item" and (kind == "message" or kind.endswith("_output"))


def _cut(path: Path, offset: Optional[int]) -> Optional[float]:
    """End a conversation with the record at `offset`, or with its last whole one. -> when the
    record at `offset` was written.

    Codex shows what the agent did in one record and resumes from the one it writes next.
    """
    with path.open("r+b") as f:
        if offset is not None:
            f.seek(offset)
            last = json.loads(f.readline())
            shown = (last.get("payload") or {}).get("item")
            if shown and shown["type"] != "UserMessage":
                while raw := f.readline():
                    if _resumed_from(json.loads(raw)):
                        break
            f.truncate(f.tell())
            return output._record_time(last)
        end = f.seek(0, 2)
        while end:
            lo = max(0, end - BLOCK)
            f.seek(lo)
            at = f.read(end - lo).rfind(b"\n")
            if at >= 0:
                f.truncate(lo + at + 1)
                break
            end = lo
    return None


def _git(cwd: str, *args: str, env: Optional[dict] = None) -> str:
    p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True,
                       env={**os.environ, **(env or {})})
    if p.returncode:
        raise ValueError(f"git {args[0]}: {p.stderr.strip()[-300:]}")
    return p.stdout.strip()


def _save_code(b: "Broker", at: Path, r: dict) -> None:
    """Keep the agent's commit, with a commit on top for what it had not committed."""
    if not r["cwd"] or not Path(r["cwd"]).is_dir():
        return
    top = _git(r["cwd"], "rev-parse", "--show-toplevel")
    head = _git(top, "rev-parse", "HEAD")
    index = at / "index"
    theirs = Path(_git(top, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    if theirs.exists():
        shutil.copyfile(theirs, index)
    who = {f"GIT_{x}_{k}": v for x in ("AUTHOR", "COMMITTER")
           for k, v in (("NAME", "switchboard"), ("EMAIL", "switchboard@localhost"))}
    mine = {"GIT_INDEX_FILE": str(index), **who}
    _git(top, "add", "-A", env=mine)
    tree, commit, loose = _git(top, "write-tree", env=mine), head, 0
    index.unlink(missing_ok=True)
    if tree != _git(top, "rev-parse", "HEAD^{tree}"):
        commit = _git(top, "commit-tree", tree, "-p", head, "-m", "Not committed when saved for later",
                      env=who)
        loose = len(_git(top, "diff", "--name-only", head, commit).splitlines())
    _git(top, "update-ref", f"{REF}{r['id']}", commit)
    r["head"] = head
    main = stages.default_branch(b.repo)
    base = next((_git(top, "merge-base", head, x) for x in (f"origin/{main}", main)
                 if tasks._git(top, "rev-parse", "--verify", "--quiet", x) is not None), None)
    if commit == base:
        return
    ahead = _git(top, "log", "--oneline", f"{base}..{head}") if base else ""
    said = "Its branch" + (f", with {loose} file{'s' if loose != 1 else ''} that "
                           f"{'were' if loose != 1 else 'was'} not committed" if loose else "")
    (at / "code.txt").write_text(
        f"Branch: {tasks._git(top, 'branch', '--show-current') or 'none'}".strip()
        + f"\nSaved as: {REF}{r['id']}\nStarted from main at: {base or 'unknown'}\n"
        + (f"\nCommits:\n{ahead}\n" if ahead else "")
        + (f"\nNot committed:\n{_git(top, 'diff', '--stat', head, commit)}\n" if loose else "")
        + (f"\nEverything since main:\n{_git(top, 'diff', '--stat', base, commit)}\n" if base else ""))
    r["files"].append({"kind": "code", "name": "Code", "line": said, "path": str(at / "code.txt")})


def _snapshot(b: "Broker", r: dict, a: dict, path: Optional[Path], upto: str,
              offset: Optional[int] = None, home: Optional[Path] = None) -> None:
    """Copy the conversation at `path` up to `offset`, and the code as it is now."""
    at = folder(b.repo, r["id"])
    at.mkdir(mode=0o700, parents=True)
    r.update(agent=a["name"], agent_at=a["created_at"], task=a["task_id"], cwd=a["cwd"])
    if path is not None:
        _clone(path, at / CONVERSATION)
        r["until"] = _cut(at / CONVERSATION, offset)
        r["files"].append({"kind": "conversation", "name": "Conversation",
                           "line": f"{a['name']}, {upto}", "path": str(at / CONVERSATION)})
        if home is not None:
            codex.write_side_home(at / "codex-home", home)
            to = at / "codex-home" / path.relative_to(home)
            to.parent.mkdir(parents=True)
            _clone(at / CONVERSATION, to)
            r.update(tool=codex.PROVIDER, session=codex.session_of(path))
        else:
            r.update(tool="claude", session=path.stem, flags=sidechat._launched_with(b.db, a))
            if (beside := path.with_suffix("")).is_dir():
                _clone(beside, at / "conversation-files")
    try:
        _save_code(b, at, r)
    except (ValueError, OSError) as e:
        store.log_event(b.db, kind="later_code_not_saved", agent=a["name"], note=r["id"],
                        error=str(e))


def _keep_files(at: Path, cwd: Optional[str], named: list[dict],
                known: frozenset = frozenset()) -> list[dict]:
    """Copy the files a note names, except the ones at `known`. -> how the page lists them, with
    where each was. Files that share a `shown` are one row there."""
    out: list[dict] = []
    for x, path in ((x, p) for x in named for p in x["paths"]):
        src = Path(cwd or "/", Path(path).expanduser())
        try:
            real = src.resolve(strict=True)
            if str(real) in known or any(f["was"] == str(real) for f in out):
                continue
            if not real.is_file() or real.stat().st_size > FILE_MAX:
                raise OSError("it is not a file, or it is over 20 MB")
            (at / "files").mkdir(exist_ok=True)
            to = at / "files" / real.name
            n = 1
            while to.exists():
                n += 1
                to = to.with_name(f"{n}-{real.name}")
            _clone(real, to)
        except (OSError, RuntimeError, ValueError) as e:
            out.append({"kind": "lost", "name": src.name, "line": str(e), "was": str(src)})
            continue
        out.append({"kind": "file", "name": to.name, "line": dispatcher.flat(x["what"], 120),
                    "path": str(to), "was": str(real), "shown": dispatcher.flat(x["name"], 40),
                    "main": x["matters"]})
    return out


def _pictures(parts: dict) -> list[dict]:
    """The pictures the words of a note show, as files to keep."""
    return [{"name": "Picture", "what": "A picture", "matters": False, "paths": [p]}
            for text in parts.values() for p in PICTURE.findall(text)]


# -- saving ----------------------------------------------------------------


def _source(b: "Broker", a: dict, session: Optional[str] = None, side: bool = False
            ) -> tuple[Optional[Path], Optional[Path]]:
    """The conversation file of an agent, and its Codex home when it has one."""
    if side:
        chat = sidechat.SideChat(store.store_dir(b.repo), a, b.repo)
        saved = sidechat._load(chat.at)
        path = saved and chat._saved(saved)
        return path or None, chat.home if path and saved["tool"] == codex.PROVIDER else None
    if session:
        past = next((p for p in store.past_sessions(b.db, a["name"], a["created_at"])
                     if p["session_id"] == session), None)
        a = {**a, **(past or {})}
    path = agentpage.transcript(a, b.repo)
    theirs = codex.home_path(a["name"], b.repo)
    return path, theirs if path is not None and path.is_relative_to(theirs) else None


def _open_suggestion(db: sqlite3.Connection, agent: str, besides: str = "") -> Optional[dict]:
    return next((r for r in _all(db, WRITING, NEW) if r["suggested"] and r["agent"] == agent
                 and r["id"] != besides and not _ignored(r)), None)


def _begin(b: "Broker", r: dict) -> dict:
    with store.mutation(b.db):
        _put(b.db, r)
    store.log_event(b.db, kind="later_saved", agent=r["agent"], note=r["id"],
                    suggested=r["suggested"])
    launch(b, r["id"])
    return r


def save_words(b: "Broker", me: str, words: str, *, suggest: bool) -> Optional[dict]:
    """An agent passes on what Andrew asked it to save, or suggests something itself.

    None when it already has a suggestion open.
    """
    if suggest and _open_suggestion(b.db, me):
        return None
    a = dict(store.get_agent(b.db, me))
    r = _new(title=dispatcher.flat(words, TITLE_MAX), suggested=suggest,
             ask={"kind": "suggested" if suggest else "asked", "words": words})
    path, home = _source(b, a)
    _snapshot(b, r, a, path, "up to the suggestion" if suggest else "up to your message", home=home)
    return _begin(b, r)


def save_quote(b: "Broker", name: str, at: Optional[int], quote: str, why: str, on: str, *,
               entry: Optional[str] = None, session: Optional[str] = None,
               side: bool = False) -> dict:
    """Andrew selected `quote` and pressed Later. `entry` is the message it is in."""
    a = agentpage.life(b.db, name, at)
    if a is None:
        raise KeyError(f"no agent {name}")
    path, home = _source(b, a, session, side)
    if path is None:
        raise ValueError(f"The conversation of {name} is gone, so nothing can be saved from it.")
    r = _new(title=dispatcher.flat(quote, TITLE_MAX),
             entry=None if session or side else entry,
             ask={"kind": "selected", "quote": quote, "why": why, "on": on})
    _snapshot(b, r, a, path, "up to this message", int(entry.split(".")[0]) if entry else None,
              home)
    return _begin(b, r)


def save_typed(b: "Broker", text: str, task: Optional[str] = None) -> dict:
    """Andrew's own words, kept as they are."""
    title, parts = text.strip().splitlines()[0], {"what": text.strip()}
    r = _new(state=KEPT, title=dispatcher.flat(title, TITLE_MAX), parts=parts, written=parts,
             seen=task, line=_line("saved", "Saved for later.", "", "",
                                                         undo=True))
    at = folder(b.repo, r["id"])
    at.mkdir(mode=0o700, parents=True)
    r["files"] = _keep_files(at, None, _pictures(parts))
    main = stages.default_branch(b.repo)
    r["head"] = (tasks._git(b.repo, "rev-parse", "--verify", "--quiet", f"origin/{main}")
                 or tasks._git(b.repo, "rev-parse", "HEAD") or "").strip() or None
    with store.mutation(b.db):
        _put(b.db, r)
    return r


# -- the copy that writes ---------------------------------------------------


def _record(**fields: dict) -> dict:
    return {"type": "object", "properties": fields, "required": list(fields),
            "additionalProperties": False}


_TEXT = {"type": "string"}


def _list(of: dict) -> dict:
    return {"type": "array", "items": of}


_WORDS = {"title": _TEXT, **dict.fromkeys(PARTS, _TEXT)}
_MORE = {"files": _list(_record(name=_TEXT, what=_TEXT, matters={"type": "boolean"},
                                paths=_list(_TEXT))),
         "links": _list(_record(url=_TEXT, what=_TEXT))}
_NOTES = _record(he_asked={"type": "boolean"},
                 notes=_list(_record(**_WORDS, questions=_list(_TEXT))))
_BRIEF = _record(brief=_TEXT, **_MORE)
_GAPS = _record(answers=_TEXT, questions=_list(_TEXT), **_MORE)
_CHANGED = _record(**_WORDS, questions=_list(_record(ask=_TEXT, answer=_TEXT)), brief=_TEXT,
                   **_MORE)
_CHECKED = _record(questions=_list(_TEXT))
_JUDGED = _record(questions=_list(_TEXT), show={"type": "boolean"}, why=_TEXT)


@contextlib.contextmanager
def _timed(b: "Broker", r: dict, step: str) -> Iterator[dict]:
    """Log how long a step of writing a note took, with what the step puts in the dict."""
    seen: dict = {}
    began = time.monotonic()
    try:
        yield seen
    finally:
        store.log_event(b.db, kind="later_step", agent=r["agent"], note=r["id"], step=step,
                        seconds=round(time.monotonic() - began, 1), **seen)


def _copy_says(b: "Broker", r: dict, step: str, prompt: str, schema: Optional[dict] = None) -> Any:
    """One answer from a copy of the agent, made from the saved conversation. It can only read."""
    if not r["session"]:
        raise ValueError("no conversation was saved")
    at = folder(b.repo, r["id"])
    cwd = r["cwd"] if r["cwd"] and Path(r["cwd"]).is_dir() else str(store.main_checkout(b.repo))
    env = {k: v for k, v in os.environ.items() if not sidechat._OURS.match(k)}
    env[store.SIDE_CHAT_ENV] = r["agent"]
    with tempfile.TemporaryDirectory(prefix="sb-later-") as tmp:
        out = Path(tmp) / "answer"
        if r["tool"] == codex.PROVIDER:
            env.update(codex.side_env(at / "codex-home"))
            argv = ["codex", "exec", "fork", "--strict-config", "--skip-git-repo-check",
                    "--ephemeral", "-c", 'sandbox_mode="read-only"', "-o", str(out)]
            if schema:
                (Path(tmp) / "schema.json").write_text(json.dumps(schema))
                argv += ["--output-schema", str(Path(tmp) / "schema.json")]
            argv += [r["session"], "-"]
        else:
            env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
            argv = ["claude", "-p", "--resume", str(at / CONVERSATION), "--fork-session",
                    "--no-session-persistence", *r["flags"], "--tools", "Read,Grep,Glob",
                    "--strict-mcp-config", "--permission-mode", PERMISSION_MODE,
                    "--add-dir", str(at), "--output-format", "json",
                    *(["--json-schema", json.dumps(schema)] if schema else [])]
        with _timed(b, r, step) as seen:
            try:
                p = subprocess.run(argv, input=prompt, capture_output=True, text=True, cwd=cwd,
                                   env=env, timeout=RUN_TIMEOUT)
            except subprocess.TimeoutExpired:
                raise ValueError(f"the copy of {r['agent']} did not answer in 15 minutes") from None
            why = next(reversed((p.stderr or p.stdout).strip().splitlines()), "")
            try:
                if r["tool"] == codex.PROVIDER:
                    said = out.read_text()
                    got = json.loads(said) if schema else said
                else:
                    said = json.loads(p.stdout)
                    got = said.get("structured_output" if schema else "result")
                    why = str(said.get("result") or why)
                    seen.update(turns=said.get("num_turns"),
                                tokens=(said.get("usage") or {}).get("output_tokens"))
                    if said.get("is_error"):
                        got = None
            except (OSError, ValueError, AttributeError):
                got = None
    if p.returncode or not got:
        raise ValueError(f"the copy of {r['agent']} could not answer: "
                         f"{dispatcher.flat(why, 200) or 'it said nothing'}")
    return got


def _fresh_says(b: "Broker", r: dict, step: str, system: str, body: str, schema: dict) -> dict:
    """One answer from an agent that knows nothing else."""
    spec = roles.get_or_fallback(b.roles, newtask.WORKER, b.repo).spec(None)
    if spec.codex_provider:
        spec = models.load(b.repo).resolve(config.setting("dispatch.model", repo=b.repo))
    try:
        with _timed(b, r, step):
            return dispatcher.call(spec, system, body, schema, RUN_TIMEOUT)
    except dispatcher.NoAnswer as e:
        raise dispatcher.NoAnswer(str(e).replace("The dispatcher", "The agent")) from None


def _what_he_saved(b: "Broker", r: dict) -> str:
    ask = r["ask"]
    at = f" The repository was at commit {r['head']} on {_day(r['created_at'])}." if r["head"] else ""
    if ask["kind"] == "selected":
        said = b._say("later.selected", on=ask["on"] or "this conversation", quote=ask["quote"],
                      why=f'He gave this reason: "{ask["why"]}"' if ask["why"]
                      else "He gave no reason.")
    else:
        said = b._say(f"later.{ask['kind']}", words=ask["words"])
    return said + at


def _prose(parts: dict, questions: list = [], deep: str = "##") -> str:
    """A note in full, for an agent to read. In it, "you" is Andrew."""
    return "\n\n".join([
        *(f"{deep} {head}\n\n{parts[k]}" for k, head in PARTS.items() if parts.get(k, "").strip()),
        *(f"{deep} For you to answer\n\n{q['ask']}\n\nAnswer: {q['answer'].strip() or '(none yet)'}"
          for q in questions)])


def _shown(r: dict) -> str:
    return (f"# The note\n\nTitle: {r['title']}\n\n{_prose(r['parts'], r['questions'])}\n\n"
            f"# The brief\n\n{r['brief']}")


def _elsewhere(b: "Broker", besides: str) -> str:
    """What is already in Later, in GitHub issues or being worked on, for judging a suggestion."""
    notes = [f"- {r['title']}" for r in _all(b.db, NEW, KEPT)
             if r["id"] != besides and not _ignored(r)]
    going = [f"- {t['title']}" for t in tasks.load(b.db) if not t["finished"]]
    try:
        p = subprocess.run(["gh", "issue", "list", "--limit", "200", "--json", "title", "--jq",
                            ".[].title"], cwd=str(b.repo), capture_output=True, text=True,
                           timeout=30)
        issues = [f"- {t}" for t in p.stdout.splitlines()]
    except (OSError, subprocess.TimeoutExpired):
        issues = []
    return "\n\n".join(f"{name}:\n" + ("\n".join(x) or "(none)") for name, x in (
        ("In Later", notes), ("Open tasks", going), ("Open issues", issues)))


def _links(note: dict) -> list[dict]:
    return [{"kind": "link", "name": dispatcher.flat(x["what"], 80) or x["url"], "line": x["url"],
             "url": x["url"]} for x in note["links"] if x["url"].startswith(("https://", "http://"))]


def _add(b: "Broker", r: dict, got: dict, brief: str) -> dict:
    """Add what a copy found to a note that Andrew may be editing meanwhile. -> the note now."""
    files = _keep_files(folder(b.repo, r["id"]), r["cwd"], [*got["files"], *_pictures(r["parts"])],
                        frozenset(f.get("was") for f in r["files"]))
    with store.mutation(b.db):
        r = get(b.db, r["id"])
        asked = {q["ask"] for q in r["questions"]}
        room = max(0, QUESTIONS - len(asked))
        r["questions"] = [*r["questions"], *({"ask": q, "answer": ""} for q in
                                             [q for q in got.get("questions", ())
                                              if q not in asked][:room])]
        r.update(brief=brief.strip(), files=_with(r["files"], files, _links(got)),
                 lost=[*r["lost"], *(f for f in files if f["kind"] == "lost")])
        _put(b.db, r)
    return r


def _with(had: list[dict], files: list[dict], links: list[dict]) -> list[dict]:
    """The list of what is saved with a note, with more in it: conversation, files, links, code."""
    urls = {f.get("url") for f in had}
    found = [*had, *(f for f in files if f["kind"] == "file"),
             *(x for x in links if x["url"] not in urls)]
    return sorted(found, key=lambda f: ("conversation", "file", "link", "code").index(f["kind"]))


def _write(b: "Broker", r: dict) -> None:
    """Write what Andrew reads, and show it. A suggestion stays hidden until it is judged."""
    at = folder(b.repo, r["id"])
    a = agentpage.life(b.db, r["agent"], r["agent_at"])
    told = refresh.his_messages(b.db, {"task": None, **a}, b.repo, r["until"])
    (at / SAID).write_text(told)
    got = _copy_says(b, r, "note", "\n\n".join([
        b._say("later.write"), _what_he_saved(b, r), b._say("later.rules"),
        b._say("later.his", said=told[-SAID_MAX:])]), _NOTES)
    notes = got["notes"]
    if r["ask"]["kind"] == "asked" and not got["he_asked"]:
        r["suggested"] = True
        if _open_suggestion(b.db, r["agent"], besides=r["id"]):
            return _drop(b, r, "he did not ask for it, and the agent has a suggestion open")
    if not notes:
        raise ValueError("the copy wrote no note")
    if r["suggested"]:
        notes = notes[:1]
    rows = [r]
    for n in range(1, len(notes)):
        x = {**r, "id": secrets.token_hex(4), "n": n}
        to = folder(b.repo, x["id"])
        _clone(at, to)
        x["files"] = [{**f, "path": str(to / Path(f["path"]).name)} for f in r["files"]]
        if r["head"]:
            _git(str(b.repo), "update-ref", f"{REF}{x['id']}", f"{REF}{r['id']}")
            if (to / "code.txt").exists():
                (to / "code.txt").write_text((to / "code.txt").read_text().replace(r["id"], x["id"]))
        rows.append(x)
    now = store.now()
    for x, note in zip(rows, notes):
        parts = {k: note[k].strip() for k in PARTS}
        x.update(state=WRITING if r["suggested"] else NEW, rest=True, at=now, touched_at=now, tries=0,
                 title=dispatcher.flat(note["title"], 120), parts=parts, written=parts,
                 questions=[{"ask": q, "answer": ""} for q in note["questions"][:QUESTIONS]],
                 rev=r["rev"] + 1)
    with store.mutation(b.db):
        for x in rows:
            _put(b.db, x)
    store.log_event(b.db, kind="later_written", agent=r["agent"], note=r["id"], notes=len(rows),
                    seconds=now - r["created_at"])
    for x in rows[1:]:
        launch(b, x["id"])


def _finish(b: "Broker", r: dict) -> None:
    """Write the brief and keep the files, then add what a fresh agent would still have to ask."""
    nid, hidden = r["id"], r["state"] == WRITING
    opening = f"{_what_he_saved(b, r)}\n\n{b._say('later.brief_rules')}"
    if not r["brief"]:
        got = _copy_says(b, r, "brief", f"{b._say('later.write')}\n\n{opening}\n\n{_shown(r)}",
                         _BRIEF)
        r = _add(b, r, got, got["brief"])
    system, body, schema = b._say("later.check"), _shown(r), _CHECKED
    if hidden:
        system, body, schema = (f"{system} {b._say('later.judge')}",
                                f"{body}\n\n{_elsewhere(b, nid)}", _JUDGED)
    try:
        checked = _fresh_says(b, r, "check", system, body, schema)
    except dispatcher.NoAnswer as e:
        if hidden:
            raise
        store.log_event(b.db, kind="later_not_checked", agent=r["agent"], note=nid, error=str(e))
        checked = {"questions": []}
    if not checked.get("show", True):
        return _drop(b, r, checked["why"])
    if checked["questions"]:
        asks = "\n".join(f"- {q}" for q in checked["questions"])
        try:
            got = _copy_says(b, r, "gaps", f"{b._say('later.fill')}\n\n{opening}\n\n{_shown(r)}\n\n"
                                           f"# It would have to ask\n\n{asks}", _GAPS)
            _add(b, r, got, f"{r['brief']}\n\n## Asked by an agent that had read only this\n\nWhere "
                            f"an answer differs from what is above, the answer is right.\n\n"
                            f"{got['answers']}")
        except ValueError as e:
            store.log_event(b.db, kind="later_gaps_not_filled", agent=r["agent"], note=nid,
                            error=str(e))
            _add(b, r, {"files": [], "links": []}, f"{r['brief']}\n\n## Still open\n\n{asks}")
    with store.mutation(b.db):
        r = get(b.db, nid)
        r.update(rest=False, tries=0, **({"state": NEW, "touched_at": store.now()} if hidden else {}))
        _put(b.db, r)
    store.log_event(b.db, kind="later_finished", agent=r["agent"], note=nid,
                    seconds=store.now() - r["created_at"])


def _drop(b: "Broker", r: dict, why: str) -> None:
    """Forget a suggestion nobody will see. What was copied for it is still where it came from."""
    with store.mutation(b.db):
        b.db.execute("DELETE FROM laters WHERE id=?", (r["id"],))
    tasks._git(b.repo, "update-ref", "-d", f"{REF}{r['id']}")
    shutil.rmtree(folder(b.repo, r["id"]), ignore_errors=True)
    store.log_event(b.db, kind="later_dropped", agent=r["agent"], note=r["id"], title=r["title"],
                    why=why)


def _rewrite(b: "Broker", r: dict) -> None:
    """Change a note the way Andrew said, by its copy or, for his own note, by a fresh agent."""
    say = (f"{b._say('later.change')}\n\nWhat he said:\n{r['busy']}\n\n{b._say('later.rules')}\n\n"
           f"{b._say('later.brief_rules')}")
    now = json.dumps({"title": r["title"], **{k: r["parts"].get(k, "") for k in PARTS},
                      "questions": r["questions"], "brief": r["brief"]}, ensure_ascii=False, indent=1)
    note = _copy_says(b, r, "change", f"{say}\n\n{now}", _CHANGED) if r["session"] else \
        _fresh_says(b, r, "change", say, now, _CHANGED)
    was = {k: r[k] for k in KEPT_BY_UNDO}
    parts = {k: note[k].strip() for k in PARTS}
    known = frozenset(f.get(k) for f in r["files"] for k in ("was", "path"))
    files = _keep_files(folder(b.repo, r["id"]), r["cwd"], [*note["files"], *_pictures(parts)], known)
    r.update(title=dispatcher.flat(note["title"], 120), parts=parts, questions=note["questions"],
             brief=note["brief"].strip(), rev=r["rev"] + 1,
             files=_with(r["files"], files, _links(note)),
             lost=[*r["lost"], *(f for f in files if f["kind"] == "lost")],
             was=was, busy=None, touched_at=store.now(),
             line=_line("changed", "The note was changed.", "", "", undo=True))
    with store.mutation(b.db):
        _put(b.db, r)


# -- the detached half -----------------------------------------------------


@contextlib.contextmanager
def _owned(repo: Path, nid: str) -> Iterator[None]:
    with (folder(repo, nid) / "lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _alive(repo: Path, r: dict) -> bool:
    """Is a process working on this note, or about to?"""
    if store.now() - r["at"] < LAUNCH_WAIT:
        return True
    try:
        with (folder(repo, r["id"]) / "lock").open() as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def launch(b: "Broker", nid: str) -> None:
    newtask.launch(Path(store.main_checkout(b.repo)), ["later-note", "run", nid])


def run(b: "Broker", nid: str) -> None:
    """Do what a note waits for, in order: write it, finish it, change it, start it."""
    with _owned(b.repo, nid):
        for due, do in ((lambda r: r["state"] == WRITING and not r["rest"], _write),
                        (lambda r: r["rest"], _finish),
                        (lambda r: r["busy"], _rewrite),
                        (lambda r: r["state"] == STARTING, _go_on)):
            try:
                r = get(b.db, nid)
            except KeyError:                        # a suggestion that was dropped
                return
            if due(r):
                try:
                    do(b, r)
                except Exception as e:              # noqa: BLE001 - the person reads it
                    _failed(b, get(b.db, nid), str(e))


def _failed(b: "Broker", r: dict, why: str) -> None:
    store.log_event(b.db, kind="later_failed", agent=r["agent"], note=r["id"], error=why)
    why = why.rstrip(".")
    if r["state"] == WRITING and r["suggested"]:
        return _drop(b, r, why)
    if r["state"] == WRITING:
        ask = r["ask"]
        only = f"This is only what was saved, because the note could not be written: {why}."
        his = ask["why"] if ask["kind"] == "selected" else ask["words"]
        parts = {"what": "\n\n".join(filter(None, [ask.get("quote"), only])),
                 "asked": his and f'"{his}"'}
        fields = {"state": NEW, "rev": r["rev"] + 1, "parts": parts, "written": parts}
    elif r["rest"]:
        fields = {"rest": False, "tries": 0,
                  "brief": "\n\n".join(filter(None, [r["brief"], f"This brief was not finished: {why}. "
                                                     "Look in what was saved, and ask the copy."])),
                  "line": _line("failed", "The details for ", r["title"],
                                f" were not all saved: {why}.", undo=False)}
    elif r["busy"]:
        fields = {"busy": None, "unchanged": r["busy"],
                  "line": _line("failed", f"The note was not changed: {why}.", "", "", undo=False)}
    else:
        fields = {"line": _line("failed", "", r["title"], f" was not started: {why}.", undo=False)}
    with store.mutation(b.db):
        r = get(b.db, r["id"])
        if r["state"] == GONE:
            fields.pop("line", None)
        r.update(fields)
        _put(b.db, r)


def tick(b: "Broker") -> None:
    """Take up what a process that died left half done."""
    for r in _all(b.db, WRITING, NEW, KEPT, STARTING):
        if not (r["state"] in (WRITING, STARTING) or r["busy"] or r["rest"]) or _alive(b.repo, r) \
                or get(b.db, r["id"]) != r:
            continue
        if r["tries"] + 1 >= TRIES:
            if r["state"] == STARTING:
                _settle(b, r)
            else:
                _failed(b, r, "it stopped three times before it was finished")
        else:
            with store.mutation(b.db):
                r.update(tries=r["tries"] + 1, at=store.now())
                _put(b.db, r)
            launch(b, r["id"])
    for r in _all(b.db, GONE):
        if (r["line"] or {}).get("did") == "started" and store.now() < r["line"]["until"] + 86400 \
                and newtask.read(b.db, r["request"])["jobs"][0]["state"] == "undone":
            put_back(b.db, r["id"], r["request"])


# -- what Andrew does ------------------------------------------------------


def edit(b: "Broker", nid: str, title: Optional[str], parts: dict, answers: dict,
         text: Optional[str] = None) -> dict:
    """Save what Andrew typed: a title, some `parts` and `answers` by question, or the whole `text`
    that a page from before there were parts still held."""
    if not set(parts) <= set(PARTS) \
            or any(type(v) is not str for v in (*parts.values(), *answers.values())):
        raise ValueError("That is not a part of a note.")
    with store.mutation(b.db):
        r = _free(get(b.db, nid), (NEW, KEPT))
        if text is not None:
            r["parts"], r["questions"] = _split(
                text, "\n\n".join(f"Question for you: {q['ask']}" for q in r["questions"])) \
                if r["agent"] else ({"what": text}, [])
        if title is not None:
            r["title"] = re.sub(r"[\r\n]+", " ", title)
        if (r["line"] or {}).get("did") in ("changed", "failed"):
            r["line"] = None
        r.update(parts={**r["parts"], **parts}, was=None, rev=r["rev"] + 1, touched_at=store.now(),
                 questions=[{**q, "answer": answers.get(q["ask"], q["answer"])} for q in r["questions"]])
        _put(b.db, r)
    return {"rev": r["rev"]}


def keep(b: "Broker", nid: str) -> dict:
    _change(b.db, nid, (NEW,), state=KEPT, suggested=False)
    return {}


def change(b: "Broker", nid: str, say: str) -> dict:
    r = get(b.db, nid)
    _change(b.db, nid, (NEW, KEPT), busy=say, at=store.now(), tries=0, line=None, unchanged=None,
            changes=r["changes"] + 1)
    launch(b, nid)
    return {}


def remove(b: "Broker", nid: str) -> dict:
    r = get(b.db, nid)
    _change(b.db, nid, (NEW, KEPT), state=GONE, before=r["state"],
            line=_line("removed", "Removed ", r["title"], ".", undo=True))
    return {}


def issue(b: "Broker", nid: str, text: str) -> dict:
    """File the text Andrew approved as a public issue, and take the note off the list."""
    r = get(b.db, nid)
    if r["state"] != KEPT or r["busy"]:
        raise ValueError("Only a kept note can become an issue.")
    title, _, body = text.strip().partition("\n")
    if not title:
        raise ValueError("The issue is empty.")
    try:
        p = subprocess.run(["gh", "issue", "create", f"--title={title}", "--body-file=-"],
                           cwd=str(store.main_checkout(b.repo)), input=body.strip(),
                           capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        raise ValueError("GitHub did not answer in time. Check the issues before you send it "
                         "again.") from None
    if p.returncode:
        raise ValueError(p.stderr.strip() or f"gh exited {p.returncode}")
    _change(b.db, nid, (KEPT,), state=GONE, before=KEPT, issue=p.stdout.strip(),
            line=_line("filed", "Filed ", r["title"], " on GitHub, and took it off the list.",
                       undo=False))
    return {"url": p.stdout.strip()}


def start(b: "Broker", nid: str, *, talk: bool) -> dict:
    """Start a new task from a kept note, with a fresh agent from main. One whose brief is still being
    written starts when that is done."""
    r = get(b.db, nid)
    if r["rest"]:
        _change(b.db, nid, (KEPT,), state=STARTING, before=KEPT, at=store.now(), tries=0, talk=talk,
                request=None, line=_line("waiting", "Starting ", r["title"],
                                         ", as soon as its details are saved.", undo=False))
        launch(b, nid)
        return {"task": None}
    with _owned(b.repo, nid):
        return _begin_task(b, nid, talk)


def _begin_task(b: "Broker", nid: str, talk: bool) -> dict:
    r = get(b.db, nid)
    n = r["starts"] + 1
    r = _change(b.db, nid, (KEPT, STARTING), state=STARTING, before=KEPT, at=store.now(), starts=n,
                tries=0, request=f"{REQUEST}{nid}-{n}")
    try:
        newtask.Request(b, r["request"]).start(_brief(b, r, talk), later={
            "id": nid, "title": dispatcher.flat(r["title"] or r["parts"].get("what", ""),
                                                dispatcher.TITLE_MAX),
            "role": newtask.RESEARCHER if talk else newtask.WORKER,
            "say": "talk" if talk else "start"})
    finally:
        job = _settle(b, r)
    if job is None or job["state"] not in ("started", "undelivered"):
        raise ValueError(job["lead"] if job else "Nothing was started.")
    return {"task": job["task"] and job["task"]["id"]}


def _go_on(b: "Broker", r: dict) -> None:
    """Start what waited for its brief, or finish a start that was cut off."""
    if r["request"] is None:
        _begin_task(b, r["id"], r["talk"])
        return
    if newtask.describe(b.db, r["request"], ""):
        newtask.Request(b, r["request"]).go_on()
    _settle(b, r)


def _settle(b: "Broker", r: dict) -> Optional[dict]:
    """Take a note whose agent runs off the list, and put any other back. -> the job started."""
    seen = r["request"] and newtask.describe(b.db, r["request"], "")
    job = next(iter(seen["jobs"]), None) if seen else None
    with store.mutation(b.db):
        r = get(b.db, r["id"])
        if r["state"] != STARTING:
            return job
        if job and job["state"] in ("started", "undelivered"):
            r.update(state=GONE, line=_line("started", "Started ", r["title"], " from Later.",
                                            undo=True, until=job["undo_until"]))
        else:
            r.update(state=r["before"])
            if r["line"] and r["line"]["did"] == "waiting":
                r["line"] = None
        _put(b.db, r)
    return job


def put_back(db: sqlite3.Connection, nid: str, rid: str) -> None:
    """Return a note to the list, because the start `rid` was undone."""
    with store.mutation(db):
        r = get(db, nid)
        if r["state"] == GONE and r["request"] == rid:
            r.update(state=r["before"], line=None)
            _put(db, r)


def undo(b: "Broker", nid: str) -> dict:
    """Take back what this note's line says was done."""
    r = get(b.db, nid)
    did = (r["line"] or {}).get("undo")
    if did is None:
        raise ValueError("There is nothing to undo there.")
    out = {"did": did, "text": r["parts"].get("what", "")}
    if did == "changed":
        fields = {**r["was"], "was": None, "rev": r["rev"] + 1}
    elif did == "saved":
        fields = {"state": GONE, "before": KEPT}
    else:
        fields = {"state": r["before"]}
    line = None
    if did == "started":
        request = newtask.Request(b, r["request"])
        request.undo(0)
        said = request.readout()["jobs"][0]["lead"]
        if "worktree was kept" in said:
            line = _line("undone", said, "", "", undo=False)
    with store.mutation(b.db):
        r = get(b.db, nid)
        r.update(fields, line=line)
        _put(b.db, r)
    return out


# -- picking it up ---------------------------------------------------------


def _day(at: int) -> str:
    return datetime.datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M")


def _brief(b: "Broker", r: dict, talk: bool) -> str:
    """Everything a fresh agent is given, in the order it should count."""
    at = folder(b.repo, r["id"])
    who = f"{r['agent']} wrote it from their conversation" if r["agent"] else \
        "he typed it himself"
    out = [f"# {r['title']}",
           f"Andrew saved this for later on {_day(r['created_at'])}, {dispatcher.ago(r['created_at'])}. "
           f"A copy of {who}. " if r["agent"] else
           f"Andrew saved this for later on {_day(r['created_at'])}, {dispatcher.ago(r['created_at'])}, "
           f"and {who}.",
           f"## What to do\n\n{b._say('later.talk_rules' if talk else 'later.start_rules', id=r['id'])}",
           f"## The note\n\nThis is Andrew's, and \"you\" in it is him. It wins over everything below "
           f"it.\n\nTitle: {r['title']}\n\n{_prose(r['parts'], r['questions'], '###')}"]
    if r["written"] is not None and any(v != r["parts"].get(k, "") for k, v in r["written"].items()):
        out.append("## The note before Andrew edited it\n\nOnly to show you what he changed. What he "
                   f"took out or replaced no longer holds, in the brief as well.\n\n{_prose(r['written'], deep='###')}")
    if r["head"]:
        main = stages.default_branch(b.repo)
        since = tasks._git(b.repo, "rev-list", "--count", f"{r['head']}..origin/{main}")
        out.append(
            "## What may have changed since\n\nThe code was at commit "
            f"{r['head']} when this was saved."
            + (f" origin/{main} has {since.strip()} commits since. `git log --oneline "
               f"{r['head'][:12]}..origin/{main}` lists them." if since else ""))
    if r["brief"]:
        by = f"the copy of {r['agent']}" if r["agent"] else "an agent he had change his note"
        out.append(f"## The brief\n\nWritten on {_day(r['created_at'])} by {by}, "
                   f"so it is only as true as that day.\n\n{r['brief']}")
    saved = []
    for f in r["files"]:
        if f["kind"] == "conversation":
            saved.append(f"- The conversation it comes from: {f['path']}. It can be very long, so "
                         f"search it, or ask a copy of {r['agent']} that remembers it: `sb later "
                         f"--ask {r['id']} \"<question>\"`. Give that command up to 10 minutes.")
            if (at / "conversation-files").is_dir():
                saved.append(f"- Long outputs and helpers from that conversation: "
                             f"{at / 'conversation-files'}")
        elif f["kind"] == "code":
            saved.append(f"- {r['agent']}'s code, with what it had not committed: "
                         f"`git show {REF}{r['id']}`. {f['path']} lists it.")
        elif f["kind"] == "link":
            saved.append(f"- {f['name']}: {f['url']}")
        else:
            saved.append(f"- {f['name']}, which was at {f['was']}: {f['path']}")
    if (at / SAID).exists():
        saved.append(f"- Everything Andrew told {r['agent']}: {at / SAID}")
    saved += [f"- Not saved: {f['was']}, because {f['line']}" for f in r["lost"]]
    if task := r["task"] or r["seen"]:
        row = b.db.execute("SELECT title FROM tasks WHERE id=?", (task,)).fetchone()
        name = f" \"{row['title']}\"" if row and row["title"] else ""
        saved.append(f"- The task it came from: {task}{name}. `sb task show {task}` shows it."
                     if r["task"] else f"- He had the task {task}{name} open when he typed it, "
                                       "which may mean nothing.")
    if saved:
        out.append("## Saved with it\n\n" + "\n".join(saved))
    return "\n\n".join(out) + "\n"


def ask(b: "Broker", nid: str, question: str) -> str:
    """What a copy of the agent this note is from answers to a fresh one."""
    r = get(b.db, nid)
    return _copy_says(b, r, "ask", b._say("later.ask", agent=r["agent"], at=_day(r["created_at"]),
                                   title=r["title"], question=question))
