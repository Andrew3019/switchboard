"""The one comment on a pull request: the agent's summary, then the pull request's timeline.

`sb` writes only between its two markers. Everything outside them is the agent's summary as
Andrew may have edited it, so it is read from GitHub before every write and left alone.
"""

from __future__ import annotations

import contextlib
import fcntl
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import stages, store, tasks

START, END = "<!-- sb:timeline -->", "<!-- /sb:timeline -->"
HEADINGS = ("What you need to do", "What changed", "Verified and reviewed")
STUB = "The agent has not written its summary yet."
MAX_COMMENT = 65000             # GitHub refuses a comment over 65,536 characters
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
    parts = re.split(r"(`[^`]*`)", text)
    return "".join(p if n % 2 else p.replace("<", "&lt;").replace("@", "@​")
                   for n, p in enumerate(parts))


def _entry(x: dict, inside: bool = False) -> str:
    when = datetime.fromtimestamp(x["at"])
    text = _safe(" ".join((x["text"] or "").split()))
    if x["kind"] == "created":
        typed, title = (" ".join((s or "").split()).lower() for s in (x["more"], x["text"]))
        if title.removesuffix("...") in typed:      # a title made of what Andrew typed
            text = ""
        said = f"**Task created** · {text}" if text else "**Task created**"
    elif x["kind"] == "made":
        said = f"**Branch created** {_safe('`' + x['text'] + '`')}"
    else:
        if x["kind"] == "question":
            asked = _safe(stages.first_sentence(x["text"] or ""))
            ended = "" if x["state"] == "waiting" else f" {x['state'].capitalize()}"
            text = f"Asked Andrew: {asked}{ended}"
        if x["agent"]:
            text = ": ".join(s for s in (x["agent"], text) if s)
        said = " · ".join(s for s in (f"**Now {x['stage'].lower()}**" if x["now"] else "", text)
                          if s)
    more = "".join(f"\n  {line}" if line.strip() else "\n"
                   for line in ["", *_safe(x["more"]).splitlines()]) \
        if x["kind"] == stages.UPDATE and x["more"] else ""
    out = f"- **{when.day} {when:%b, %H:%M}** {said}{more}"
    return "\n".join(f"  {line}" if line.strip() else line for line in out.split("\n")) \
        if inside else out


def _bullets(entries: list[dict]) -> list[str]:
    """One bullet an entry, with a helper's under the one that started it, or else under the
    one before it."""
    top, inside = [], {}
    for n, x in enumerate(entries):
        older = [y for y in entries[n + 1:] if not y["helper"] and y["kind"] != "created"]
        if x["helper"] and older:
            under = next((y for y in older if y["spawned"] == x["agent"]), older[0])
            inside.setdefault(id(under), []).append(x)
        else:
            top.append(x)
    return [line for x in top for line in (
        _entry(x), *(_entry(y, inside=True) for y in inside.get(id(x), ())))]


def timeline(entries: list[dict], room: int = MAX_COMMENT) -> str:
    """The part between the markers. The oldest entries go first when it would not fit."""
    lines = _bullets(entries)
    kept = len(lines)
    while True:
        cut = len(lines) - kept
        left_out = [f"\n{cut} older entries are left out, because GitHub limits a comment's "
                    f"length."] if cut else []
        out = "\n".join([START, "## Timeline", "", *lines[:kept], *left_out, END])
        if len(out) <= room or kept <= 1:
            return out
        kept -= 1


def compose(before: str, entries: list[dict], after: str = "") -> str:
    part = timeline(entries, MAX_COMMENT - len(before) - len(after))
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
                cwd, {"body": compose(summary or STUB, entries)})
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
            cwd, {"body": compose(new or before, entries, after)})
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
