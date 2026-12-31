"""`sb new`: start or continue work from a person's own words, once per request.

A request is a set of `events` rows sharing its id, written before each step, so a command
that died halfway can be read back and finished without starting anything twice. `describe`
is the readout both the page and the terminal show.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

from . import capacity, config, dispatcher, stages, store, tasks, validate
from .herdr import HerdrError

if TYPE_CHECKING:
    from .broker import Broker

HUMAN = config.setting("vocabulary.human")
PREFIX = "new:"
UNDO_FOR = 600
SHOWN_FOR = 86400
RECENT = 10
ANSWER_WAIT = 15                # seconds `sb answer` may take to start the next command
WORKER, RESEARCHER = dispatcher.ROLES
ID = re.compile(r"[a-z0-9][a-z0-9._-]{7,79}\Z")

ASKED, RUN, ENDED = "request_asked", "request_run", "request_ended"
DECIDED, OFF = "request_decided", "request_called_off"
CLAIMED, STARTED, FAILED = "request_claimed", "request_started", "request_failed"
UNDOING, UNDONE = "request_undoing", "request_undone"

SB = Path(__file__).resolve().parent.parent / "bin" / "sb"


class Plain(ValueError):
    """A refusal already worded for the person who typed the text."""


def is_request(who: str) -> bool:
    """Is this asker a request rather than an agent? No agent name has a colon in it."""
    return who.startswith(PREFIX)


def bare(who: str) -> str:
    return who[len(PREFIX):]


def new_id() -> str:
    return uuid.uuid4().hex


def check_id(rid: str) -> str:
    if not ID.match(rid or ""):
        raise ValueError(f"{rid!r} is not a request id")
    return rid


def launch(checkout: Path, argv: list[str]) -> None:
    """Run this `sb` in another repo or after this process, owned by neither."""
    from . import web
    subprocess.run(["/bin/sh", "-c", '"$@" </dev/null >/dev/null 2>&1 &', "sh",
                    sys.executable, str(SB), *argv], cwd=str(checkout), env=web.child_env(),
                   start_new_session=True, check=True)


def _running(pid: Optional[int]) -> bool:
    """Is this still the `sb new` that wrote it down, and not a later process?"""
    if not pid:
        return False
    if pid == os.getpid():
        return True
    p = subprocess.run(["ps", "-ww", "-o", "stat=,command=", "-p", str(pid)],
                       capture_output=True, text=True)
    return p.returncode == 0 and not p.stdout.lstrip().startswith("Z") \
        and re.search(r"\bsb\b.* new\b", p.stdout) is not None


# ---------------------------------------------------------------------------
# Reading a request back
# ---------------------------------------------------------------------------


def read(db: sqlite3.Connection, rid: str) -> dict:
    """What has happened to a request so far, from its events."""
    out: dict[str, Any] = {"asked": None, "busy": False, "decided": None, "failed": None,
                           "off": False, "jobs": {}, "answered": [], "question": None}
    pid, undoing, routes = None, {}, {}
    for e in db.execute("SELECT * FROM events WHERE agent=? ORDER BY id", (PREFIX + rid,)):
        p, kind = {**json.loads(e["payload"] or "{}"), "at": e["created_at"]}, e["kind"]
        if kind == ASKED:
            out["asked"], out["answered"] = p, [tuple(x) for x in p["answered"]]
        elif kind == RUN:
            pid, out["failed"] = p["pid"], None
        elif kind == ENDED:
            pid = None
        elif kind == DECIDED:
            out["decided"], out["jobs"] = p, {
                n: {"state": "waiting", "claims": [], "started": None, "note": None,
                    "links": []}
                for n in range(len(p["jobs"]))}
            if p["question"]:
                routes[p["question"]] = {o["label"].lower() for o in p["options"] if "go" in o}
        elif kind == OFF:
            out["off"] = True
        elif kind == FAILED and p.get("job") is None:
            out["failed"] = p["reason"]
        elif p.get("job") in out["jobs"]:
            job = out["jobs"][p["job"]]
            if kind == CLAIMED:
                job["state"] = "claimed"
                job["claims"].append(p)
            elif kind == STARTED:
                job.update(state="started" if p["arrived"] else "undelivered", started=p)
            elif kind == FAILED:
                job.update(state="failed", note=p["reason"])
            elif kind == UNDOING:
                undoing[p["job"]] = p["pid"]
            elif kind == UNDONE:
                undoing.pop(p["job"], None)
                job.update(state="undone", note=p["line"], links=p["links"])
    out["busy"] = _running(pid)
    for q in db.execute("SELECT * FROM questions WHERE asker=? ORDER BY id", (PREFIX + rid,)):
        if q["answer"] and q["answer"].strip().lower() not in routes.get(q["id"], ()):
            out["answered"].append((q["body"], q["answer"]))
        if out["decided"] and out["decided"].get("question") == q["id"]:
            out["question"] = q
    for n, job in out["jobs"].items():
        if n in undoing:
            job["state"] = "undoing" if _running(undoing[n]) else job["state"]
        job["half"] = not job["started"] and bool(job["claims"]) \
            and _was_started(db, PREFIX + rid, n, job["claims"][-1])
        if out["busy"] and job["state"] in ("waiting", "claimed"):
            job["state"] = "starting"
        elif job["half"] and job["state"] != "undoing":
            job["state"] = "undelivered"
        elif job["state"] in ("waiting", "claimed"):
            job["state"] = "unfinished"
    return out


def _own_row(db: sqlite3.Connection, key: str, n: int, name: str) -> Optional[sqlite3.Row]:
    """The agent under this name, when this job is what started it."""
    row = store.get_agent(db, name)
    return row if row and (row["request_id"], row["request_job"]) == (key, n) else None


def _was_started(db: sqlite3.Connection, key: str, n: int, claim: dict) -> bool:
    """Did the agent this claim was for start before the command died?"""
    return claim["how"] != "message" and _own_row(db, key, n, claim["name"]) is not None \
        and db.execute("SELECT 1 FROM events WHERE kind='delegate' AND agent=? AND "
                       "created_at>=?", (claim["name"], claim["at"])).fetchone() is not None


def _title(db: sqlite3.Connection, tid: Optional[str]) -> Optional[dict]:
    try:
        row = tid and tasks.resolve(db, tid)
    except KeyError:
        row = None
    return {"id": row["id"], "title": row["title"]} if row else None


def _line(db: sqlite3.Connection, here: str, job: dict, seen: dict) -> dict:
    """One job's line, as the words around a link to its task, and what can be done with it."""
    state, s, label = seen["state"], seen["started"], job["title"] or "an empty agent"
    out = {"state": state, "lead": "", "task": None, "tail": "", "detail": None, "can": [],
           "undo_until": None, "links": seen["links"]}
    if state in ("starting", "waiting"):
        return {**out, "lead": f"Starting: {label}"}
    if state == "undoing":
        return {**out, "lead": f"Undoing: {label}"}
    if state == "undone":
        return {**out, "lead": f"Undone: {label}. {seen['note']}"}
    if state == "failed":
        return {**out, "lead": f"Did not start: {label}. {seen['note']}", "can": ["retry"]}
    if state == "unfinished":
        return {**out, "lead": f"Did not finish: {label}", "can": ["retry"]}
    s = s or {**seen["claims"][-1], "arrived": None}
    if s["how"] == "sent":
        return {**out, "state": "sent", "lead": f"Sent on to {s['repo']}: {label}",
                "sent": {"repo": s["repo"], "request": s["request"], "at": s["at"]}}
    tid = s["task"] or tasks.of_agent(db, s["name"])
    out.update(task=_title(db, tid), undo_until=s["at"] + UNDO_FOR, can=["undo"])
    if s["how"] == "new":
        out["lead"] = f"Started {'an empty agent' if job['blank'] else 'a new task'} in {here}: "
        told = f"Started {s['name']}."
    else:
        out["lead"] = "Continued "
        if s["how"] == "joined":
            told = f"Started {s['name']}, because {s['why']}."
        else:
            told = (f"Brought back {s['name']} and sent it your message." if s["brought_back"]
                    else f"Sent {s['name']} your message.")
        out["tail"] = f" in {here}"
    if state == "undelivered":
        out["can"] = ["send", "undo"]
        told += (" Your text did not reach it." if s["arrived"] is False
                 else " It is not certain that your text reached it.")
    return {**out, "detail": told}


def describe(db: sqlite3.Connection, rid: str, here: str) -> Optional[dict]:
    """The readout of one request, or None when nothing is known of it."""
    now = read(db, rid)
    if now["asked"] is None:
        return None
    d, q = now["decided"] or {"jobs": [], "not_work": ""}, now["question"]
    asking = q is not None and q["state"] == store.Q_OPEN
    out = {"id": rid, "at": now["asked"]["at"], "text": now["asked"]["text"],
           "by": now["asked"].get("by"), "state": "done",
           "note": None, "can": [], "jobs": [],
           "question": {"id": q["id"], "body": q["body"]} if asking else None}
    if asking:
        return {**out, "state": "asking"}
    if now["off"] or (q is not None and not q["answer"]):
        return {**out, "note": "Called off. Nothing has started."}
    answered = q is not None and store.now() - q["resolved_at"] < ANSWER_WAIT
    if answered or (now["busy"] and (q is not None or not d["jobs"])):
        return {**out, "state": "starting", "note": "Starting"}
    if now["failed"]:
        return {**out, "state": "failed", "note": f"Nothing has started. {now['failed']}",
                "can": ["retry", "worker", "task"]}
    if q is not None or now["decided"] is None:
        return {**out, "state": "failed", "note": "Did not finish. Nothing has started.",
                "can": ["retry"]}
    out["jobs"] = [{"n": n, **_line(db, here, job, now["jobs"][n])}
                   for n, job in enumerate(d["jobs"])]
    if d["not_work"]:
        out["note"] = ("Left for you: " if d["jobs"] else "Nothing has started. ") + d["not_work"]
    if any(j["state"] == "starting" for j in out["jobs"]):
        out["state"] = "starting"
    return out


def recent(db: sqlite3.Connection, here: str) -> list[dict]:
    """The requests a page still shows, newest first: a day's, and any with an open question."""
    since = store.now() - SHOWN_FOR
    kinds = (ASKED, DECIDED, STARTED, FAILED, UNDONE, OFF)
    found = {r["agent"] for r in db.execute(
        f"SELECT DISTINCT agent FROM events WHERE kind IN ({','.join('?' * len(kinds))}) "
        f"AND created_at>=?", (*kinds, since))}
    found |= {r["asker"] for r in db.execute(
        "SELECT asker FROM questions WHERE state='open' AND asker LIKE ?", (PREFIX + "%",))}
    out = [describe(db, bare(k), here) for k in found]
    return sorted((x for x in out if x), key=lambda x: (x["at"], x["id"]), reverse=True)


def started_by(db: sqlite3.Connection, rid: str) -> Optional[str]:
    """The agent that made this request, or None when a person did or there is none."""
    return (read(db, check_id(rid))["asked"] or {}).get("by")


def say(x: dict, *, person: bool = True) -> str:
    """A readout as the terminal prints it. Only a `person` is offered Undo."""
    lines = [x["note"]] if x["note"] else []
    for j in x["jobs"]:
        name = j["task"] and (j["task"]["title"] or f"Untitled task {j['task']['id']}")
        lines.append(f"{j['lead']}{name or ''}{j['tail']}"
                     + (f". {j['detail']}" if j["detail"] else "")
                     + "".join(f"\n  Still on GitHub: {url}" for url in j["links"]))
        if person and "undo" in j["can"] and store.now() < j["undo_until"]:
            lines.append(f"  Undo: sb new --request {x['id']} --undo {j['n'] + 1}")
        if "send" in j["can"]:
            lines.append(f"  Send again: sb new --request {x['id']} --go-on")
        if "retry" in j["can"]:
            lines.append(f"  Try again: sb new --request {x['id']} --go-on")
    if x["question"]:
        lines += [x["question"]["body"], f"  Answer: sb answer {x['question']['id']} \"...\"",
                  f"  Call it off: sb resolve {x['question']['id']}"]
    words = {"retry": ("Try again", "--go-on"), "worker": ("Start a worker with this text",
                                                           "--worker"),
             "task": ("Send it to a task", "--to <task id>")}
    lines += [f"  {words[c][0]}: sb new --request {x['id']} {words[c][1]}" for c in x["can"]]
    return "\n".join(lines) or "Starting"


# ---------------------------------------------------------------------------
# Acting on one
# ---------------------------------------------------------------------------


def _reason(e: Exception) -> str:
    from .broker import ForkFailed
    if isinstance(e, Plain):
        return str(e)
    if isinstance(e, ForkFailed):
        return "Its worktree could not be made. " + dispatcher.flat(e.cause.message, 300)
    said = e.message if isinstance(e, HerdrError) else e.args[0] if e.args else e
    return f"sb said: {dispatcher.flat(str(said), 300)}"


class Request:
    """One request, acted on by this process."""

    def __init__(self, b: "Broker", rid: str):
        self.b, self.db, self.id, self.key = b, b.db, check_id(rid), PREFIX + rid
        from . import web
        found = web.Discovery([]).refresh().values()
        mine = store.repo_root(b.repo).resolve()
        self.others = {r.id: r.checkout for r in found if r.git_dir.resolve() != mine}
        self.here = next((r.id for r in found if r.git_dir.resolve() == mine), None) \
            or validate.slug_name(store.main_checkout(b.repo).name)

    def log(self, kind: str, *, commit: bool = True, **payload) -> None:
        store.log_event(self.db, kind=kind, agent=self.key, commit=commit, **payload)

    def readout(self) -> Optional[dict]:
        return describe(self.db, self.id, self.here)

    def start(self, text: str, *, before: Optional[float] = None, hint: Optional[str] = None,
              origin: Optional[str] = None, only: Iterable[str] = (),
              answered: Iterable[list[str]] = (), by: Optional[str] = None,
              said: Optional[str] = None, title: Optional[str] = None,
              later: Optional[dict] = None) -> bool:
        """Save the text and act on it. False when this id was already taken, or too late.

        `by` is the agent that wrote the text because a person told it to start a task, and
        `said` is what the person told it. That always starts a new task. So does `later`, the
        note of `later.start` that the text was made from: `{id, title, role, say}`.
        """
        with store.mutation(self.db):
            if read(self.db, self.id)["asked"] or (before and time.time() > before):
                return False
            self.log(ASKED, commit=False, text=text, hint=hint, origin=origin, only=list(only),
                     answered=list(answered), by=by, said=said, title=title, later=later)
            self.log(RUN, commit=False, pid=os.getpid())
        self._run()
        return True

    def go_on(self, *, worker: bool = False, to: Optional[str] = None) -> bool:
        """Do what is still missing. False when another process is already doing it."""
        to = tasks.resolve(self.db, to)["id"] if to else None
        for _ in range(50):
            now = read(self.db, self.id)
            if not (now["busy"] and now["question"] and now["question"]["state"] != store.Q_OPEN):
                break
            time.sleep(0.1)
        with store.mutation(self.db):
            now = read(self.db, self.id)
            if now["asked"] is None:
                raise ValueError(f"no such request: {self.id}")
            if now["busy"]:
                return False
            if (worker or to) and (now["off"] or any(
                    j["claims"] or j["started"] for j in now["jobs"].values())):
                raise ValueError("this request already has its jobs")
            self.log(RUN, commit=False, pid=os.getpid())
            if worker or to:
                title = dispatcher.flat(now["asked"]["text"], dispatcher.TITLE_MAX)
                self.log(DECIDED, commit=False, jobs=[self._job(title, task=to)],
                         not_work="", question=None)
        self._run()
        return True

    def _job(self, title: str, *, task: Optional[str] = None, blank: bool = False) -> dict:
        """A job no model chose. Sent to a task, it has no role, so it goes to whoever is there."""
        words = re.findall(r"[A-Za-z0-9]+", title)
        return {"repo": self.here, "task": task or "", "agent": "", "new_agent": False,
                "blank": blank, "role": "" if task else WORKER, "title": title, "name": " ".join(words[:3]),
                "part": "", "model": "", "procedure": ""}

    def _run(self) -> None:
        try:
            self._proceed()
        except dispatcher.NoAnswer as e:
            self.log(FAILED, reason=str(e))
        except Exception as e:                      # noqa: BLE001 - the person reads it
            self.log(FAILED, reason=_reason(e))
        finally:
            self.log(ENDED, pid=os.getpid())

    def _proceed(self) -> None:
        now = read(self.db, self.id)
        d, q = now["decided"], now["question"]
        if now["off"] or (q is not None and q["state"] == store.Q_OPEN):
            return
        if q is not None and not q["answer"]:
            return self.log(OFF)
        if q is not None and d["jobs"]:
            said = q["answer"].strip().split("\n\n")[0].strip().lower().rstrip(".")
            if said in ("cancel", "never mind", "nevermind"):
                return self.log(OFF)
            go = {o["label"].lower(): o["go"] for o in d["options"]}.get(said)
            if go:
                self.log(DECIDED, jobs=d["jobs"], not_work=d["not_work"], question=None, go=go)
            else:
                self._decide(now)
        elif d is None or q is not None or d.get("question"):
            self._decide(now)
        now = read(self.db, self.id)
        if now["decided"] is None or now["decided"]["question"]:
            return
        away: dict[str, list[int]] = {}
        for n, job in enumerate(now["decided"]["jobs"]):
            if job["repo"] != self.here and now["decided"].get("go") == "there":
                away.setdefault(job["repo"], []).append(n)
            elif now["jobs"][n]["state"] not in ("started", "undone", "undoing"):
                self._act(n, job, now)
        for repo, numbers in away.items():
            self._send_on(repo, numbers, now)

    def _decide(self, now: dict) -> None:
        asked = now["asked"]
        if not asked["text"].strip():
            return self.log(DECIDED, jobs=[self._job("", blank=True)], not_work="", question=None)
        if note := asked.get("later"):
            job = {**self._job(note["title"]), "role": note["role"]}
            return self.log(DECIDED, jobs=[job], not_work="", question=None)
        if asked.get("by"):
            title = dispatcher.flat(asked["title"] or asked["text"], dispatcher.TITLE_MAX)
            return self.log(DECIDED, jobs=[self._job(title)], not_work="", question=None)
        got = dispatcher.decide(
            self.db, self.b.repo, asked["text"], here=self.here,
            others={} if asked["origin"] else self.others, running=self._alive(),
            hint=asked["hint"], recent=self._recent(), answered=now["answered"],
            only=asked["only"])
        away = sorted({j["repo"] for j in got["jobs"]} - {self.here})
        if got["question"]:
            self._ask(got, got["question"], [{"label": c} for c in got["choices"]])
        elif away:
            names = " and ".join(away)
            self._ask(got, f"This sounds like {names}. Where should it start?", [
                {"label": f"Start in {names}", "go": "there"},
                {"label": f"Start in {self.here}", "go": "here"}, {"label": "Cancel", "go": ""}])
        elif got["jobs"] or got["not_work"]:
            self.log(DECIDED, jobs=got["jobs"], not_work=got["not_work"], question=None)
        else:
            self.log(OFF)

    def _ask(self, got: dict, body: str, options: list[dict]) -> None:
        text = read(self.db, self.id)["asked"]["text"]
        line = dispatcher.flat(body, dispatcher.QUESTION_MAX)
        parts = {"context": f"You typed:\n{text}" + (f"\n\n{body}" if line != body else ""),
                 "options": [{"label": o["label"], "detail": None, "recommended": False}
                             for o in options],
                 "blocked": "Nothing starts until you answer."}
        with store.mutation(self.db):
            qid = store.create_question(self.db, asker=self.key, target=HUMAN, body=line,
                                        parts=parts, commit=False)
            self.log("question_asked", commit=False, question=qid, target=HUMAN, text=line)
            self.log(DECIDED, commit=False, jobs=got["jobs"], not_work=got["not_work"],
                     question=qid, options=options)
        self.b._surface("New task", line)

    def _recent(self) -> list[str]:
        out = []
        for e in self.db.execute("SELECT agent, created_at FROM events WHERE kind=? AND agent!=? "
                                 "ORDER BY id DESC LIMIT ?", (ASKED, self.key, RECENT)):
            x = describe(self.db, bare(e["agent"]), self.here)
            did = "; ".join(
                f"{j['lead']}{j['task']['id']} \"{j['task']['title']}\"{j['tail']}. "
                f"{j['detail']}" if j["task"]
                else j["lead"] for j in x["jobs"]) or x["note"] or "waiting for their answer"
            out.append(f"- {dispatcher.ago(e['created_at'])}: "
                       f"\"{dispatcher.flat(x['text'], 300)}\" -> {did}")
        return out

    def _alive(self) -> set[str]:
        return {a["name"] for a in self.db.execute(
            "SELECT name FROM agents WHERE pane_id IS NOT NULL")} & self.b._herdr_names()

    # -- one job -----------------------------------------------------------

    def _act(self, n: int, job: dict, now: dict) -> None:
        seen, text = now["jobs"][n], now["asked"]["text"]
        if by := now["asked"].get("by"):
            text = (f"What the person told {by}:\n\n{now['asked']['said']}\n\n"
                    f"The job, as {by} wrote it:\n\n{text}")
        try:
            if seen["state"] == "undelivered" or seen["half"]:
                self._send_again(n, job, seen, text)
            elif job["task"]:
                self._continue(n, job, seen, text)
            else:
                self._new(n, job, seen, text)
        except Exception as e:                      # noqa: BLE001 - one job never stops another
            self.log(FAILED, job=n, reason=_reason(e))

    def _send_on(self, repo: str, numbers: list[int], now: dict) -> None:
        """Hand a repo's jobs to an `sb new` there, under an id that repeats to the same one."""
        there, rid = self.others.get(repo), f"{self.id}.{repo}"
        if there is None:
            for n in numbers:
                self.log(FAILED, job=n, reason=f"sb no longer knows the repo {repo}.")
            return
        if all(now["jobs"][n]["state"] == "started" for n in numbers) and known(there, rid):
            return
        for n in numbers:
            self.log(STARTED, job=n, how="sent", repo=repo, request=rid, arrived=True)
        parts = [now["decided"]["jobs"][n] for n in numbers]
        only = [f"--only={j['part'] or j['title']}" for j in parts] \
            if len(now["decided"]["jobs"]) > len(numbers) or now["decided"]["not_work"] else []
        answered = [f"--answered={json.dumps(x)}" for x in now["answered"]]
        launch(there, ["new", f"--request={rid}", f"--origin={self.here}", *only, *answered, "--",
                       now["asked"]["text"]])

    def _save(self, name: str, file: str, text: str) -> Path:
        path = store.main_checkout(self.b.repo) / ".switchboard" / "briefs" / name / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def _words(self, key: str, job: dict, path: Path) -> str:
        now = read(self.db, self.id)
        by, note = now["asked"].get("by"), now["asked"].get("later")
        if note and key == "brief":
            return self.b._say(f"later.{note['say']}", title=note["title"], path=path)
        said = [self.b._say("request.brief_by_agent", agent=by, path=path)
                if by and key == "brief" else self.b._say(f"request.{key}", path=path)]
        if answered := now["answered"]:
            told = "\n\n".join(f"Asked: {q}\n\nThey answered:\n{a}" for q, a in answered)
            said.append(self.b._say("request.answered", path=self._save(
                path.parent.name, f"{path.stem}-answers.md", told)))
        if job["part"]:
            said.append(self.b._say("request.part", part=job["part"]))
        if job["procedure"]:
            said.append(self.b._say("request.procedure", command=job["procedure"]))
        return " ".join(said)

    def _new(self, n: int, job: dict, seen: dict, text: str, *, task: Optional[str] = None,
             after: Optional[dict] = None, why: Optional[str] = None, made: bool = False) -> None:
        """Start an agent, in a new task or in `task`, where it takes over from `after`."""
        from .broker import TaskUndelivered
        if capacity.refusal(self.b.repo):
            raise Plain("There is not enough free memory for another agent. Close a task that "
                        "is finished, then try again.")
        was = task and tasks.resolve(self.db, task)
        name = self._claim(n, job, seen, task)
        line = None
        if not job["blank"]:
            line = self._words("brief", job, self._save(name, "brief.md", text))
            if after:
                line += " " + self._pick_up(task, after)
        arrived: Optional[bool] = True
        asked = read(self.db, self.id)["asked"]
        typed = {"text": asked["said"], "by": asked["by"], "job": asked["text"]} \
            if asked.get("by") else {"text": (asked.get("later") or {}).get("title") or text}
        try:
            self.b.delegate(
                line, role=job["role"] or WORKER, name=name, model=job["model"] or None, me=HUMAN,
                about=None if job["blank"] else job["title"], join_task=task,
                emit_guidance=False, base=self._base(),
                request=(self.key, n, None if job["blank"] else typed))
            if self.b.delivery_note:
                arrived = None
        except TaskUndelivered:
            arrived = False
        self.log(STARTED, job=n, how="joined" if task else "new", name=name,
                 task=tasks.of_agent(self.db, name), why=why, arrived=arrived, made=made,
                 closed=was and [was["closed_at"], was["closed_by"]])

    def _base(self) -> Optional[str]:
        branch = stages.default_branch(self.b.repo)
        return branch and f"origin/{branch}"

    def _claim(self, n: int, job: dict, seen: dict, task: Optional[str]) -> str:
        """Save the name this job's agent will have, before anything is made under it."""
        last = next((c for c in reversed(seen["claims"]) if c["how"] != "message"), None)
        name = last["name"] if last and self._clear(n, last) else None
        stem = name or self.b._compose_name(
            job["role"] or WORKER,
            "untitled" if job["blank"] else job["name"].strip() or job["title"], fresh=True)
        k = 1
        with store.mutation(self.db):
            name = stem
            while self.db.execute(
                    "SELECT 1 FROM events WHERE kind=? AND json_extract(payload, '$.name')=? "
                    "AND NOT (agent=? AND json_extract(payload, '$.job')=?)",
                    (CLAIMED, name, self.key, n)).fetchone():
                k += 1
                name = f"{stem}-{k}"
            self.log(CLAIMED, commit=False, job=n, how="joined" if task else "new", name=name,
                     branch=name, task=task, pid=os.getpid())
        return name

    def _clear(self, n: int, claim: dict) -> bool:
        """Remove what a try that died left under its name. False when the name is taken."""
        name = claim["name"]
        row = _own_row(self.db, self.key, n, name)
        if row is None and (store.get_agent(self.db, name) or self.db.execute(
                "SELECT 1 FROM events WHERE kind='delegate' AND agent=? AND created_at>=?",
                (name, claim["at"])).fetchone()):
            return False
        if row is not None:
            if row["pane_id"]:
                self.b.cleanup([name], force=True, me=HUMAN)
            self.b._release_name(name)
            if row["task_id"] and not claim["task"]:
                tasks.discard(self.db, row["task_id"])
        path = (store.get_workspace(self.db, name) or {"checkout": None})["checkout"] \
            or self.b._checkout_of(name)
        if path and Path(path).is_dir():
            return self._remove(name, path) is None
        return not self.b._branch_exists(name) or self._drop_branch(name)

    def _drop_branch(self, name: str) -> bool:
        """Delete a branch that has nothing its base does not."""
        base = self.b._fork_base(self._base() or "main")[0]
        if tasks._git(self.b.repo, "merge-base", "--is-ancestor", name, base) is None:
            return False
        return tasks._git(self.b.repo, "branch", "-D", name) is not None

    def _remove(self, name: str, path: str) -> Optional[str]:
        """Remove a worktree nothing was done in. -> where it is, when it was kept."""
        base = self.b._fork_base(self._base() or "main")[0]
        ahead = tasks._git(path, "rev-list", "--count", f"{base}..HEAD")
        if tasks._git(path, "status", "--porcelain") != "" or (ahead or "").strip() != "0":
            return path
        try:
            self.b.workspace_close(name, me=HUMAN)
        except (ValueError, HerdrError):
            return path
        self._drop_branch(name)
        return None

    def _pick_up(self, task: str, after: dict) -> str:
        """What an agent is told that takes over from one that cannot be brought back."""
        spawn = self.db.execute("SELECT payload FROM events WHERE id=?",
                                (after["spawn"],)).fetchone()
        brief = json.loads(spawn["payload"])["task"] if spawn else None
        done = self.db.execute(
            "SELECT payload FROM events WHERE kind='done' AND agent=:name AND id>:spawn AND id<"
            "IFNULL((SELECT MIN(id) FROM events WHERE kind='delegate' AND agent=:name AND "
            "id>:spawn), 9e18) ORDER BY id DESC LIMIT 1",
            {"name": after["name"], "spawn": after["spawn"] or 0}).fetchone()
        prs = [r["url"] for r in self.db.execute(
            "SELECT url FROM task_prs WHERE task_id=?", (task,))]
        return self.b._say(
            "request.pick_up", agent=after["name"],
            report=dispatcher.flat(done and tasks.report_text(done["payload"]), 1500) or "none.",
            branch=after["branch"] or "none", brief=dispatcher.flat(brief, 1500) or "none.",
            prs=", ".join(prs) or "none")

    def _continue(self, n: int, job: dict, seen: dict, text: str) -> None:
        """Send the text to the agent it is for, brought back if need be, or to a new one."""
        task, made = job["task"], False
        if task.startswith(dispatcher.OLD):
            task, made = self._adopt(int(task[len(dispatcher.OLD):]))
        row = tasks.resolve(self.db, task)
        task = row["id"]
        found = tasks.members(self.db).get(task, [])
        lead = stages.mains(found)
        mains = [m for m in found if (m["name"], m["spawn"]) in lead
                 and (m["deleted"] or not self.b._spawn_husk(m["name"]))]
        alive = self._alive()
        sent = [c["name"] for c in seen["claims"] if c["how"] == "message"]
        to = self._pick(mains, sent[-1] if sent else job["agent"], alive)
        if to is None:
            return self._new(n, job, seen, text, task=task, made=made,
                             why="the task had no agent left")
        why, same = None, {**job, "role": to["role"] if to["role"] == RESEARCHER else WORKER}
        if job["new_agent"]:
            why = "you asked for another agent"
        elif job["model"] and not to["deleted"] and job["model"] != self._tier(to["name"]):
            why = f"you named the model {job['model']}"
        elif job["role"] == WORKER and all(m["role"] == RESEARCHER for m in mains):
            why = "the task had only a researcher"
        elif to["deleted"]:
            why = f"the record of {to['name']} is gone"
            job = same
        if why:
            return self._new(n, job, seen, text, task=task, after=to, why=why, made=made)
        name, closed = to["name"], [row["closed_at"], row["closed_by"]]
        brought = any(c.get("brought_back") for c in seen["claims"])
        restore = name not in alive
        self.log(CLAIMED, job=n, how="message", name=name, task=task, pid=os.getpid(),
                 brought_back=brought or restore)
        if restore:
            try:
                self.b.restore(name)
            except Exception as e:                  # noqa: BLE001 - any refusal means a new agent
                store.log_event(self.db, kind="request_restore_refused", agent=self.key,
                                name=name, error=str(e))
                return self._new(n, same, seen, text, task=task, after=to, made=made,
                                 why=f"{name} could not be brought back")
        self._message(n, job, name, task, text, how="message", brought_back=brought or restore,
                      made=made, closed=closed)

    def _message(self, n: int, job: dict, name: str, task: str, text: str, *,
                 say: str = "message", told: bool = True, **payload) -> None:
        path = self._save(name, f"{self.id}-{n + 1}.md", text)
        with store.mutation(self.db):
            mid = store.put_message(self.db, from_agent=HUMAN, to_agent=name, kind="request",
                                    body=self._words(say, job, path), commit=False)
            if told:
                store.log_event(self.db, kind=stages.YOU_ASKED, task_id=task, text=text,
                                commit=False)
            self.log(STARTED, commit=False, job=n, name=name, task=task, message=mid,
                     path=str(path), arrived=True, **payload)
        self.b.ring_mail(name, by=HUMAN, answer=False)

    def _pick(self, mains: list[dict], named: str, alive: set[str]) -> Optional[dict]:
        """The agent named, else the running one active last, else the one active last."""
        from .status import _last_activity
        for m in mains:
            if m["name"] == named:
                return m
        return max(mains, key=lambda m: (
            m["name"] in alive and not m["deleted"],
            _last_activity(self.db, only=m["name"]).get(m["name"], 0)), default=None)

    def _tier(self, name: str) -> Optional[str]:
        from . import roles
        row = store.get_agent(self.db, name)
        return row["tier"] or roles.get_or_fallback(self.b.roles, row["role"],
                                                    self.b.repo).spec(None).tier

    def _adopt(self, spawn: int) -> tuple[str, bool]:
        """A task for work from before tasks existed. -> its id, and whether it is new."""
        lives = [x for x in tasks._lives(self.db) if not x["top"]]
        root = next(x for x in lives if x["spawn"] == spawn)
        with store.mutation(self.db):
            homes = {key: j["task_id"] for key, j in tasks._joins(self.db).items()}
            if (root["name"], spawn) in homes:
                return homes[(root["name"], spawn)], False
            title = root["about"] or root["name"]
            tid = tasks.create(self.db, title=title, by=HUMAN, at=root["created_at"],
                               commit=False)
            store.log_event(self.db, kind="task_created", task_id=tid, title=title, by=HUMAN,
                            commit=False)
            for x in lives:
                if x["root"] is root:
                    tasks._log_join(self.db, tid, x)
                    if x["row"] is not None:
                        self.db.execute("UPDATE agents SET task_id=? WHERE name=?",
                                        (tid, x["name"]))
        return tid, True

    def _send_again(self, n: int, job: dict, seen: dict, text: str) -> None:
        """Get the text to an agent that started without it. Never starts a second one."""
        s = seen["started"] or {**seen["claims"][-1], "why": "its first start did not finish"}
        s = {"made": False, "closed": None, **s}
        name = s["name"]
        row = _own_row(self.db, self.key, n, name)
        if row is None:
            raise Plain(f"The record of {name} is gone, so your text cannot reach it.")
        keep = {k: s[k] for k in ("how", "why", "made", "closed")}
        task = row["task_id"]
        if job["blank"] or self.b._task_arrived(name, row["cwd"], row["task"],
                                                seen["claims"][-1]["at"]):
            return self.log(STARTED, job=n, name=name, task=task, arrived=True, **keep)
        if name not in self._alive():
            if not row["session_id"]:
                return self._new(n, job, seen, text, task=None if s["how"] == "new" else task,
                                 why=s["why"], made=s["made"])
            self.b.restore(name)
        self._message(n, job, name, task, text, say="brief", told=False, **keep)

    # -- undo --------------------------------------------------------------

    def undo(self, n: int) -> None:
        """Take one job back, within the time its line offers it."""
        with store.mutation(self.db):
            seen = read(self.db, self.id)["jobs"].get(n)
            s = seen and (seen["started"] or (seen["claims"] or [None])[-1])
            if not s or seen["state"] not in ("started", "undelivered") or s["how"] == "sent":
                raise ValueError("there is nothing to undo there")
            if store.now() > s["at"] + UNDO_FOR:
                raise ValueError("it started more than 10 minutes ago, so it can no longer be "
                                 "undone. Close the task, or write to its agent")
            self.log(UNDOING, commit=False, job=n, pid=os.getpid())
        s = {"made": False, "closed": None, "message": None, "brought_back": False, **s}
        line, links = (self._undo_message(s), []) if s["how"] == "message" \
            else self._undo_agent(n, s)
        self.log(UNDONE, job=n, line=line, links=links)
        if note := read(self.db, self.id)["asked"].get("later"):
            from . import later
            later.put_back(self.db, note["id"], self.id)

    def _undo_agent(self, n: int, s: dict) -> tuple[str, list[str]]:
        """-> what was done, and the pull requests that stay on GitHub."""
        name = s["name"]
        row = _own_row(self.db, self.key, n, name)
        if row is None:
            return f"{name} was already gone.", []
        task = row["task_id"]
        prs = [r["url"] for r in self.db.execute(
            "SELECT url FROM task_prs WHERE task_id=? AND (linked_by=? OR branch=?)",
            (task, name, row["branch"]))]
        others = [m for m in tasks.open_mains(tasks.members(self.db).get(task, []))
                  if m["name"] != name]
        if (s["how"] == "new" or s["made"]) and not others:
            tasks.close(self.b, task, me=HUMAN)
            said = f"Stopped {name} and closed its task."
        else:
            self.b.cleanup([name], force=True, me=HUMAN)
            self._close_again(task, s)
            said = f"Stopped {name}."
        kept = row["cwd"] and Path(row["cwd"]).is_dir() and self._remove(
            row["workspace"], row["cwd"])
        if kept:
            said += f" Its worktree was kept, because it has changes or is still in use: {kept}."
        return said, prs

    def _undo_message(self, s: dict) -> str:
        name = s["name"]
        unread = store.withdraw_message(self.db, s["message"])
        if s["brought_back"] and not self.db.execute(
                "SELECT 1 FROM messages WHERE to_agent=? AND from_agent=? AND id>?",
                (name, HUMAN, s["message"])).fetchone():
            row = store.get_agent(self.db, name)
            self.b.cleanup([name], force=True, me=HUMAN)
            self._close_again(s["task"], s)
            if unread:
                return f"{name} had not read your message. Closed it again."
            self._take_back(name, s["path"])
            return (f"{name} had read your message. Closed it again. Anything it changed is in "
                    f"{row['cwd']}.")
        if unread:
            return f"{name} had not read your message, so it never will."
        self._take_back(name, s["path"])
        self.b.ring_mail(name, by=HUMAN, answer=False)
        return f"{name} had read your message. Told it to disregard it and undo what it did."

    def _take_back(self, name: str, path: str) -> None:
        store.put_message(self.db, from_agent=HUMAN, to_agent=name, kind="tell",
                          body=self.b._say("request.undo", path=path))

    def _close_again(self, task: str, s: dict) -> None:
        """Put back the close that bringing an agent back, or adding one, took away."""
        if any(not m["closed"] for m in tasks.members(self.db).get(task, [])):
            return
        if s["made"]:
            tasks.close(self.b, task, me=HUMAN)
        elif s["closed"] and s["closed"][0]:
            self.db.execute("UPDATE tasks SET closed_at=?, closed_by=? WHERE id=?",
                            (*s["closed"], task))
            self.db.commit()


def known(checkout: Path, rid: str) -> bool:
    """Has the repo at `checkout` saved this request?"""
    db = store.connect(path=store.db_path(checkout), readonly=True)
    try:
        return read(db, rid)["asked"] is not None
    finally:
        db.close()
