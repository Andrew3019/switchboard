"""The one comment on a pull request: the agent's summary, then the pull request's timeline.

`sb` writes only between its two markers. Everything outside them is the agent's summary as
Andrew may have edited it, so it is read from GitHub before every write and left alone.
"""

from __future__ import annotations

import contextlib
import fcntl
import html
import re
import sqlite3
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import stages, store, tasks

START, END = "<!-- sb:timeline -->", "<!-- /sb:timeline -->"
HEADINGS = ("What you need to do", "What changed", "Verified and reviewed")
STUB = "The agent has not written its summary yet."
MAX_COMMENT = 65000             # GitHub refuses a comment over 65,536 characters
WIDTH, BAR = 90, 16             # `<pre>` does not wrap, and the longest bar is this many blocks
RAIL = "┃    "
CREATED = "Task created"
_LINK = re.compile(r"(https?://\S*[^\s.,;:!?)\]}>'\"`*])|\bpull request (\d+)|"
                   r"\bcommit ([0-9a-f]{7,40})\b", re.I)
_PART = re.compile(rf"^{re.escape(START)}$.*?^{re.escape(END)}", re.M | re.S)
_STARTS = re.compile(rf"^{re.escape(START)}$", re.M)
_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*#*$", re.M)


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def _same(text: str) -> str:
    """GitHub stores an edit made in the browser with other line endings."""
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def split(text: str) -> tuple[str, str]:
    """What stands before and after the timeline."""
    text = _same(text)
    found = _PART.search(text)
    return (text[:found.start()].strip(), text[found.end():].strip()) if found else (text, "")


def headings(text: str) -> list[str]:
    return [h.lower() for h in _HEADING.findall(_same(text))]


def _safe(text: str) -> str:
    """Text an agent wrote, with nothing in it that is HTML or would notify a person."""
    return html.escape(text).replace("@", "@\u200b")


def _linked(text: str, pr: sqlite3.Row, ours: bool) -> str:
    """One line as HTML. `ours` is a line `sb` worded, where a pull request and a commit link."""
    out, end = [], 0
    for found in _LINK.finditer(text):
        web, number, sha = found.groups()
        if web:
            to = web
        elif ours and sha:
            to = f"{pr['url'].rsplit('/pull/', 1)[0]}/commit/{sha}"
        elif ours and int(number) == pr["number"]:
            to = pr["url"]
        else:
            continue
        start = found.start(3) if sha else found.start()
        out += [_safe(text[end:start]),
                f'<a href="{html.escape(to)}">{_safe(text[start:found.end()])}</a>']
        end = found.end()
    return "".join([*out, _safe(text[end:])])


def _wrap(text: str, width: int) -> list[str]:
    return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False) or [""]


def _entry(x: dict, pr: sqlite3.Row) -> list[str]:
    """An entry's lines, without the rail."""
    when = datetime.fromtimestamp(x["at"])
    text, state = " ".join((x["text"] or "").split()), ""
    if x["kind"] == "created":
        text = "" if x["typed"] else text
    elif x["kind"] == "made":
        text = f"Branch {text} created"
    else:
        if x["kind"] == "question":
            text = f"Asked Andrew: {stages.first_sentence(text)}"
            state = "" if x["state"] == "waiting" else x["state"].capitalize()
        elif x["now"] and not text:
            text = f"Moved to {x['stage']}"
        if x["agent"]:
            text = ": ".join(s for s in (x["agent"], text) if s)
        if x["now"] and x["model"]:
            text += f" ({x['model']})"
    stamp = f"{when.day:2} {when:%b %H:%M}  "
    mark = "  ↳ " if x["helper"] else ""
    room = WIDTH - len(RAIL) - len(stamp) - len(mark)
    said = _wrap(f"{text}  {state}" if state else text, room)
    lines = [_linked(line, pr, x["kind"] == "event") for line in said]
    if state:
        lines[-1] = f"{lines[-1].removesuffix(state)}<i>{state}</i>"
    if x["kind"] == stages.UPDATE and x["more"]:
        for line in x["more"].expandtabs(4).splitlines():
            inset = line[:len(line) - len(line.lstrip())]
            lines += [_linked(inset + part, pr, False)
                      for part in _wrap(line.strip(), max(room - len(inset), 20))]
    blank = " " * len(stamp + mark)
    return [((stamp + mark if n == 0 else blank) + line).rstrip()
            for n, line in enumerate(lines)]


def _sections(entries: list[dict]) -> list[tuple[str, list[dict]]]:
    """The entries oldest first, under the status the branch had. A branch that got another
    status within a minute of being made goes under that one, and a branch that had a pull
    request before this one goes under the task."""
    out: list[tuple[str, list[dict]]] = []
    for x in reversed(entries):
        if x["kind"] == "created":
            out.append((CREATED, [x]))
        elif x["now"] or not x.get("earlier") and x["stage"] not in (None, out[-1][0]):
            last = out[-1][1]
            made = out.pop()[1] if [y["kind"] for y in last] == ["made"] \
                and x["at"] - last[0]["at"] < 60 else []
            out.append((x["stage"], [*made, x]))
        else:
            out[-1][1].append(x)
    return out


def _lasted(seconds: int) -> str:
    minutes = round(seconds / 60)
    if not minutes:
        return "<1m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02}m" if hours else f"{minutes}m"


def _stats(sections: list[tuple[str, list[dict]]], pr: sqlite3.Row) -> list[str]:
    """The time from task to merge, and how long each finished status took."""
    out, spent = [], {}
    merged = pr["state"] == "merged"
    began = [(stage, rows[0]["at"]) for stage, rows in sections if stage != CREATED]
    for (stage, at), (_, until) in zip(began, began[1:]):
        spent[stage] = spent.get(stage, 0) + until - at
    for stage in (stages.MERGING, stages.DONE, *([] if merged or not began else [began[-1][0]])):
        spent.pop(stage, None)
    created = sections[0][1][0]["at"]
    if merged and pr["ended_at"] >= created:
        out.append(f"<b>{_safe(_lasted(pr['ended_at'] - created))}</b> from task to merge")
    longest = max(spent.values(), default=0) or 1
    bars = [f"{stage} {'█' * max(1, round(BAR * t / longest))} {_lasted(t)}".replace(" ", "\xa0")
            for stage, t in spent.items()]
    if bars:
        out += [_safe(line.replace("\xa0", " ")) for line in _wrap("   ".join(bars), WIDTH)]
    return out


def _drawn(sections: list[tuple[str, list[list[str]]]]) -> list[str]:
    """Each section's badge and its entries' lines, on the rail."""
    out = []
    for n, (name, rows) in enumerate(sections):
        last = n == len(sections) - 1
        rail = " " * len(RAIL) if last else RAIL
        corner = "┏━" if n == 0 else "┗━" if last else "┣━"
        out += [f"{corner} <kbd><b>{name.upper()}</b></kbd>",
                *((rail + line).rstrip() for lines in rows for line in lines),
                *([] if last else ["┃"])]
    return out


def timeline(entries: list[dict], pr: sqlite3.Row, room: int = MAX_COMMENT) -> str:
    """The part between the markers. The oldest entries go first when it would not fit."""
    sections = _sections(entries)
    top = _stats(sections, pr)
    drawn = [(name, [_entry(x, pr) for x in rows]) for name, rows in sections]
    cut = 0
    while True:
        note = [f"{cut} older entries are left out, because GitHub limits a comment's length."] \
            if cut else []
        head = [line for part in (top, note) if part for line in (*part, "")]
        out = "\n".join([START, "## Timeline", "", "<pre>", *head, *_drawn(drawn), "</pre>", END])
        if len(out) <= room or cut >= len(entries) - 1:
            return out
        drawn[0][1].pop(0)
        cut += 1
        drawn = [x for x in drawn if x[1]]


def compose(before: str, entries: list[dict], pr: sqlite3.Row, after: str = "") -> str:
    part = timeline(entries, pr, MAX_COMMENT - len(before) - len(after))
    return "\n\n".join(x for x in (before, part, after) if x)


# ---------------------------------------------------------------------------
# GitHub
# ---------------------------------------------------------------------------


def _api(url: str) -> tuple[str, str, str]:
    """`(host, "repos/owner/name", number)`."""
    _, _, host, owner, name, _, number = url.split("/")
    return host, f"repos/{owner}/{name}", number


def _find(row: sqlite3.Row, cwd) -> tuple[Optional[dict], Optional[str]]:
    """`(the comment as {id, body} or None, why it could not be told)`."""
    host, repo, _ = _api(row["url"])
    if row["comment_id"]:
        got, error = tasks._gh(["api", "--hostname", host,
                                f"{repo}/issues/comments/{row['comment_id']}"], cwd)
        if got:
            return {"id": got["id"], "body": got["body"]}, None
        if "HTTP 404" not in error:
            return None, error
    got, error = tasks._gh(["pr", "view", row["url"], "--json", "comments"], cwd)
    if error:
        return None, error
    found, error = pick(got["comments"], row["url"])
    return found and {"id": _id(found), "body": found["body"]}, error


def _id(comment: dict) -> int:
    return int(comment["url"].rsplit("-", 1)[1])


def pick(comments: list[dict], url: str,
         saved: Optional[int] = None) -> tuple[Optional[dict], Optional[str]]:
    """Which of a pull request's comments is the one kept here, and why it cannot be told."""
    for c in comments:
        if saved and _id(c) == saved:
            return c, None
    mine = [c for c in comments if c["viewerDidAuthor"]]
    ours = [c for c in mine if _STARTS.search(_same(c["body"]))] or \
        [c for c in mine if headings(c["body"])[:1] == [HEADINGS[0].lower()]]
    if len(ours) > 1:
        return None, (f"{len(ours)} comments on {url} could be the summary, so all were "
                      f"left alone. Delete all but one: " + ", ".join(c["url"] for c in ours))
    return (ours[0] if ours else None), None


@contextlib.contextmanager
def _turn(db: sqlite3.Connection):
    """One `sb` at a time, or two of them would each create a comment."""
    home = Path(db.execute("PRAGMA database_list").fetchone()["file"]).parent
    with open(home / "comment.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------


def write(db: sqlite3.Connection, url: str, text: str, *, me: str, cwd) -> Optional[str]:
    """`sb task comment`: save the agent's summary and post it. -> why it is not up yet."""
    found = tasks.github_url(url)
    row = tasks._pr_row(db, found[0]) if found and found[1] == "pull" else None
    if row is None or row["task_id"] is None:
        raise ValueError(f"{url} is in no task. Link it first: sb task link {url}")
    if not tasks.chooses(db, me):
        mine = tasks.ensure(db, me)
        if row["task_id"] != mine:
            raise ValueError(f"{row['url']} is in another task, so its summary is not yours")
        if row["linked_by"] != me and not stages.is_main(db, me, mine):
            raise ValueError(f"another agent linked {row['url']}, so its summary is that "
                             f"agent's or your task's main agent's to write")
    if row["ours"] == 0:
        raise ValueError(f"somebody else opened {row['url']}, so sb does not comment on it")
    text = split(text)[0]
    if headings(text)[:len(HEADINGS)] != [h.lower() for h in HEADINGS]:
        raise ValueError("the file needs these three headings, in this order: "
                         + ", ".join(f"## {h}" for h in HEADINGS))
    if len(text) > MAX_COMMENT - 5000:
        raise ValueError(f"the file is {len(text)} characters and GitHub allows about 60,000")
    db.execute("UPDATE task_prs SET summary_next=? WHERE url=?", (text, row["url"]))
    db.commit()
    error, theirs = _push(db, row["url"], cwd)
    if theirs is not None:
        raise ValueError(_changed(row["url"], theirs))
    return error


def _changed(url: str, theirs: str) -> str:
    return (f"not posted: the comment on {url} changed on GitHub since sb last wrote your part. "
            f"Put those changes into your file, then run sb task comment again, which will "
            f"replace it. It now says:\n\n{theirs}")


def push(db: sqlite3.Connection, urls, cwd) -> list[str]:
    """Bring these pull requests' comments up to date. -> what could not be done, in words."""
    said = []
    for url in urls:
        try:
            error, theirs = _push(db, url, cwd)
        except Exception as e:                  # noqa: BLE001 — never fails the command
            error, theirs = str(e), None
        if theirs is not None:
            _tell(db, url, theirs)
        if error:
            said.append(f"the comment on {url} is behind and sb will try again: {error}")
    return said


def _tell(db: sqlite3.Connection, url: str, theirs: str) -> None:
    """Mail the refusal to the agent whose summary waited for GitHub, if it is still here."""
    by = tasks._pr_row(db, url)["linked_by"]
    if store.get_agent(db, by) is not None:
        store.put_message(db, from_agent=by, to_agent=by, kind="tell", body=_changed(url, theirs))


def catch_up(db: sqlite3.Connection, cwd) -> list[str]:
    """Post wherever GitHub does not have the newest entry yet."""
    if not stages.ready(db):
        return []
    past = stages.History(db)
    closed = {m["name"] for found in past.agents.values() for m in found if m["closed"]}
    said = []
    for row in list(past.prs.values()):
        if row["ours"] == 0:
            continue
        if stages.wants_summary(row) and row["summary"] is None and row["summary_next"] is None \
                and row["linked_by"] in closed and stages.told(db, row["linked_by"]):
            db.execute("UPDATE task_prs SET summary='' WHERE url=?", (row["url"],))
            db.commit()
            row = tasks._pr_row(db, row["url"])
        if row["ours"] and _due(db, row, past):
            said += push(db, [row["url"]], cwd)
    return said


def _entries(past: stages.History, url: str) -> list[dict]:
    """What may be public: never what Andrew typed, answered or approved."""
    return [x for x in past.pr_tree(url) if not x["private"]]


def _newest(past: stages.History, url: str) -> int:
    return max(x["touched"] for x in _entries(past, url))


def _due(db: sqlite3.Connection, row: sqlite3.Row, past: stages.History) -> bool:
    if row["comment_id"] is None and row["summary"] is None and row["summary_next"] is None \
            and stages.told(db, row["linked_by"]):
        return False                            # the agent is still to write it
    stub = row["summary"] == "" and row["comment_id"] is None
    return bool(row["summary_next"]) or stub or _newest(past, row["url"]) > (row["posted"] or 0)


def _push(db: sqlite3.Connection, url: str, cwd) -> tuple[Optional[str], Optional[str]]:
    """Post one comment. -> (why it failed, the text Andrew changed that refused a new summary)."""
    with _turn(db):
        row, past = tasks._pr_row(db, url), stages.History(db)
        if row is None or row["ours"] != 1 or not _due(db, row, past):
            waits = row is not None and row["ours"] is None and (
                row["summary_next"] or row["summary"] is not None)
            return ("GitHub has not said yet who opened it" if waits else None), None
        found, error = _find(row, cwd)
        if error:
            return error, None
        host, repo, number = _api(url)
        new, entries, newest = row["summary_next"], _entries(past, url), _newest(past, url)
        if found is None:
            summary = new or row["summary"]
            if summary is None:                 # an agent that posts its own: nothing to add to
                _save(db, url, posted=newest)
                return None, None
            got, error = tasks._gh(
                ["api", "--hostname", host, "-X", "POST", f"{repo}/issues/{number}/comments"],
                cwd, {"body": compose(summary or STUB, entries, row)})
            if error:
                return error, None
            _save(db, url, posted=newest, comment_id=got["id"], summary=summary, posting=new)
            return None, None
        body = _same(found["body"])
        if _STARTS.search(body) and not _PART.search(body):
            return (f"its timeline has lost its last line, {END}. Put that line back after the "
                    f"last entry"), None
        before, after = split(body)
        if new:
            known = STUB if row["summary"] == "" else row["summary"]
            if before not in (known, new, STUB):
                _save(db, url, comment_id=found["id"], summary=before, posting=new)
                return None, before
        _, error = tasks._gh(
            ["api", "--hostname", host, "-X", "PATCH",
             f"{repo}/issues/comments/{found['id']}"],
            cwd, {"body": compose(new or before, entries, row, after)})
        if error:
            return error, None
        # `summary` stays as we wrote it, so an edit of Andrew's is still seen as one. Of a
        # comment we did not write we cannot tell, so its first replacement is refused too.
        kept = new or (row["summary"] if row["summary"] is not None and row["comment_id"]
                       else "" if before == STUB else STUB)
        _save(db, url, posted=newest, comment_id=found["id"], summary=kept, posting=new)
        return None, None


def _save(db: sqlite3.Connection, url: str, *, posting: Optional[str] = None, **columns) -> None:
    """Save what GitHub has now. `posting` is the waiting summary this settled, so that one
    written meanwhile still waits."""
    db.execute(f"UPDATE task_prs SET {', '.join(f'{c}=?' for c in columns)}, "
               "summary_next=NULLIF(summary_next, ?) WHERE url=?",
               (*columns.values(), posting, url))
    db.commit()
