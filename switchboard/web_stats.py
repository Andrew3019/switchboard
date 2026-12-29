"""Background readings for the web stats views."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta
from functools import lru_cache

from . import store, tasks
from .machine import Machine, Sampler
from .work_lines import Lines
from .work_usage import Usage


def _work(repo, usage: Usage, status: dict, since: int) -> dict:
    with closing(store.connect(path=repo.db_path, readonly=True)) as db:
        agents = [dict(r) for r in db.execute(
            "SELECT name, created_at, cwd, session_id, task_id, state, ended_at, pane_id FROM agents")]
        for a in agents:
            a["closed"] = tasks.pane_closed(a)
        past = {}
        for row in db.execute("SELECT task_id, payload FROM events WHERE kind IN (?, ?) "
                              "ORDER BY id", (tasks.JOINED, store.FORGOTTEN)):
            p = json.loads(row["payload"])
            if p.get("created_at"):
                key = p["name"], p["created_at"]
                past[key] = {**past.get(key, {}), **p, "closed": True, "task_id": row["task_id"]}
        for a in agents:
            past.pop((a["name"], a["created_at"]), None)
        agents.extend({"session_id": None, "cwd": None, **p} for p in past.values())
        for a in agents:
            a["past"] = store.past_sessions(db, a["name"], a["created_at"])
        known = {a["session_id"] for a in agents} | {
            p["session_id"] for a in agents for p in a["past"]}
        for row in db.execute(
                "SELECT d.agent AS name, json_extract(d.payload,'$.session_id') AS session_id, "
                "g.created_at, json_extract(g.payload,'$.cwd') AS cwd, g.task_id "
                "FROM events d JOIN events g ON g.id=(SELECT MAX(id) FROM events "
                "WHERE kind='delegate' AND agent=d.agent AND id<d.id) "
                "WHERE d.kind='done' AND d.created_at>=?", (since,)):
            if row["session_id"] and row["session_id"] not in known:
                agents.append({**dict(row), "closed": True})
                known.add(row["session_id"])
        waits = [list(r) for r in db.execute(
            "SELECT task_id, created_at, resolved_at FROM questions WHERE target=? "
            "AND resolved_at > ? AND created_at IS NOT NULL", (tasks.HUMAN, since))]

    totals = usage.read(repo, agents)
    rows = []
    for a in agents:
        name, at = a["name"], a["created_at"]
        reading = totals[name, at]
        if a["closed"] and not reading.get("days") and at and at < since:
            continue
        s = status.get(name) or {}
        rows.append({"name": name, "at": at, "task": a.get("task_id"),
                     "state": "Closed" if a["closed"] else s.get("display_state") or a["state"],
                     "closed": a["closed"], **reading})
    return {"agents": rows, "waits": waits}


@lru_cache(maxsize=1)
def _calendar(today: date) -> tuple[list[str], list[int]]:
    days = [today - timedelta(days=i) for i in reversed(range(30))]
    starts = [int(datetime.combine(d, datetime.min.time()).timestamp()) for d in days]
    return [d.isoformat() for d in days], starts


class Work:
    def __init__(self):
        self.usage = Usage()
        self.lines = Lines()
        self.sessions = Sampler(15, 120)
        self.diffs = Sampler(60, 300)

    def get(self, repos, status: dict, synced: dict) -> dict:
        days, starts = _calendar(date.today())

        def read():
            result = {}
            for r in repos:
                try:
                    result[r.id] = _work(r, self.usage, status.get(r.id, {}), starts[0])
                except (sqlite3.Error, OSError, RuntimeError):
                    continue
            return result

        def lines():
            result = {}
            for r in repos:
                try:
                    result[r.id] = self.lines.read(r, synced.get(r.id, {}).get("prs", []))
                except (sqlite3.Error, OSError, RuntimeError):
                    continue
            return result

        work, _ = self.sessions.get(read)
        changes, _ = self.diffs.get(lines)
        return {"days": days, "starts": starts,
                "agents": [{**a, "repo": rid} for rid, w in (work or {}).items()
                           for a in w["agents"]],
                "waits": {rid: w["waits"] for rid, w in (work or {}).items()},
                "lines": changes or {}, "loading": work is None or changes is None}


class Computer:
    def __init__(self, cache):
        self.cache = cache
        self.machine = Machine()
        self.wake = threading.Event()
        self.until = self.agents_until = 0.0
        self.latest = {}
        self.history = []

    def get(self, detailed: bool, agents: bool = False) -> dict:
        now = time.monotonic()
        if detailed:
            self.until = now + 3
        if agents:
            self.agents_until = now + 6
        if detailed or agents:
            self.wake.set()
        current = self.latest
        if not detailed:
            keys = ["name", "at", "pressure", "memory_used"]
            if agents:
                keys.append("agents")
            current = {k: current.get(k) for k in keys}
        return {**current, "history": self.history if detailed else []}

    def loop(self) -> None:
        next_line = next_detail = 0.0
        while True:
            self.wake.clear()
            now = time.monotonic()
            detailed = now < self.until
            active = detailed or now < self.agents_until
            if now >= (next_detail if active else next_line):
                first = "agents" not in self.latest
                reading = self.machine.read(list(self.cache.discovery.repos.values()),
                                            detailed=active, system=detailed)
                if active:
                    for a in reading["agents"]:
                        s = self.cache.status.get(a["repo"], {}).get(a["name"], {})
                        a["state"] = s.get("display_state")
                    next_detail = now + (1 if first else 5)
                if now >= next_line:
                    point = [reading[k] for k in ("at", "memory_used", "processor")]
                    self.history = [p for p in self.history if p[0] > point[0] - 3600] + [point]
                    next_line = now + 30
                self.latest = reading
            due = next_detail if active else next_line
            self.wake.wait(max(0, due - time.monotonic()))
