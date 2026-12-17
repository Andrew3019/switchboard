"""One pull request: what GitHub says about it, what the store knows, and a person's approval.

GitHub is only read here. An approval is an `events` row and a message to one agent, and it
starts the merge, which `merging` does.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional, Sequence

from . import merging, pr_comment, stages, store, tasks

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
            "merging": past.merging.get(url.lower()),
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

    def __init__(self, b, row: sqlite3.Row, by: str = HUMAN):
        self.b, self.db, self.row, self.by, self.to = b, b.db, row, by, []

    def say(self, key: str, head: str, **more) -> str:
        return self.b._say(f"notify.{key}", title=self.row["title"] or self.row["url"],
                           url=self.row["url"], head=head, short=short(head), **more)

    def write(self, to: str, body: str) -> int:
        self.to.append(to)
        return store.put_message(self.db, from_agent=self.by, to_agent=to, kind="tell", body=body,
                                 commit=False)

    def log(self, kind: str, *, agent: Optional[str] = None, **payload) -> None:
        store.log_event(self.db, kind=kind, agent=agent, task_id=self.row["task_id"], commit=False,
                        url=self.row["url"], **payload)

    def withdraw(self, past: stages.History, said: dict) -> None:
        """Take an approval back, and tell the agent that was told of it if it is the same one."""
        holds = any((m["name"], m["spawn"]) == (said["to"], said["spawn"]) and not m["closed"]
                    for m in past.agents.get(self.row["task_id"], []))
        mid = self.write(said["to"], self.say("approval_taken_back", said["head"])) \
            if holds else None
        self.take_back(past, said, mid)

    def take_back(self, past: stages.History, said: dict, mid: Optional[int]) -> None:
        was = {"stage": stages.MERGE_READY} if self.row["url"].lower() in past.merging else {}
        if was:
            self.db.execute("UPDATE task_prs SET stage=?, stage_at=? WHERE url=?",
                            (stages.MERGE_READY, store.now(), self.row["url"]))
        self.log(stages.TAKEN_BACK, head=said["head"], to=said["to"], message=mid, **was)

    def ring(self) -> None:
        for to in self.to:
            self.b.ring_mail(to, by=self.by, answer=True)


def _ready(url: str, head: str, cwd) -> None:
    """Refuse to start a merge that could not end in one."""
    got, error = merging.view(url, cwd)
    if error:
        raise Refused(f"GitHub did not answer, so nothing was started: {error}")
    what, why = merging.judge(got, head)
    if what in ("merged", "stop"):
        raise Refused(f"nothing was started: {why}")


def _not_yet(past: stages.History, row: sqlite3.Row, head: str) -> None:
    if (now := past.merging.get(row["url"].lower())) and now["head"] == head:
        raise Refused(f"nothing was started: sb is already merging {short(head)}")


def merge(b, url: str, *, head: str, me: str, last: bool = False) -> dict:
    """An agent starts the merge of its own pull request, which somebody else authorised."""
    row = _row(stages.History(b.db), url)
    tid = tasks.of_agent(b.db, me)
    main = stages.is_main(b.db, me, tid)
    if row["task_id"] != tid or not (main or row["linked_by"] == me):
        raise Refused(f"nothing was started: {row['url']} is another agent's to merge")
    if last and not main:
        raise Refused("only the task's main agent can say --last. Nothing was started")
    _ready(row["url"], head, b.repo)
    with store.mutation(b.db):
        past = stages.History(b.db)
        row = _row(past, url)
        _not_yet(past, row, head)
        who = next(m for m in past.agents[tid] if m["name"] == me and not m["deleted"])
        merging.begin(_Letters(b, row), head, by=me, to=who, close=last or None)
    merging.wake(b.db, b.repo)
    return {"url": row["url"], "head": head, "to": me}


def approve(b, url: str, *, head: str, to: Optional[str] = None, answers: Sequence[int] = (),
            close: bool = False) -> dict:
    """Start merging exactly `head`, if GitHub still has it newest, and tell its agent.

    `close` also closes the task once it has merged and nothing is left to do in it.

    It answers a question that asks to merge this pull request, once every other one that
    question links is approved or no longer open. `answers` are other open questions of that
    agent's about this pull request that it also closes.
    """
    db = b.db
    row = _row(stages.History(db), url)
    _ready(row["url"], head, b.repo)
    checked_out = tasks._checked_out(b.repo)
    with store.mutation(db):
        past = stages.History(db)
        row = _row(past, url)
        said = past.approvals.get(row["url"].lower())
        _not_yet(past, row, head)
        who = _pick(db, past, row, checked_out, to)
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
                out.write(q["asker"], f"answer to {b.asked(q)}: {out.say('approved', head)}")
        mid = out.write(who["name"], body)
        out.log(stages.APPROVED, head=head, to=who["name"], spawn=who["spawn"], message=mid,
                answers=list(answers))
        merging.begin(out, head, by=HUMAN, to=who, close=close)
    merging.wake(db, b.repo)
    out.ring()
    return {"url": row["url"], "head": head, "to": who["name"], "message": mid}


def _held(past: stages.History, row: sqlite3.Row) -> Optional[dict]:
    """The approval that stands, or the merge an agent started."""
    url = row["url"].lower()
    return past.approvals.get(url) or past.merging.get(url)


def take_back(b, url: str, *, head: str) -> dict:
    """Stop merging `head`, and tell the agent that was told of the approval."""
    with store.mutation(b.db):
        past = stages.History(b.db)
        row = _row(past, url)
        said = _held(past, row)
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
        said = _held(past, row)
        who = _pick(b.db, past, row, checked_out, to, before=said["to"] if said else None)
        out = _Letters(b, row)
        body = f"Changes asked for on \"{row['title'] or row['url']}\" {row['url']}:\n\n{text}"
        if said and (said["to"], said["spawn"]) == (who["name"], who["spawn"]):
            mid = out.write(who["name"],
                            f"{out.say('approval_taken_back', said['head'])}\n\n{body}")
            out.take_back(past, said, mid)
        else:
            if said:
                out.withdraw(past, said)
            mid = out.write(who["name"], body)
    out.ring()
    return {"url": row["url"], "to": who["name"], "message": mid,
            "took_back": said["head"] if said else None}
