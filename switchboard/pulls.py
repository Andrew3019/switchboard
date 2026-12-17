"""One pull request: what GitHub says about it, what the store knows, and a person's approval.

GitHub is only read here. An approval is an `events` row and a message to one agent, which
does the merging.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional, Sequence

from . import pr_comment, stages, store, tasks

HUMAN = tasks.HUMAN
_FIELDS = ("number,title,url,state,isDraft,author,body,headRefName,headRefOid,baseRefName,"
           "changedFiles,additions,deletions,mergeable,statusCheckRollup,comments,commits,"
           "mergedAt,closedAt")


class Refused(ValueError):
    """An approval, a take-back or a request that was not sent to anybody."""


def short(commit: str) -> str:
    return commit[:7]


def github(url: str, cwd, saved: Optional[int] = None) -> tuple[Optional[dict], Optional[str]]:
    """What GitHub has now, in one call, or why it did not say. `saved` is the comment's id."""
    got, error = tasks._gh(["pr", "view", url, "--json", _FIELDS], cwd)
    if error:
        return None, error
    state, ended = tasks._state(got)
    comment, unclear = pr_comment.pick(got["comments"], url, saved)
    return {
        "number": got["number"], "title": got["title"], "url": got["url"], "state": state,
        "ended_at": ended, "draft": got["isDraft"], "author": (got["author"] or {}).get("login"),
        "branch": got["headRefName"], "base": got["baseRefName"], "head": got["headRefOid"],
        "files": got["changedFiles"], "added": got["additions"], "removed": got["deletions"],
        "mergeable": got["mergeable"],
        "checks": [{"name": c.get("name") or c.get("context"),
                    "result": tasks.check_result(c),
                    "url": c.get("detailsUrl") or c.get("targetUrl")}
                   for c in got["statusCheckRollup"] or []],
        "comment": comment and {
            "text": "\n\n".join(x for x in pr_comment.split(comment["body"]) if x),
            "url": comment["url"]},
        "comment_error": unclear, "body": got["body"],
        "commits": [tasks._epoch(c["committedDate"]) for c in got["commits"]]}, None


def saved_comment(db: sqlite3.Connection, url: str) -> Optional[int]:
    row = tasks._pr_row(db, url)
    return row["comment_id"] if row is not None else None


def known(db: sqlite3.Connection, url: str, past: stages.History, repo) -> dict:
    """What the store says about one pull request. `ours` is false where it has no stage."""
    row = past.prs.get(url.lower())
    if row is None:
        return {"url": url, "task": None, "ours": False}
    task = tasks.resolve(db, row["task_id"])
    out = {"url": row["url"], "number": row["number"], "title": row["title"],
           "state": row["state"], "ended_at": row["ended_at"],
           "task": {"id": task["id"], "title": task["title"]}, "ours": stages.counts(row)}
    if not out["ours"]:
        return out
    said = past.approvals.get(url.lower())
    message = said and store.get_message(db, said["message"])
    return {**out, **stages.shown(row), "timeline": past.pr_entries(url),
            "linked_by": row["linked_by"],
            "to": _asker(db, past, row) or receiver(past, row, tasks._checked_out(repo)),
            "choices": list(_can(db, past, row)),
            "questions": [{k: q[k] for k in ("id", "asker", "body")}
                          for q in _landed(db, past, row["url"])],
            "approval": said and {**{k: said[k] for k in ("at", "head", "to")},
                                  "read": message is not None and message["read_at"] is not None}}


def _landed(db: sqlite3.Connection, past: stages.History, url: str) -> list[sqlite3.Row]:
    """The open questions to a person that were asked about this pull request."""
    return [q for q in store.open_questions(db, target=HUMAN)
            if url.lower() in past.asked_on.get(q["id"], ())]


def _open_mains(past: stages.History, row: sqlite3.Row) -> list[dict]:
    return tasks.open_mains(past.agents.get(row["task_id"], []))


def _merge_questions(db: sqlite3.Connection, past: stages.History,
                     row: sqlite3.Row) -> list[sqlite3.Row]:
    """The open questions that ask whether to merge this pull request."""
    return [q for q in _landed(db, past, row["url"]) if q["id"] in past.merges]


def _asker(db: sqlite3.Connection, past: stages.History, row: sqlite3.Row) -> Optional[str]:
    """The one agent of its task that asked to merge this pull request, if there is just one."""
    by = {q["asker"] for q in _merge_questions(db, past, row)} & {
        m["name"] for m in past.agents.get(row["task_id"], []) if not m["closed"]}
    return by.pop() if len(by) == 1 else None


def _can(db: sqlite3.Connection, past: stages.History, row: sqlite3.Row) -> dict[str, dict]:
    """The agents an approval can go to: the task's main ones, and the one that asked."""
    lead, asker = _open_mains(past, row), _asker(db, past, row)
    return {m["name"]: m for m in past.agents.get(row["task_id"], [])
            if m in lead or (m["name"] == asker and not m["closed"])}


def receiver(past: stages.History, row: sqlite3.Row,
             checked_out: dict[Path, str]) -> Optional[str]:
    """The main agent a word about this pull request goes to, or None when a person picks.

    It is the one that linked it, the one over the helper that did, or the only one on its
    branch when `sb` linked it. `checked_out` is `tasks._checked_out`'s.
    """
    can = _open_mains(past, row)
    if row["linked_how"] == "branch":
        on = tasks.on_branch(can, row["branch"], checked_out)
        return on[0] if len(on) == 1 else None
    found = past.agents.get(row["task_id"], [])
    m = next((m for m in found
              if (m["name"], m["spawn"]) == past.linkers.get(row["url"].lower())), None)
    while m is not None and (m["name"], m["spawn"]) not in past.mains:
        over = [x for x in found if x["name"] == m["parent"]
                and (x["spawn"] or 0) < (m["spawn"] or 0)]
        m = max(over, key=lambda x: x["spawn"] or 0, default=None)
    return m["name"] if m in can else None


def _row(past: stages.History, url: str) -> sqlite3.Row:
    found = tasks.github_url(url)
    row = past.prs.get(found[0].lower()) if found and found[1] == "pull" else None
    if row is None:
        raise Refused(f"{url} is in no task, so no agent can be told. Merge it on GitHub, or "
                      f"put it in a task first: sb task link {url} --task <id>")
    if not stages.counts(row):
        raise Refused(f"somebody else opened {row['url']}, so it is not an agent's to merge")
    return row


def _pick(db: sqlite3.Connection, past: stages.History, row: sqlite3.Row, checked_out: dict[Path, str],
          to: Optional[str], before: Optional[str] = None) -> dict:
    """The agent to tell: the one named, the one told `before`, the one that asked to merge it,
    or the receiver."""
    can = _can(db, past, row)
    if to is not None and to not in can:
        raise Refused(f"{to} is not an open main agent of that pull request's task, so nothing "
                      f"was sent" + (f". Pick one of: {', '.join(can)}" if can else ""))
    name = to or (before if before in can else None) or _asker(db, past, row) \
        or receiver(past, row, checked_out)
    if name is not None:
        return can[name]
    raise Refused("nothing was sent: " + (
        f"say which agent with --to, one of: {', '.join(can)}" if can else
        "no main agent of that task is open. Merge it on GitHub"))


class _Letters:
    """The messages one decision sends, written in its transaction and rung for after it."""

    def __init__(self, b, row: sqlite3.Row):
        self.b, self.db, self.row, self.to = b, b.db, row, []

    def say(self, key: str, head: str) -> str:
        return self.b._say(f"notify.{key}", title=self.row["title"] or self.row["url"],
                           url=self.row["url"], head=head, short=short(head))

    def write(self, to: str, body: str) -> int:
        self.to.append(to)
        return store.put_message(self.db, from_agent=HUMAN, to_agent=to, kind="tell", body=body,
                                 commit=False)

    def log(self, kind: str, **payload) -> None:
        store.log_event(self.db, kind=kind, task_id=self.row["task_id"], commit=False,
                        url=self.row["url"], **payload)

    def withdraw(self, past: stages.History, said: dict) -> None:
        """Tell the agent that holds an approval not to merge, if it is still the same one."""
        holds = any((m["name"], m["spawn"]) == (said["to"], said["spawn"]) and not m["closed"]
                    for m in past.agents.get(self.row["task_id"], []))
        mid = self.write(said["to"], self.say("approval_taken_back", said["head"])) \
            if holds else None
        self.log(stages.TAKEN_BACK, head=said["head"], to=said["to"], message=mid)

    def ring(self) -> None:
        for to in self.to:
            self.b.ring_mail(to, by=HUMAN, answer=True)


def approve(b, url: str, *, head: str, to: Optional[str] = None, answers: Sequence[int] = (),
            again: bool = False) -> dict:
    """Tell the pull request's agent to merge exactly `head`, if GitHub still has it newest.

    It answers a question that asks to merge this pull request, once every other one that
    question links is approved or no longer open. `answers` are other open questions of that
    agent's about this pull request that it also closes.
    """
    db = b.db
    row = _row(stages.History(db), url)
    got, error = tasks._gh(["pr", "view", row["url"], "--json", "headRefOid,state,isDraft"],
                           Path.cwd())
    if error:
        raise Refused(f"GitHub did not answer, so nothing was sent: {error}")
    if got["state"] != "OPEN":
        raise Refused(f"nothing was sent: that pull request is already {got['state'].lower()}")
    if got["isDraft"]:
        raise Refused("nothing was sent: that pull request is a draft")
    if got["headRefOid"] != head:
        raise Refused(f"nothing was sent: the newest commit is now {short(got['headRefOid'])}, "
                      f"not {short(head)}")
    checked_out = tasks._checked_out(b.repo)
    with store.mutation(db):
        past = stages.History(db)
        row = _row(past, url)
        said = past.approvals.get(row["url"].lower())
        same = said is not None and said["head"] == head
        if same and not again:
            raise Refused(f"nothing was sent: you already approved {short(head)}, and "
                          f"{said['to']} was told. Use --again to send it again")
        if again and not same:
            raise Refused(f"nothing was sent: there is no approval of {short(head)} to send "
                          f"again")
        who = _pick(db, past, row, checked_out, to, before=said["to"] if same else None)
        questions = [q for q in _landed(db, past, row["url"])
                     if q["id"] in answers and q["asker"] == who["name"]]
        if len(questions) != len(set(answers)):
            raise Refused(f"nothing was sent: not every question you named is an open one that "
                          f"{who['name']} asked you about this pull request")
        settled = [q for q in _merge_questions(db, past, row) if q not in questions and all(
            u == row["url"].lower() or u in past.approvals or past.prs[u]["state"] != "open"
            for u in past.merges[q["id"]])]
        questions += [q for q in settled if q["asker"] == who["name"]]
        out = _Letters(b, row)
        if said and (said["to"], said["spawn"]) != (who["name"], who["spawn"]):
            out.withdraw(past, said)
        body = out.say("approved", head)
        if questions:
            body = f"answer to {' and '.join(b.asked(q) for q in questions)}: {body}"
        for q in {q["id"]: q for q in questions + settled}.values():
            b.record_answer(q, f"Merge approved, for commit {head}", by=HUMAN, commit=False)
            if q["asker"] != who["name"]:
                out.write(q["asker"], f"answer to {b.asked(q)}: " + b._say(
                    "notify.approved_elsewhere", who=who["name"], short=short(head)))
        mid = out.write(who["name"], body)
        out.log(stages.APPROVED, head=head, to=who["name"], spawn=who["spawn"], message=mid,
                again=again, answers=list(answers))
    out.ring()
    return {"url": row["url"], "head": head, "to": who["name"], "message": mid}


def take_back(b, url: str, *, head: str) -> dict:
    """Tell the agent that holds the approval of `head` not to merge it."""
    with store.mutation(b.db):
        past = stages.History(b.db)
        row = _row(past, url)
        said = past.approvals.get(row["url"].lower())
        if said is None or said["head"] != head:
            raise Refused(f"there is no approval of {short(head)} to take back")
        out = _Letters(b, row)
        out.withdraw(past, said)
    out.ring()
    return {"url": row["url"], "head": head, "to": said["to"], "told": bool(out.to)}


def ask_changes(b, url: str, text: str, *, to: Optional[str] = None) -> dict:
    """Send the pull request's agent a request, taking back any approval in the same message."""
    checked_out = tasks._checked_out(b.repo)
    with store.mutation(b.db):
        past = stages.History(b.db)
        row = _row(past, url)
        if row["state"] != "open":
            raise Refused(f"nothing was sent: that pull request is already {row['state']}")
        said = past.approvals.get(row["url"].lower())
        who = _pick(b.db, past, row, checked_out, to, before=said["to"] if said else None)
        out = _Letters(b, row)
        body = f"Changes asked for on \"{row['title'] or row['url']}\" {row['url']}:\n\n{text}"
        if said and (said["to"], said["spawn"]) == (who["name"], who["spawn"]):
            mid = out.write(who["name"],
                            f"{out.say('approval_taken_back', said['head'])}\n\n{body}")
            out.log(stages.TAKEN_BACK, head=said["head"], to=said["to"], message=mid)
        else:
            if said:
                out.withdraw(past, said)
            mid = out.write(who["name"], body)
    out.ring()
    return {"url": row["url"], "to": who["name"], "message": mid,
            "took_back": said["head"] if said else None}
