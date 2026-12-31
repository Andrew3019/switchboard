"""Refresh context: empty an agent's conversation and restart it from a handoff.

The agent writes the handoff, Andrew picks what goes on line by line, and then `/clear` runs in
the agent's own pane and the approved file is its first message. `store.refreshes` holds one
record per agent, and everything sent to the agent is held while its state is in
`store.REFRESH_OPEN` (`Broker.held`). Work that outlives a request runs in a detached
`sb refresh run`, one at a time for each agent.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Optional

from . import (agentpage, codex, config, conversation, newtask, output, sidechat, stages, store,
               tasks, validate)
from .herdr import BLOCKED, WORKING, HerdrError
from .store import REVIEW, SWAPPING, UNCONFIRMED, WAITING, WRITING

if TYPE_CHECKING:
    from .broker import Broker

DONE, CANCELLED, FAILED = "done", "cancelled", "failed"
HUMAN = tasks.HUMAN
FOLDER = "handoffs"
CHILDREN, REWRITTEN = "Children", "Rewritten lines"
SECTIONS = ("Goal", "Where things stand", "Rules from Andrew", "Rules from its parent",
            "What worked and what failed", "Read first", CHILDREN, "Next steps")
FACTS = "From switchboard"
PICKS = ("yes", "change", "no", "close")
MESSAGE_MAX = 1500
MESSAGES_MAX = 40_000
PASTE_LINES = 5
READ_TIMEOUT = 900
CLEAR_WAIT = 20
LAUNCH_WAIT = 30
REPORT_MAX = 300
LINES_MAX = 10
LINE_MAX = 300
ITEM = re.compile(r"- (?:\((h\d+)\) )?(\S.*)")
OWN = re.compile(r"- \(([a-z]+(?::[^)]+)?)\) (\S.*)")
CHILD = re.compile(r"- ([\w-]+): (\S.*)")
PASTED = re.compile(r"(<pasted_content[^>]*>\n?)(.*?)(\n?</pasted_content[^>]*>)|(```[^\n]*\n)(.*?)(\n```)", re.S)
STYLE = re.compile(r"\x1b\[([\d;:]*)m")
GREY = re.compile(r"(?:^|;)(?:2|90|38;2;(\d+);\1;\1|38;5;(?:8|23[2-9]|24\d|25[0-5]))(?:$|;)")
ESCAPE = re.compile(r"\x1b\[[\d;:?]*[A-Za-ln-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


# -- what Andrew and the parent said ---------------------------------------


def _short(text: str) -> str:
    def cut(m: re.Match) -> str:
        first, body, last = m.groups()[:3] if m[1] else m.groups()[3:]
        lines = body.split("\n")
        more = len(lines) - PASTE_LINES
        return m[0] if more <= 0 else \
            f"{first}{chr(10).join(lines[:PASTE_LINES])}\n({more} more lines){last}"
    text = PASTED.sub(cut, text)
    return text if len(text) <= MESSAGE_MAX else \
        f"{text[:MESSAGE_MAX]} (cut: {len(text) - MESSAGE_MAX} more characters)"


def his_messages(db: sqlite3.Connection, a: dict, checkout: Path,
                 until: Optional[float] = None) -> str:
    """Every message Andrew gave this agent and every one from its parent, from all its
    conversations, shortened. None that is later than `until`."""
    mail = conversation.Mail(db, a["name"])
    switched = config.prompt("notify.hands_free", checkout)
    task = " ".join((a["task"] or "").split())
    said, seen = [], set()
    for past in [*store.past_sessions(db, a["name"], a["created_at"]), a]:
        path = agentpage.transcript({**a, **past}, checkout)
        for e in conversation.read(path, mail, since=0)["entries"] if path else ():
            if e["kind"] != "user" or e["text"] == switched \
                    or (until and (e["at"] or 0) > until):
                continue
            who = e["from"] or HUMAN
            if e["from"] is None and task and task in " ".join(e["text"].split()):
                who = a["parent"] or HUMAN
            if who not in (HUMAN, a["parent"]) or (e["at"], e["text"]) in seen:
                continue
            seen.add((e["at"], e["text"]))
            when = datetime.datetime.fromtimestamp(e["at"]).strftime("%Y-%m-%d %H:%M") \
                if e["at"] else "no date"
            said.append(f"## {'Andrew' if who == HUMAN else who}, {when}\n\n{_short(e['text'])}\n")
    return "\n".join(said)


def _standing_rules(db: sqlite3.Connection, a: dict, said: str, checkout: Path) -> str:
    """The rules that still hold in messages too long to read whole, by one run of Claude."""
    env = {k: v for k, v in os.environ.items() if not sidechat._OURS.match(k)}
    env[store.SIDE_CHAT_ENV] = a["name"]
    with tempfile.TemporaryDirectory() as empty:
        try:
            p = subprocess.run(
                ["claude", "-p", *sidechat._launched_with(db, a), "--no-session-persistence",
                 "--tools", "", "--output-format", "text"],
                input=f"{config.prompt('refresh.read', checkout)}\n\n{said}", cwd=empty, env=env,
                capture_output=True, text=True, timeout=READ_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ValueError(f"his messages could not be read: {e}") from None
    if p.returncode or not p.stdout.strip():
        raise ValueError(f"his messages could not be read: "
                         f"{(p.stderr or p.stdout).strip()[-300:] or 'Claude said nothing'}")
    return p.stdout


# -- the handoff the agent writes ------------------------------------------


def parse(text: str) -> list[dict]:
    """The items of a handoff, `{section, text, id?, child?}`. Raises on anything else in it."""
    section, out = None, []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("## "):
            section = line[3:].strip()
            if section not in (*SECTIONS, REWRITTEN):
                raise ValueError(f"line {n}: there is no section \"{section}\". The sections are: "
                                 + ", ".join((*SECTIONS, REWRITTEN)))
            continue
        m = {CHILDREN: CHILD, REWRITTEN: OWN}.get(section, ITEM).fullmatch(line)
        if section is None or m is None:
            form = {CHILDREN: "`- <child>: <text>`", REWRITTEN: "`- (<id>) <text>`"}.get(
                section, "`- <text>`")
            raise ValueError(f"line {n} is not a `## ` heading or a one-line {form} item, and "
                             f"nothing else may be in the file: {line[:80]}")
        out.append({"section": section, "text": validate.line(m[2], f"line {n}"),
                    "id": f"child:{m[1]}" if section == CHILDREN else m[1]})
    ids = [x["id"] for x in out if x["id"]]
    if twice := {i for i in ids if ids.count(i) > 1}:
        raise ValueError(f"used more than once: {', '.join(sorted(twice))}")
    if not out:
        raise ValueError("the handoff is empty")
    return out


def _written(items: list[dict]) -> str:
    """The file as the agent gets it back, with the id of every item."""
    out = []
    for section in (*SECTIONS, REWRITTEN):
        mine = [x for x in items if x["section"] == section]
        if mine:
            out.append(f"## {section}\n" + "\n".join(
                f"- {x['id'][6:]}: {x['text']}" if section == CHILDREN
                else f"- ({x['id']}) {x['text']}" for x in mine) + "\n")
    return "\n".join(out)


def submit(b: "Broker", me: str, path: Path) -> dict:
    """Take the handoff an agent wrote, and show it to Andrew."""
    r = store.refresh_of(b.db, me)
    if r is None or r["state"] not in (WRITING, REVIEW) or r["preparing"]:
        raise ValueError("no refresh of your context is open, so nothing was handed in")
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"{path}: {e}") from None
    items = parse(text)
    children = {c["name"] for c in _children(b.db, me)}
    for x in items:
        if x["section"] == CHILDREN and x["id"][6:] not in children:
            raise ValueError(f"{x['id'][6:]} is not an open child of yours")
    mine = [x for x in items if x["section"] != REWRITTEN and x["id"] not in r["asked"]]
    kept = {x["text"] for x in [*(r["base"] or []), *r["lines"]]}
    if long := [x for x in mine if len(x["text"]) > LINE_MAX and x["text"] not in kept]:
        raise ValueError(f"over {LINE_MAX} characters, so shorten: "
                         + "; ".join(_flat(x["text"], 60) for x in long))
    if (count := sum(x["section"] != CHILDREN for x in mine)) > LINES_MAX:
        raise ValueError(f"{count} lines is too many for Andrew to check. Write at most 5 for one "
                         f"piece of work, and never more than {LINES_MAX}")
    before = {x["id"]: x for x in [*r["removed"], *(r["base"] or []), *r["lines"]]}
    for x in items:
        if x["section"] == REWRITTEN and x["id"] not in {*before, *r["asked"]}:
            raise ValueError(f"{x['id']} is switchboard's own line, and nobody asked you to change it")
        if x["section"] not in (CHILDREN, REWRITTEN) and x["id"] not in before:
            x["id"] = None
    ids, last = {x["id"] for x in items}, r["last_id"]
    wanted = {f"child:{c}" for c in children - set(r["close"])} | {
        i for i in r["asked"] if not i.startswith("child:")}
    if missing := sorted(wanted - ids):
        raise ValueError("still missing: " + ", ".join(missing) + f". A child goes under `## "
                         f"{CHILDREN}`, a line whose id starts with h under its own heading as "
                         f"`- (<id>) <text>`, and any other under `## {REWRITTEN}`")
    for x in items:
        if x["id"] is None:
            last += 1
            x["id"] = f"h{last}"
    got = store.change_refresh(
        b.db, me, (WRITING, REVIEW), state=REVIEW, last_id=last, outdated=False, error=None,
        lines=items, base=r["base"] if r["base"] is not None else items, round=r["round"] + 1,
        closing=r["close"], close={}, at=int(time.time()),
        removed=[x for x in before.values() if x["id"] not in ids and x["section"] != CHILDREN],
        no=[i for i in r["no"] if i not in r["asked"]
            and _text(items, i) in (None, _text(r["base"], i))])
    if got is None:
        raise ValueError("the refresh of your context ended, so nothing was handed in")
    path.write_text(_written(items))
    b._collect_landed(me)
    if got["closing"]:
        launch(b, me)
    return {"items": len(items), "file": str(path)}


def _text(items: Optional[list[dict]], key: str) -> Optional[str]:
    return next((x["text"] for x in items or () if x["id"] == key), None)


# -- the lines switchboard adds --------------------------------------------


def _children(db: sqlite3.Connection, name: str) -> list[dict]:
    return [dict(r) for r in db.execute(
        "SELECT * FROM agents WHERE parent=? ORDER BY created_at, name", (name,))
        if not tasks.pane_closed(r)]


def _flat(text: Optional[str], most: int = 0) -> str:
    text = " ".join((text or "").split())
    return text if not most or len(text) <= most else f"{text[:most]}..."


def _facts(db: sqlite3.Connection, a: dict) -> list[dict]:
    """What the store knows that the new conversation needs, each line with a stable id."""
    name, out = a["name"], []

    def add(key: str, text: str, kind: str = "fact") -> None:
        out.append({"id": key, "kind": kind, "text": text})

    if a["task"]:
        add("task", f"The task you were started with: {_flat(a['task'])}")
    asked = db.execute("SELECT payload FROM events WHERE kind=? AND task_id=? ORDER BY id LIMIT 1",
                       (stages.YOU_ASKED, a["task_id"])).fetchone() if a["task_id"] else None
    if asked:
        add("words", f"Andrew's words for it: {_flat(json.loads(asked['payload'])['text'])}")
    for row in db.execute(
            "SELECT DISTINCT json_extract(payload, '$.preset') AS preset FROM events WHERE "
            "agent=? AND kind='preset_applied' AND created_at>=?", (name, a["created_at"])):
        add(f"preset:{row['preset']}", f"You had loaded the preset {row['preset']}. Load it again "
                                       f"with: sb presets {row['preset']} --apply")
    everyone = [dict(r) for r in db.execute("SELECT * FROM agents")]
    for c in _children(db, name):
        report = db.execute("SELECT payload FROM events WHERE agent=? AND kind='done' AND "
                            "created_at>=? ORDER BY id DESC LIMIT 1",
                            (c["name"], c["created_at"])).fetchone()
        under = agentpage.under(everyone, c["name"])
        doing = "is working" if c["turn"] == store.TURN_WORKING else (
            "reported done" if c["state"] == "done" else "is idle")
        add(f"child:{c['name']}", " ".join(filter(None, [
            f"{c['name']}: {_flat(c['about']) or 'no description'}.", f"It {doing}.",
            report and f"Last report: {_flat(tasks.report_text(report['payload']), REPORT_MAX)}",
            under and f"Helpers under it: {', '.join(under)}."])), "child")
    for q in store.open_questions(db, asker=name):
        add(f"question:{q['id']}", f"You asked {_who(q['target'])} question {q['id']}, still open: "
                                   f"{_flat(q['body'])}", "question")
    for q in store.open_questions(db, target=name):
        add(f"question:{q['id']}", f"{q['asker']} asked you question {q['id']}. Answer it with: "
                                   f"sb answer {q['id']} \"...\". {_flat(q['body'])}", "question")
    if waiting := mail_from(db, name):
        add("mail", f"Unread mail waits for you from {waiting}. It arrives after Andrew replies.")
    for p in db.execute("SELECT * FROM task_prs WHERE task_id=? AND state='open' AND ignored=0 "
                        "AND (linked_by=? OR ?) ORDER BY number",
                        (a["task_id"], name, a["parent"] is None)):
        add(f"pr:{p['number']}", f"Pull request {p['number']}, {_flat(p['title'])}, on the branch "
                                 f"{p['branch']}. Stage: {p['stage'] or 'none'}. {p['url']}")
    return out


def _who(name: str) -> str:
    return "Andrew" if name == HUMAN else name


def mail_from(db: sqlite3.Connection, name: str) -> str:
    """Who has sent this agent something it has not read, as words."""
    return ", ".join(_who(r["from_agent"]) for r in db.execute(
        "SELECT from_agent FROM messages WHERE to_agent=? AND read_at IS NULL "
        "GROUP BY from_agent ORDER BY MIN(id)", (name,)))


# -- what the page shows ---------------------------------------------------


def _lines(db: sqlite3.Connection, a: dict, r: dict) -> list[dict]:
    """Every line of the handoff as it stands, with what Andrew can do with it."""
    asked, base = r["asked"], r["base"] or []
    known = {x["id"] for x in base}
    said = {x["id"]: x["text"] for x in r["lines"]}

    def line(key: str, section: str, text: str, own: str, kind: str) -> dict:
        was = asked[key]["was"] if key in asked else _text(base, key)
        mark = None
        if key in asked or (key in known and was != own):
            mark = "changed"
        elif key in said and key not in known:
            mark = "new"
        refused = r["refused"].get(key[6:]) if kind == "child" else None
        return {"id": key, "section": section, "text": text, "own": own, "kind": kind,
                "mark": mark,
                "was": was if mark == "changed" else None,
                "asked": asked.get(key, {}).get("text"), "refused": refused,
                "pick": None if refused else "no" if key in r["no"] else "yes"}

    facts = _facts(db, a)
    out = []
    for section in SECTIONS:
        if section == CHILDREN:
            out += [line(f["id"], section, " ".join(filter(None, [f["text"], said.get(f["id"])])),
                         said.get(f["id"], ""), "child") for f in facts if f["kind"] == "child"]
        else:
            out += [line(x["id"], section, x["text"], x["text"], "item")
                    for x in r["lines"] if x["section"] == section]
    out += [line(f["id"], FACTS, said.get(f["id"], f["text"]), said.get(f["id"], f["text"]),
                 f["kind"]) for f in facts if f["kind"] != "child"]
    return out


def blockers(a: dict, r: dict) -> list[str]:
    """What the store knows that keeps Start off."""
    out = []
    if r["closing"]:
        out.append(f"{', '.join(r['closing'])} is still being closed.")
    if a["turn"] == store.TURN_WORKING:
        out.append("The agent is still working.")
    if a["background"] is None:
        out.append("It has not said yet whether anything runs in the background. It says so when "
                   "its next turn ends.")
    out += [f"Still running in the background: {t}" for t in json.loads(a["background"] or "[]")]
    out += [f"It has a scheduled wake: {_flat(w, 80)}" for w in json.loads(a["wakes"] or "[]")]
    return out


def stopped(a: dict, r: dict, store_dir: Path) -> bool:
    """Does this refresh wait for something that is no longer going on?"""
    if r["preparing"] or (r["state"] == REVIEW and r["closing"]):
        return not _alive(store_dir, a["name"], r)
    return store.refresh_stopped(a, r)


def view(db: sqlite3.Connection, a: dict, store_dir: Path) -> Optional[dict]:
    """The refresh of this agent as its page shows it, or None when there is nothing to show."""
    r = store.refresh_of(db, a["name"])
    if r is None or r["state"] not in (*store.REFRESH_OPEN, FAILED):
        return None
    alive = _alive(store_dir, a["name"], r)
    state = UNCONFIRMED if r["state"] == SWAPPING and not alive else r["state"]
    cleared = bool(r["cleared"] or (state == UNCONFIRMED and _cleared(r)))
    lines = _lines(db, a, r) if state == REVIEW else []
    return {
        "state": state, "error": r["error"], "round": r["round"], "outdated": r["outdated"],
        "preparing": r["preparing"] and alive,
        "stopped": stopped(a, r, store_dir),
        "lines": lines, "closing": list(r["closing"]),
        "removed": [{"text": x["text"], "pick": "no" if x["id"] in r["no"] else "yes"}
                    for x in r["removed"]] if state == REVIEW else [],
        "blockers": blockers(a, r) if state == REVIEW else [],
        "cleared": cleared, "resume": f"/resume {r['old']}" if r["old"] else None}


# -- the detached half -----------------------------------------------------


def _lock_path(store_dir: Path, name: str) -> Path:
    return store_dir / "refresh" / f"{name}.lock"


@contextlib.contextmanager
def _owned(store_dir: Path, name: str) -> Iterator[None]:
    """Hold this agent's lock, so that one process at a time works on its refresh."""
    path = _lock_path(store_dir, name)
    path.parent.mkdir(exist_ok=True)
    with path.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _alive(store_dir: Path, name: str, r: dict) -> bool:
    """Is a process working on this refresh, or about to?"""
    if time.time() - r["at"] < LAUNCH_WAIT:
        return True
    try:
        with _lock_path(store_dir, name).open() as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def launch(b: "Broker", name: str) -> None:
    newtask.launch(Path(store.main_checkout(b.repo)), ["refresh", "run", name])


def run(b: "Broker", name: str) -> None:
    """Do whatever this agent's refresh is waiting for switchboard to do."""
    with _owned(store.store_dir(b.repo), name):
        r = store.refresh_of(b.db, name)
        if r is None:
            return
        if r["state"] == WRITING and r["preparing"]:
            _prepare(b, name)
        elif r["state"] == REVIEW and r["closing"]:
            _close_children(b, name, r["closing"])
        elif r["state"] == SWAPPING:
            _swap(b, name, r)


def _folder(b: "Broker", name: str) -> Path:
    path = Path(store.main_checkout(b.repo)) / ".switchboard" / FOLDER / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _tell(b: "Broker", name: str, text: str) -> None:
    b.h.prompt(name, f"{_tag()} {text}")


def _tag() -> str:
    return f"[sb: from {tasks.BY_SB}]"


def _prepare(b: "Broker", name: str) -> None:
    folder, a = _folder(b, name), dict(store.get_agent(b.db, name))
    messages, handoff = folder / "his-messages.md", folder / "handoff.md"
    try:
        said = his_messages(b.db, a, b.repo)
        if len(said) > MESSAGES_MAX:
            said = _standing_rules(b.db, a, said, b.repo)
        messages.write_text(said)
        handoff.unlink(missing_ok=True)
        text = config.prompt("refresh.start", b.repo, messages=str(messages), handoff=str(handoff),
                             details=str(folder / "details.md"), lines=LINES_MAX, length=LINE_MAX,
                             sections=", ".join(f"`## {s}`" for s in SECTIONS))
        if store.change_refresh(b.db, name, (WRITING,), preparing=False, said=text,
                                at=int(time.time())):
            _tell(b, name, text)
    except (ValueError, OSError, HerdrError) as e:
        store.change_refresh(b.db, name, (WRITING,), state=FAILED, preparing=False, error=str(e))


def _close_children(b: "Broker", name: str, closing: dict) -> None:
    """Close the children Andrew picked, through the Close button, if they are as he saw them."""
    from . import web
    git_dir = store.repo_root(b.repo)
    repo = web.Repo("", git_dir, Path(store.main_checkout(b.repo)))
    cache = web.Cache(web.Discovery([git_dir]))
    refused = {}
    for child, saw in closing.items():
        if store.refresh_of(b.db, name)["state"] != REVIEW:
            return
        says = {f["id"]: f["text"] for f in _facts(b.db, dict(store.get_agent(b.db, name)))}
        if f"child:{child}" not in says:
            continue
        if says[f"child:{child}"] != saw["says"]:
            refused[child] = "It did something since you picked this. Look again, then pick."
            continue
        shown = saw["shown"]
        try:
            r = web.changed(web.close_agent_preview(repo, cache, child), shown, web.CLOSE_KEYS) \
                or web.close_agent(repo, child, shown["force"])
        except (HerdrError, OSError) as e:
            r = {"ok": False, "error": str(e)}
        if not r["ok"]:
            refused[child] = r["error"]
    store.change_refresh(b.db, name, (REVIEW,), closing={}, refused=refused)


def _derived(folder: Path, old: str) -> set[str]:
    """The conversations in this folder that `/clear` started from `old`."""
    found = set()
    for path in folder.glob("*.jsonl"):
        with path.open("rb") as f:
            for raw in f.readlines(64 * 1024):
                if b'"derived-from"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if rec.get("type") == "derived-from" and any(
                        s.get("id") == old and s.get("via") == "clear"
                        for s in rec.get("sessions") or ()):
                    found.add(path.stem)
    return found


def _cleared(r: dict) -> Optional[str]:
    """The conversation the `/clear` of this refresh started, once it is there."""
    if not r["old"]:
        return None
    new = _derived(Path(r["folder"]), r["old"]) - set(r["before"])
    return new.pop() if len(new) == 1 else None


def unsent(screen: str) -> Optional[str]:
    """What is typed in Claude Code's message box and not sent, from its screen with colours.

    None when there is no box on the screen. Grey text is a suggestion, which nobody typed.
    """
    lines = ESCAPE.sub("", screen).splitlines()
    at = next((i for i in reversed(range(len(lines)))
               if STYLE.sub("", lines[i]).startswith("❯")), None)
    if at is None:
        return None
    typed, grey = [], False
    for i, line in enumerate(lines[at:]):
        if i and STYLE.sub("", line).startswith("─"):
            break
        for n, part in enumerate(STYLE.split(line)):
            if n % 2:
                part = part.replace(":", ";")
                grey = bool(GREY.search(part)) or (grey and part not in ("", "0", "22", "39"))
            elif not grey:
                typed.append(part)
    return "".join(typed).replace("❯", "", 1).replace("\xa0", " ").strip()


def _pane_blocker(b: "Broker", a: dict) -> Optional[str]:
    """What only the agent's terminal can say that keeps Start off."""
    now = b.h.get_agent(a["name"])
    if now is None:
        return "Its terminal is not there."
    if now.state == WORKING:
        return "The agent is still working."
    if now.state == BLOCKED:
        return "It waits at a menu in its terminal. Answer that first."
    typed = unsent(b.h.read_pane(a["pane_id"], source="visible", ansi=True))
    if typed is None:
        return "Its message box is not on its screen. Look at its terminal."
    if typed:
        return f"There is unsent text in its terminal: \"{_flat(typed, 80)}\". Send it or delete it."
    return None


def _membership(lines: list[dict]) -> set[str]:
    return {x["id"] for x in lines if x["kind"] in ("child", "question")}


def _approved(name: str, lines: list[dict], no: list[str]) -> str:
    out = [f"# Handoff for {name}\n\nAndrew checked every line of this.\n"]
    for section in (FACTS, *SECTIONS):
        mine = [x["text"] for x in lines if x["section"] == section and x["id"] not in no]
        if mine:
            out.append(f"## {section}\n\n" + "\n".join(f"- {t}" for t in mine) + "\n")
    return "\n".join(out)


def _swap(b: "Broker", name: str, r: dict) -> None:
    if not r["cleared"]:
        try:
            r = _clear(b, name, r)
        except (HerdrError, OSError) as e:
            sent = store.refresh_of(b.db, name)["old"]
            r = store.change_refresh(b.db, name, (SWAPPING,), error=str(e),
                                     state=UNCONFIRMED if sent else REVIEW)
        if r is None or r["state"] != SWAPPING:
            return
    _begin(b, name, r)


def _clear(b: "Broker", name: str, r: dict) -> Optional[dict]:
    """Write the approved file and empty the conversation. -> the record as it is after that."""
    a = dict(store.get_agent(b.db, name))

    def back(why: str) -> Optional[dict]:
        return store.change_refresh(b.db, name, (SWAPPING,), state=REVIEW, error=why)

    lines = _lines(b.db, a, r)
    if r["round"] != r["go"]:
        return back("The handoff changed while you started. Read it again.")
    if _membership(lines) != set(r["members"]):
        return back("A child or a question was added or removed. Look at the lines again.")
    if why := next(iter(blockers(a, r)), None) or _pane_blocker(b, a):
        return back(why)
    old = a["session_id"]
    folder = agentpage.transcript(a, b.repo).parent
    stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    approved = _folder(b, name) / f"{stamp}.md"
    approved.write_text(_approved(name, lines, r["no"]))
    b.release_rings(name)
    r = store.change_refresh(b.db, name, (SWAPPING,), old=old, folder=str(folder),
                             before=sorted(_derived(folder, old)), approved=str(approved))
    if r is None:
        return None
    store.leave_session(b.db, store.get_agent(b.db, name))
    try:
        b.h.prompt(name, "/clear")
    except HerdrError as e:
        if e.code != "timeout":
            store.return_to_session(b.db, old)
            return store.change_refresh(b.db, name, (SWAPPING,), state=REVIEW, old=None,
                                        error=f"/clear could not be sent: {e.message}")
    late = time.time() + CLEAR_WAIT
    while (new := _cleared(r)) is None and time.time() < late:
        time.sleep(0.2)
    if new is None:
        return store.change_refresh(b.db, name, (SWAPPING,), state=UNCONFIRMED,
                                    error="There is no sign that /clear took.")
    return _emptied(b, name, new)


def _emptied(b: "Broker", name: str, new: str, **fields: Any) -> Optional[dict]:
    """The clear is confirmed: forget what only the old conversation had been told."""
    b.db.execute("DELETE FROM guidance WHERE agent=?", (name,))
    b.db.commit()
    store.clear_wait(b.db, name)
    return store.change_refresh(b.db, name, (SWAPPING, UNCONFIRMED), cleared=new, error=None,
                                **fields)


def _begin(b: "Broker", name: str, r: dict) -> None:
    """Give the emptied conversation its first message, and prove that it arrived."""
    path = Path(r["folder"]) / f"{r['cleared']}.jsonl"
    text = r["first"]
    if text is None:
        waiting = mail_from(b.db, name)
        text = f"{_tag()} " + config.prompt(
            "refresh.first", b.repo, file=r["approved"],
            mail=f"Mail waits for you from {waiting}, and arrives after that. " if waiting else "")
        r = store.change_refresh(b.db, name, (SWAPPING,), first=text, sent_at=int(time.time()))
        if r is None:
            return

    def arrived(since: float) -> bool:
        return output.submitted_since(path, text, since=since)

    if not arrived(r["sent_at"]):
        try:
            b.h.deliver(name, text, proof=arrived)
        except HerdrError as e:
            store.change_refresh(b.db, name, (SWAPPING,), state=UNCONFIRMED,
                                 error=f"The first message was not confirmed: {e.message}")
            return
    _finish(b, name, r)


def _finish(b: "Broker", name: str, r: dict) -> None:
    a = store.get_agent(b.db, name)
    if a["session_id"] == r["old"]:
        store.move_session(b.db, name, r["cleared"])
    b._report_session(name, a["pane_id"], r["cleared"])
    b.db.execute("UPDATE agents SET state=?, ended_at=NULL WHERE name=?",
                 (store.TURN_WORKING, name))
    b.db.commit()
    if store.get_agent(b.db, name)["your_turn"] is None:
        store.set_your_turn(b.db, name, "It has a fresh context and is reading its handoff.")
    store.change_refresh(b.db, name, (SWAPPING,), state=WAITING, error=None)
    store.log_event(b.db, kind="context_refreshed", agent=name, old=r["old"], new=r["cleared"],
                    file=r["approved"])


# -- what Andrew does ------------------------------------------------------


def start(b: "Broker", name: str) -> None:
    """Ask this agent to write its handoff."""
    a = _open_agent(b, name)
    if codex.is_codex_agent(name, b.repo):
        raise ValueError(f"{name} runs on Codex, and only Claude Code agents can be refreshed")
    if agentpage.transcript(a, b.repo) is None:
        raise ValueError(f"{name} has no saved conversation yet")
    if not store.begin_refresh(b.db, name, {
            "state": WRITING, "at": int(time.time()), "preparing": True, "said": None, "round": 0,
            "last_id": 0, "lines": [], "base": None, "asked": {}, "close": {}, "closing": {},
            "refused": {}, "removed": [], "no": [], "members": [], "go": 0, "outdated": False, "error": None, "old": None,
            "folder": None, "before": [], "cleared": None, "approved": None, "first": None,
            "sent_at": 0}):
        raise ValueError(f"{name}'s context is already being refreshed")
    launch(b, name)


def _open_agent(b: "Broker", name: str) -> dict:
    a = store.get_agent(b.db, name)
    if a is None:
        raise KeyError(f"no such agent: {name}")
    if a["pane_id"] is None:
        raise ValueError(f"{name} is closed")
    return dict(a)


def _in(b: "Broker", name: str, *states: str) -> dict:
    r = store.refresh_of(b.db, name)
    if r is None or r["state"] not in states:
        raise ValueError(f"that does not fit where the refresh of {name} is now")
    return r


def _picked(b: "Broker", a: dict, r: dict, round_: Any, picks: Any) -> list[dict]:
    """The lines with Andrew's picks on them. Raises when they are not the lines he saw."""
    lines = _lines(b.db, a, r)
    if round_ != r["round"] or r["closing"]:
        raise ValueError("The handoff changed since you opened it. Read it again.")
    if not isinstance(picks, dict) or _membership(lines) != {
            i for i in picks if i.startswith(("child:", "question:"))}:
        raise ValueError("A child or a question was added or removed. Look at the lines again.")
    for x in lines:
        p = picks.get(x["id"]) or {}
        pick = p.get("pick", x["pick"])
        if pick not in PICKS or (pick == "close" and x["kind"] != "child") \
                or (pick == "no" and x["kind"] == "question"):
            raise ValueError(f"Pick again for: {_flat(x['text'], 80)}")
        x.update(pick=pick, to=_flat(p.get("text")), shown=p.get("shown"))
        if pick == "change" and not x["to"]:
            raise ValueError(f"Type what it should say instead: {_flat(x['text'], 80)}")
        if pick == "close" and not isinstance(x["shown"], dict):
            raise ValueError(f"Look at what goes with {x['id'][6:]} first.")
    return lines


def send(b: "Broker", name: str, round_: Any, picks: Any) -> None:
    """Give the agent the lines to rewrite and the children that will close."""
    a, r = _open_agent(b, name), _in(b, name, REVIEW)
    lines = _picked(b, a, r, round_, picks)
    change = [x for x in lines if x["pick"] == "change"]
    says = {f["id"]: f["text"] for f in _facts(b.db, a)}
    close = {x["id"][6:]: {"shown": x["shown"], "says": says[x["id"]]}
             for x in lines if x["pick"] == "close"}
    if not change and not close:
        raise ValueError("There is nothing to send. Start fresh instead.")
    folder = _folder(b, name)
    asked = {x["id"]: {"text": x["to"], "was": x["own"]} for x in change}
    out = [f"## {x['id']}\n\nThe line: {x['text']}\n\nWhat Andrew wrote instead: {x['to']}\n"
           for x in change]
    out += [f"## child:{c}\n\nThis child will be closed after you hand in.\n" for c in close]
    (folder / "changes.md").write_text("\n".join(out))
    text = config.prompt("refresh.change", b.repo, changes=str(folder / "changes.md"),
                         handoff=str(folder / "handoff.md"), rewritten=REWRITTEN,
                         children=CHILDREN)
    _ask(b, name, text, asked=asked, close=close, refused={},
         no=[x["id"] for x in lines if x["pick"] == "no"])


def _ask(b: "Broker", name: str, text: str, **fields: Any) -> None:
    r = store.refresh_of(b.db, name)
    if store.change_refresh(b.db, name, (REVIEW,), state=WRITING, said=text, base=r["lines"],
                            at=int(time.time()), error=None, outdated=False, **fields) is None:
        raise ValueError("the refresh ended")
    _tell(b, name, text)


def again(b: "Broker", name: str) -> None:
    """Repeat what was asked to an agent that stopped, take up closing children again, or ask for
    an update of a handoff that is out of date."""
    a, r = _open_agent(b, name), _in(b, name, WRITING, REVIEW)
    if r["closing"]:
        if _alive(store.store_dir(b.repo), name, r):
            raise ValueError(f"{', '.join(r['closing'])} is still being closed")
        store.change_refresh(b.db, name, (REVIEW,), at=int(time.time()))
        launch(b, name)
        return
    if r["state"] == REVIEW:
        _ask(b, name, config.prompt("refresh.update", b.repo,
                                    handoff=str(_folder(b, name) / "handoff.md")),
             asked={}, close={})
        return
    if a["turn"] == store.TURN_WORKING:
        raise ValueError(f"{name} is still working on it")
    store.change_refresh(b.db, name, (WRITING,), at=int(time.time()), error=None)
    if r["preparing"]:
        launch(b, name)
    else:
        _tell(b, name, r["said"])


def fresh(b: "Broker", name: str, round_: Any, picks: Any) -> None:
    """Empty the conversation and start it from the lines Andrew approved."""
    a, r = _open_agent(b, name), _in(b, name, REVIEW)
    lines = _picked(b, a, r, round_, picks)
    if any(x["pick"] in ("change", "close") for x in lines):
        raise ValueError("Send your changes to the agent first.")
    if why := next(iter(blockers(a, r)), None) or _pane_blocker(b, a):
        raise ValueError(why)
    if store.change_refresh(b.db, name, (REVIEW,), state=SWAPPING, at=int(time.time()), error=None,
                            no=[x["id"] for x in lines if x["pick"] == "no"],
                            members=sorted(_membership(lines)), go=round_) is None:
        raise ValueError("the refresh ended")
    launch(b, name)


def _stuck(b: "Broker", name: str) -> dict:
    r = _in(b, name, UNCONFIRMED, SWAPPING)
    if r["state"] == SWAPPING and _alive(store.store_dir(b.repo), name, r):
        raise ValueError(f"{name} is still being started fresh")
    return r


def check(b: "Broker", name: str) -> None:
    """Look again whether an unconfirmed `/clear` took."""
    r = _stuck(b, name)
    if r["cleared"]:
        return
    if new := _cleared(r):
        _emptied(b, name, new, state=UNCONFIRMED)
        return
    raise ValueError("There is still no sign that /clear took.")


def resend(b: "Broker", name: str) -> None:
    """Send the first message again to a conversation that is known to be empty."""
    check(b, name)
    store.change_refresh(b.db, name, (UNCONFIRMED, SWAPPING), state=SWAPPING, at=int(time.time()),
                         error=None)
    launch(b, name)


def cancel(b: "Broker", name: str) -> None:
    """End the refresh, and let everything held for the agent go."""
    r = _in(b, name, WRITING, REVIEW, UNCONFIRMED, SWAPPING)
    if r["state"] in (UNCONFIRMED, SWAPPING):
        _stuck(b, name)
    new = r["cleared"] or _cleared(r)
    if new:
        _tell(b, name, config.prompt("refresh.cancelled_empty", b.repo, file=r["approved"]))
    if store.change_refresh(b.db, name, (r["state"],), state=CANCELLED) is None:
        raise ValueError(f"the refresh of {name} moved on. Look at it again")
    if new:
        store.move_session(b.db, name, new)
    else:
        if r["old"] and store.get_agent(b.db, name)["session_id"] == r["old"]:
            store.return_to_session(b.db, r["old"])
        if not r["preparing"]:
            _tell(b, name, config.prompt("refresh.cancelled", b.repo))
    b.flush_pending(refresh=True)
