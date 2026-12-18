"""A stand-in for `sb web` that serves the real built page against made-up tasks, for the demo video."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import mimetypes
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DIST = Path(__file__).resolve().parents[2] / "switchboard" / "web_dist"
REPO = "switchboard"
HERO = "t50"
HERO_TITLE = "Files tab with branch diffs and line comments"
HERO_TEXT = "Add a Files tab: show each branch's diff, and let me comment on lines and send the comments to the agent"
GH = "https://github.com/example/switchboard/pull/"
START = int(dt.datetime(2026, 12, 18, 14, 0).timestamp())
COOKIE = "demo_state"
MAIN = "worker-files-tab"
STAGES = ["Clarifying", "Investigating", "Building", "In review", "Merge ready", "Merging", "Done"]

ORIGINAL_DARK = {"you": "#6a98ff", "bg": "#1d1f23", "ok": "#5cc98a", "bad": "#ff8d80"}
ORIGINAL_LIGHT = {"you": "#1d5bff", "bg": "#ffffff", "ok": "#17753f", "bad": "#bd2618"}

T = lambda minutes: START + int(minutes * 60)
pr_url = lambda n: f"{GH}{n}"
task_hash = lambda tab=None, **q: f"#/task?repo={REPO}&id={HERO}" + (f"&tab={tab}" if tab else "") + "".join(f"&{k}={v}" for k, v in q.items())
pr_hash = lambda n, tab=None: f"#/pr?repo={REPO}&url={urllib.parse.quote(pr_url(n), safe='')}" + (f"&tab={tab}" if tab else "")

STATES = {
    "v2-track-busy": (-1, "#/track"),
    "v2-new-task": (-0.2, "#/activity?new=1"),
    "v2-created": (0.2, "#/activity?new=1"),
    "v2-research-panel": (9, task_hash()),
    "v2-question": (15, task_hash("decision", q=52)),
    "v2-picked": (15, task_hash("decision", q=52)),
    "v2-sent": (15, task_hash("decision", q=52)),
    "v2-agents-1": (9, "#/agents"),
    "v2-agents-2": (24, "#/agents"),
    "v2-agents-3": (52, "#/agents"),
    "v2-talk": (56, task_hash()),
    "v2-prs": (70, task_hash("pulls")),
    "v2-approve": (70, pr_hash(431, "decision")),
    "v2-merging": (70, pr_hash(431, "decision")),
    "v2-timeline": (92, task_hash("timeline")),
    "v2-track-1": (10, "#/track"),
    "v2-track-2": (47.5, "#/track"),
    "v2-track-3": (65, "#/track"),
    "v2-track-4": (92, "#/track"),
}
DRAFT = {"v2-new-task", "v2-created"}
NEEDS_START = {"v2-created"}
ACTIONS: dict[str, dict] = {}

# Minutes at which the other tasks step forward one column.
BOUNDS = [1, 25, 60, 85]
epoch_of = lambda m: sum(m >= b for b in BOUNDS)
epoch_at = lambda e: -95 if e == 0 else BOUNDS[e - 1]

# (name, parent, role, made, tool, about)
HERO_AGENTS = [
    (MAIN, None, "worker", 0, "claude", "Add a Files tab with branch diffs and line comments"),
    ("researcher-diff-viewer", MAIN, "researcher", 3.5, "claude", "Compare diff viewers for the Files tab"),
    ("worker-diff-api", MAIN, "worker", 20, "codex", "Serve each branch's diff from sb web"),
    ("worker-diff-view", MAIN, "worker", 20.5, "claude", "Show diffs in the Files tab"),
    ("worker-review-send", MAIN, "worker", 21, "codex", "Send line comments to the agent"),
    ("reviewer-diff-api", "worker-diff-api", "reviewer", 39, "claude", "Review the diff endpoint"),
    ("reviewer-diff-view", "worker-diff-view", "reviewer", 45, "codex", "Review the Files tab diff view"),
    ("reviewer-review-send", "worker-review-send", "reviewer", 48, "claude", "Review sending line comments"),
]

PRS = {
    431: {"title": "Serve each branch's diff", "worker": "worker-diff-api", "reviewer": "reviewer-diff-api",
          "made": 20, "opened": 38, "review": 39, "ask": 47, "fix": 51, "pass": 55, "ready": 58,
          "approved": 71, "merged": 74, "last": False,
          "head": "a41c9e2d7b3f5a6c8e0d1b2c3d4e5f6a7b8c9d0e", "files": 5, "added": 214, "removed": 18},
    432: {"title": "Show diffs in the Files tab", "worker": "worker-diff-view", "reviewer": "reviewer-diff-view",
          "made": 20.5, "opened": 44, "review": 45, "ask": 53, "fix": 57, "pass": 61, "ready": 63,
          "approved": 71.4, "merged": 76, "last": False,
          "head": "5be07f13c2a94d8e6f1a2b3c4d5e6f7a8b9c0d1e", "files": 8, "added": 362, "removed": 47},
    433: {"title": "Send line comments to the agent", "worker": "worker-review-send", "reviewer": "reviewer-review-send",
          "made": 21, "opened": 47, "review": 48, "ask": 56, "fix": 60, "pass": 64, "ready": 67,
          "approved": 71.8, "merged": 79, "last": True,
          "head": "c93d21a8f4e6b0d7c5a3e1f9b8d6c4a2e0f1b3d5", "files": 6, "added": 241, "removed": 22},
}
DONE_AT = 79
FIX_ASKS = {
    431: ("A renamed file comes back as a delete and an add. Pass `-M` to `git diff` so the Files tab shows one rename.",
          "Fixed in a41c9e2: renames come back as one entry, with a test."),
    432: ("Long lines push the comment button off screen. Wrap the code column, and keep the line numbers fixed.",
          "Fixed in 5be07f1: the code column wraps, numbers stay put."),
    433: ("Comments sent twice arrive twice. Send each comment once, keyed by file, line and text.",
          "Fixed in c93d21a: each comment has a key, and a resend skips it."),
}

QH = {
    "id": 52, "asker": "researcher-diff-viewer", "at": 14, "answered": 17,
    "body": "Which diff viewer: react-diff-view, about 40 KB and styled like sb web, or Monaco's diff editor, VS Code's look but about 2 MB?",
    "parts": {
        "about": "The diff viewer for the new Files tab, chosen before anyone builds it.",
        "context": "react-diff-view adds about 40 KB, draws with sb web's own CSS, and gives a click on each line, "
                   "which line comments need. Monaco's diff editor looks like VS Code and stays fast on huge files, "
                   "but adds about 2 MB to a page that is 372 KB today, and its line comments need custom widgets.",
        "blocked": "worker-files-tab starts the three builders after this.",
        "options": [
            {"label": "react-diff-view", "detail": "Small, looks like sb web, and line clicks come built in", "recommended": True},
            {"label": "Monaco diff editor", "detail": "VS Code's look and big-file speed, at about 2 MB", "recommended": False},
        ],
    },
}

# Other tasks. Each PR has its stage in each of the five phases; `stages` is for a task with no PR yet.
OTHERS = [
    {"id": "t44", "title": "Fix login race", "made": -26 * 60,
     "prs": [(418, "Retry the session refresh once", ["Building", "In review", "Merge ready", "Merging", "Done"])],
     "agents": [("worker-login-race", None, "worker", 0, None, "claude", "Fix the race between login and session refresh"),
                ("reviewer-login-race", "worker-login-race", "reviewer", 1, 3, "codex", "Review the login race fix")]},
    {"id": "t45", "title": "Docs refresh", "made": -21 * 60,
     "prs": [(419, "Refresh the README and the setup guide", ["In review", "Merge ready", "Merging", "Done", "Done"])],
     "agents": [("worker-docs-refresh", None, "worker", 0, None, "codex", "Refresh the README and the setup guide"),
                ("reviewer-docs-refresh", "worker-docs-refresh", "reviewer", 0, 1, "claude", "Review the docs refresh")]},
    {"id": "t46", "title": "Flaky CI retries", "made": -3 * 60, "stages": ["Investigating"],
     "prs": [(424, "Retry flaky CI jobs once, and report them", [None, "Building", "In review", "Merge ready", "Merge ready"])],
     "agents": [("researcher-ci-flakes", None, "researcher", 0, 2, "claude", "Find which CI jobs fail at random"),
                ("worker-ci-retries", "researcher-ci-flakes", "worker", 1, None, "claude", "Retry flaky CI jobs once"),
                ("reviewer-ci-retries", "worker-ci-retries", "reviewer", 2, 3, "codex", "Review the CI retries")]},
    {"id": "t47", "title": "Speed up sb web start", "made": -30 * 60,
     "prs": [(420, "Start sb web without waiting for GitHub", ["Merge ready", "Merging", "Done", "Done", "Done"])],
     "agents": [("worker-web-start", None, "worker", 0, None, "claude", "Start sb web without waiting for GitHub")]},
    {"id": "t48", "title": "Search old conversations", "made": -9 * 60,
     "prs": [(425, "Index conversations for search", ["Building", "In review", "Merge ready", "Merging", "Done"]),
             (426, "Search box in the Agent tab", ["Building", "Building", "In review", "Merge ready", "Merging"])],
     "agents": [("worker-search", None, "worker", 0, None, "claude", "Search old conversations"),
                ("worker-search-index", "worker-search", "worker", 0, None, "codex", "Index conversations for search"),
                ("worker-search-box", "worker-search", "worker", 0, None, "claude", "Search box in the Agent tab"),
                ("reviewer-search-index", "worker-search-index", "reviewer", 1, 3, "claude", "Review the conversation index"),
                ("reviewer-search-box", "worker-search-box", "reviewer", 2, 4, "codex", "Review the search box")]},
    {"id": "t49", "title": "Pin the terminal font", "made": -50, "stages": ["Clarifying", "Investigating"],
     "prs": [(427, "Pin the terminal font and size", [None, None, "Building", "In review", "In review"])],
     "agents": [("worker-terminal-font", None, "worker", 0, None, "claude", "Pin the terminal font"),
                ("reviewer-terminal-font", "worker-terminal-font", "reviewer", 3, None, "codex", "Review the pinned font")]},
]
OTHER_HEADS = {418: "7d2e1f0", 419: "e81a4c2", 420: "2b9f6d1", 424: "4c0a8e7", 425: "9e3b5a1", 426: "f16d2c8", 427: "38a7e05"}


def utc(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()


class World:
    """Everything the page can ask for, as it stands `m` minutes after the hero task began."""

    def __init__(self, name: str):
        self.name = name
        self.m = STATES[name][0]
        self.now = T(self.m)
        self.e = epoch_of(self.m)
        self.acts = ACTIONS.setdefault(name, {"answered": {}, "approved": {}, "started": None})
        self.hero = self.m >= 0 and (name not in NEEDS_START or self.acts["started"] is not None)
        self.finished = self.has(DONE_AT)

    def has(self, minute):
        return minute <= self.m

    # The hero task

    def approval(self, n):
        if n in self.acts["approved"]:
            return self.acts["approved"][n]
        p = PRS[n]
        return {"at": T(p["approved"]), "close": p["last"]} if self.has(p["approved"]) else None

    def pr_open(self, n):
        return self.hero and self.has(PRS[n]["opened"])

    def branch_stage(self, n):
        """The stage of PR `n`'s branch and when it was named, before and after the PR opened."""
        p = PRS[n]
        if self.has(p["merged"]):
            return "Done", T(p["merged"])
        if self.approval(n):
            return "Merging", self.approval(n)["at"]
        if self.has(p["ready"]):
            return "Merge ready", T(p["ready"])
        if self.has(p["review"]):
            return "In review", T(p["review"])
        if self.has(p["made"]):
            return "Building", T(p["made"] + 0.5)
        return None, None

    def question_open(self):
        return self.hero and self.has(QH["at"]) and not self.has(QH["answered"]) and QH["id"] not in self.acts["answered"]

    def q_state(self):
        if not self.has(QH["at"]):
            return None
        return "waiting" if self.question_open() else "answered"

    def hero_stage(self):
        if self.m < 3:
            return {"stage": "Clarifying", "at": T(0.5), "assumed": False, "counts": [], "latest": []}
        if self.m < 19:
            return {"stage": "Investigating", "at": T(3), "assumed": False, "counts": [], "latest": []}
        left = [(n, *self.branch_stage(n)) for n in PRS if self.branch_stage(n)[0] and not self.has(PRS[n]["merged"])]
        if not left:
            return {"stage": "Done", "at": T(DONE_AT), "assumed": False, "counts": [], "latest": []}
        left.sort(key=lambda x: x[2], reverse=True)
        bare = [{"stage": s, "at": at, "assumed": False} for _, s, at in left]
        seen = sorted({x["stage"] for x in bare}, key=STAGES.index, reverse=True)
        return {**bare[0], "counts": [{"stage": s, "n": sum(x["stage"] == s for x in bare)} for s in seen] if len(seen) > 1 else [],
                "latest": bare[:3] if len(bare) > 1 else []}

    def hero_agent(self, name):
        return next(a for a in HERO_AGENTS if a[0] == name)

    def closed_at(self, name):
        if name == "researcher-diff-viewer":
            return 30
        for p in PRS.values():
            if p["reviewer"] == name:
                return p["pass"] + 2
        return DONE_AT + 1

    def hero_herdr(self, name):
        """(herdr state, derived, finished) for a hero agent now."""
        m = self.m
        if name == MAIN:
            if m < 4 or 19 <= m < 22 or m >= 68:
                return "working", None, False
            return "idle", "waiting on child", False
        if name == "researcher-diff-viewer":
            if self.question_open():
                return "blocked", None, False
            return ("working", None, False) if m < 14 else ("idle", None, True)
        for n, p in PRS.items():
            if p["worker"] == name:
                if m < p["opened"] + 1 or p["ask"] <= m < p["fix"]:
                    return "working", None, False
                if m < p["pass"]:
                    return "idle", "waiting on child", False
                return ("working", None, False) if m < p["ready"] else ("idle", None, True)
            if p["reviewer"] == name:
                if m < p["ask"] or p["fix"] <= m < p["pass"]:
                    return "working", None, False
                return ("idle", None, False) if m < p["pass"] else ("idle", None, True)
        return "idle", None, False

    def hero_node(self, a):
        name, parent, role, made, _, about = a
        closed = self.has(self.closed_at(name))
        herdr, derived, finished = self.hero_herdr(name)
        q = None
        if name == QH["asker"] and self.question_open():
            q = {"id": QH["id"], "target": "human", "body": QH["body"], "created_at": T(QH["at"])}
        depth = 0 if parent is None else (1 if parent == MAIN else 2)
        return node(name, parent, depth, role, T(made), about, self.now - (20 if herdr == "working" else 260),
                    closed=closed, finished=finished or closed, herdr=None if closed else herdr, derived=derived, question=q,
                    done_at=T(self.closed_at(name)) if closed else None)

    def hero_nodes(self):
        return [self.hero_node(a) for a in HERO_AGENTS if self.has(a[3])] if self.hero else []

    def questions(self):
        if not self.question_open():
            return []
        return [{"id": QH["id"], "asker": QH["asker"], "target": "human", "body": QH["body"], "created_at": T(QH["at"]),
                 "escalated_at": None, "escalated_from": None, "last_reply_at": None, "parts": QH["parts"],
                 "task_id": HERO, "task_title": HERO_TITLE, "prs": [], "merge": False, "tree": []}]

    def hero_prs(self):
        out = []
        for n, p in PRS.items():
            if not self.pr_open(n):
                continue
            stage, at = self.branch_stage(n)
            merged = self.has(p["merged"])
            out.append(pr_row(n, p["title"], p["worker"], T(p["opened"]), stage, at, merged and T(p["merged"]),
                              (self.approval(n) or {}).get("at")))
        return out

    def hero_activity(self):
        if self.finished:
            return "finished"
        if self.questions() or any(p["stage"] == "Merge ready" for p in self.hero_prs()):
            return "needs you"
        return "working"

    def hero_row(self):
        items = self.timeline()
        rows = [r for x in items for r in (x["rows"] if x["kind"] == "branch" else [x])]
        newest = max(rows, key=lambda r: r["at"])
        return {
            "id": HERO, "title": HERO_TITLE, "created_at": T(0), "finished": self.finished,
            "finished_at": T(DONE_AT) if self.finished else None, "unchecked": False, "activity": self.hero_activity(),
            "prs": self.hero_prs(), "asking": len(self.questions()),
            "newest": {**{k: newest.get(k) for k in ("id", "at", "kind", "text", "more", "agent", "helper")},
                       "stage": None, "answer": None, "pr": None, "named": True},
            "stage": self.hero_stage(),
        }

    def row(self, i, minute, kind, text, agent, stage=None, now=False, state=None, more=None, pr=None):
        return {"id": i, "at": T(minute), "kind": kind, "text": text, "more": more, "agent": agent, "stage": stage,
                "now": now, "helper": agent not in (None, "human", MAIN), "state": state, "pr": pr}

    def loose_rows(self):
        r = self.row
        rows = [r(1, 0, "created", None, "human", more=HERO_TEXT),
                r(2, 0.5, "stage", "Reading what was asked", MAIN, "Clarifying", True)]
        if self.has(3):
            rows.append(r(3, 3, "stage", "Choosing a diff viewer before anyone builds", MAIN, "Investigating", True))
        if self.has(3.5):
            rows.append(r(4, 3.5, "update", "Started researcher-diff-viewer to compare diff viewers", MAIN))
        if self.has(QH["at"]):
            rows.append(r(5, QH["at"], "question", QH["body"], QH["asker"], state=self.q_state()))
        if self.has(19):
            rows.append(r(6, 19, "stage", "react-diff-view it is. Three branches, one pull request each", MAIN, "Building", True))
        if self.has(21):
            rows.append(r(7, 21, "update", "Handed out worker-diff-api, worker-diff-view and worker-review-send", MAIN))
        if self.finished:
            rows.append(r(8, DONE_AT, "event", "Task closed, because its last pull request merged", None))
        return [x for x in rows if x["at"] <= self.now]

    def merge_rows(self, n, i):
        a = self.approval(n)
        if not a:
            return []
        head = PRS[n]["head"][:7]
        at = (a["at"] - START) / 60
        rows = [self.row(i + 1, at, "event", f"sb is merging commit {head}", None, "Merging", True),
                self.row(i, at, "event", f"You approved merging commit {head}", None)]
        if self.has(PRS[n]["merged"]):
            rows.append(self.row(i + 2, PRS[n]["merged"], "stage", None, None, "Done", True))
        return rows

    def box(self, n):
        p = PRS[n]
        w, rv = p["worker"], p["reviewer"]
        link = {"url": pr_url(n), "title": p["title"], "number": n}
        ask, fix = FIX_ASKS[n]
        b = n * 100
        rows = [
            self.row(b + 1, p["made"], "made", w, w),
            self.row(b + 2, p["made"] + 0.5, "stage", f"Building: {PRS[n]['title'].lower()}", w, "Building", True),
            self.row(b + 3, p["opened"], "update", "Opened the pull request", w, pr=link),
            self.row(b + 4, p["review"], "stage", f"Handed to {rv}", w, "In review", True),
            self.row(b + 5, p["ask"], "update", f"Asked for a fix: {ask.split('.')[0]}", rv),
            self.row(b + 6, p["fix"], "update", fix, w),
            self.row(b + 7, p["pass"], "update", "Passed it after the fix", rv),
            self.row(b + 8, p["ready"], "stage", "Reviewed, and checks pass", w, "Merge ready", True, pr=link),
            *self.merge_rows(n, b + 9),
        ]
        stage, _ = self.branch_stage(n)
        merged = self.has(p["merged"])
        return {"id": b, "at": T(p["made"]), "kind": "branch", "branch": w, "made": True, "title": p["title"], "stage": stage,
                "pr": {**link, "state": "merged" if merged else "open", "ended_at": T(p["merged"]) if merged else None}
                if self.pr_open(n) else None,
                "rows": sorted([x for x in rows if x["at"] <= self.now], key=lambda x: (x["at"], x["id"]), reverse=True)}

    def timeline(self):
        if not self.hero:
            return []
        boxes = [self.box(n) for n in PRS if self.has(PRS[n]["made"])]
        boxes.sort(key=lambda x: max((r["at"] for r in x["rows"]), default=x["at"]), reverse=True)
        loose = sorted(self.loose_rows(), key=lambda x: x["at"], reverse=True)
        return boxes + [x for x in loose if x["kind"] != "created"] + [x for x in loose if x["kind"] == "created"]

    def hero_full(self):
        t = self.hero_row()
        return {**{k: v for k, v in t.items() if k not in ("asking", "newest")}, "nodes": self.hero_nodes(), "mains": [MAIN],
                "issues": [], "files": [{"target": "notes/diff-viewer.md", "title": "Diff viewers compared"}] if self.has(14) else [],
                "questions": self.questions(), "timeline": self.timeline(), "older": 0}

    # The other tasks

    def other_prs(self, o):
        out = []
        for n, title, stages in o["prs"]:
            stage = stages[self.e]
            if stage is None:
                continue
            first = next(i for i in range(self.e + 1) if stages[i] == stage)
            at = T(epoch_at(first) - 2)
            done = stage == "Done"
            workers = [a[0] for a in o["agents"] if a[2] == "worker" and a[1] is not None] or [o["agents"][0][0]]
            branch = workers[min(len(out), len(workers) - 1)]
            out.append(pr_row(n, title, branch, T(o["made"] + 40), stage, at, done and at, at if stage in ("Merging", "Done") else None))
        return out

    def other_finished(self, o):
        prs = self.other_prs(o)
        return bool(prs) and all(p["state"] == "merged" for p in prs)

    def other_stage(self, o):
        prs = [p for p in self.other_prs(o) if p["state"] == "open"]
        if not prs:
            if self.other_finished(o):
                at = max(p["ended_at"] for p in self.other_prs(o))
                return {"stage": "Done", "at": at, "assumed": False, "counts": [], "latest": []}
            st = o["stages"][min(self.e, len(o["stages"]) - 1)]
            first = next(i for i in range(self.e + 1) if o["stages"][min(i, len(o["stages"]) - 1)] == st)
            return {"stage": st, "at": T(epoch_at(first) - 2), "assumed": False, "counts": [], "latest": []}
        bare = sorted([{"stage": p["stage"], "at": p["stage_at"], "assumed": False} for p in prs], key=lambda x: x["at"], reverse=True)
        seen = sorted({x["stage"] for x in bare}, key=STAGES.index, reverse=True)
        return {**bare[0], "counts": [{"stage": s, "n": sum(x["stage"] == s for x in bare)} for s in seen] if len(seen) > 1 else [],
                "latest": bare[:3] if len(bare) > 1 else []}

    def other_nodes(self, o):
        out = []
        for name, parent, role, born, dies, tool, about in o["agents"]:
            if born > self.e:
                continue
            closed = dies is not None and dies <= self.e or self.other_finished(o)
            depth = 0 if parent is None else 1 + sum(1 for a in o["agents"] if a[0] == parent and a[1] is not None)
            ready = any(p["stage"] in ("Merge ready", "Merging") for p in self.other_prs(o))
            herdr = "idle" if ready and role == "worker" else "working"
            out.append(node(name, parent, depth, role, T(o["made"] + born * 30), about,
                            self.now - (40 if herdr == "working" else 600), closed=closed, finished=closed,
                            herdr=None if closed else herdr, derived=None, question=None,
                            done_at=T(epoch_at(dies)) if closed and dies is not None else None))
        return out

    def other_row(self, o):
        prs = self.other_prs(o)
        finished = self.other_finished(o)
        ready = any(p["stage"] == "Merge ready" and p["state"] == "open" for p in prs)
        stage = self.other_stage(o)
        return {"id": o["id"], "title": o["title"], "created_at": T(o["made"]), "finished": finished,
                "finished_at": stage["at"] if finished else None, "unchecked": False,
                "activity": "finished" if finished else "needs you" if ready else "working", "prs": prs, "asking": 0,
                "newest": {"id": 900 + int(o["id"][1:]), "at": self.now - 40 - 190 * OTHERS.index(o), "kind": "update", "text": f"Working on {o['title'].lower()}",
                           "more": None, "stage": None, "answer": None, "helper": False, "pr": None, "agent": o["agents"][0][0], "named": True},
                "stage": stage}

    def other_full(self, o):
        t = self.other_row(o)
        main = o["agents"][0][0]
        rows = [self.row(2, (t["stage"]["at"] - START) / 60, "stage", f"Working on {o['title'].lower()}", main, t["stage"]["stage"], True),
                self.row(1, o["made"], "created", None, "human", more=o["title"])]
        return {**{k: v for k, v in t.items() if k not in ("asking", "newest")}, "nodes": self.other_nodes(o), "mains": [main],
                "issues": [], "files": [], "questions": [], "timeline": rows, "older": 0}

    # The whole repo

    def tasks(self):
        out = [self.other_row(o) for o in OTHERS]
        if self.hero:
            out.append(self.hero_row())
        return out

    def trees(self):
        out = {o["id"]: self.other_nodes(o) for o in OTHERS if not self.other_finished(o)}
        if self.hero and not self.finished:
            out[HERO] = self.hero_nodes()
        return out

    def requests(self):
        s = self.acts["started"]
        if not s:
            return []
        return [{"id": s["id"], "at": s["at"], "text": s["text"], "by": None, "state": "done", "note": None, "can": [],
                 "jobs": [{"n": 0, "state": "started", "lead": f"Started a new task in {REPO}: ", "task": {"id": HERO, "title": HERO_TITLE},
                           "tail": "", "detail": f"Started {MAIN}.", "can": ["undo"], "undo_until": s["at"] + 60, "links": []}],
                 "question": None}]

    def state(self, agents=False):
        tasks = self.tasks()
        repo = {"working": sum(1 for t in tasks if t["activity"] == "working"), "id": REPO, "name": "switchboard",
                "checkout": "~/code/switchboard", "tasks": tasks, "no_task": [], "questions": self.questions(),
                "requests": self.requests(), "between": [], "stuck": [], "menus": [], "dispatchers": []}
        if agents:
            repo["trees"] = self.trees()
        return {"now": self.now, "herdr": {"running": True, "boot": 1, "inside": False, "agents": []}, "repos": [repo]}

    def find_agent(self, name):
        """(task row, node, every node of its task) for an agent of any task."""
        if self.hero:
            for n in self.hero_nodes():
                if n["name"] == name:
                    return self.hero_row(), n, self.hero_nodes()
        for o in OTHERS:
            for n in self.other_nodes(o):
                if n["name"] == name:
                    return self.other_row(o), n, self.other_nodes(o)
        return None

    def agent_page(self, name):
        got = self.find_agent(name)
        if not got:
            return 404, {"error": f"no agent {name}"}
        t, n, nodes = got
        return 200, {"now": self.now, "agent": {
            "name": name, "created_at": n["created_at"], "role": n["role"], "parent": n["parent"], "about": n["about"],
            "branch": name, "folder": n["folder"], "closed": n["closed"], "closed_at": n["done"] and n["done"]["at"],
            "deleted": False, "gone": False, "menu": False, "herdr": n["herdr"], "derived": n["derived"],
            "finished": n["finished"], "waiting": [], "can_return": True, "worktree_gone": False, "branch_left": True},
            "task": {k: t[k] for k in ("id", "title", "finished", "stage", "activity")},
            "nodes": nodes, "questions": [q for q in self.questions() if q["asker"] == name]}

    def conversation(self, name):
        talk = CONVERSATIONS.get(name)
        if talk is None:
            got = self.find_agent(name)
            made = (got[1]["created_at"] - START) / 60 if got else -60
            about = got[1]["about"] if got else name
            parent = got[1]["parent"] if got else None
            talk = [_talk(1, made, "user", **{"from": parent or "human", "text": about}),
                    _talk(2, made + 0.5, "agent", text="On it. Reading the code first.")]
        entries = [dict(x, at=T(x["at"])) for x in talk if self.has(x["at"])]
        return {"file": f"{name}.jsonl", "entries": entries, "start": 0, "end": len(entries)}

    def pull(self, url):
        n = int(url.rstrip("/").rsplit("/", 1)[-1])
        if n not in PRS or not self.pr_open(n):
            return None
        p = PRS[n]
        stage, at = self.branch_stage(n)
        merged = self.has(p["merged"])
        return {"now": self.now, "pull": {
            "url": url, "number": n, "title": p["title"], "state": "merged" if merged else "open",
            "ended_at": T(p["merged"]) if merged else None, "task": {"id": HERO, "title": HERO_TITLE},
            "ours": True, "stage": stage, "stage_at": at, "stage_assumed": False,
            "timeline": self.box(n)["rows"], "to": MAIN, "choices": [MAIN], "questions": [], **self.merge_state(n),
            "agent": self.hero_node(self.hero_agent(p["worker"])),
            "others": [x for x in self.hero_prs() if x["number"] != n]}}

    def merge_state(self, n):
        a = self.approval(n)
        if not a or self.has(PRS[n]["merged"]):
            return {"approval": None, "merging": None}
        head = PRS[n]["head"]
        return {"approval": {"at": a["at"], "head": head, "to": MAIN, "read": True},
                "merging": {"at": a["at"], "head": head, "by": "human", "to": MAIN}}

    def github(self, url):
        n = int(url.rstrip("/").rsplit("/", 1)[-1])
        if n not in PRS:
            return {"github": None, "at": self.now, "error": None, "missing": True}
        p = PRS[n]
        stage, _ = self.branch_stage(n)
        ready = stage in ("Merge ready", "Merging", "Done")
        merged = self.has(p["merged"])
        in_the_way = [f"Another pull request is open: {PRS[m]['title']}" for m in PRS
                      if m != n and self.pr_open(m) and not self.has(PRS[m]["merged"])]
        return {"github": {
            "number": n, "title": p["title"], "url": url, "state": "merged" if merged else "open",
            "ended_at": T(p["merged"]) if merged else None, "draft": False, "author": "switchboard-agent",
            "branch": p["worker"], "base": "main", "head": p["head"], "files": p["files"], "added": p["added"],
            "removed": p["removed"], "mergeable": "MERGEABLE",
            "checks": [{"name": "tests (ubuntu)", "result": "passing" if ready else "running", "url": None},
                       {"name": "tests (macOS)", "result": "passing" if ready else "running", "url": None},
                       {"name": "build web", "result": "passing", "url": None}],
            "comment": {"text": COMMENTS[n], "url": f"{url}#issuecomment-1"} if ready else None, "comment_error": None,
            "body": "", "commits": [T(p["opened"] - 5), T(p["fix"])]},
            "at": self.now - 40, "error": None, "missing": False,
            "closing": None if merged else {"in_the_way": in_the_way, "last": p["last"]}}

    def all_agents(self):
        """(name, task, tool, made minute, closed, state) for every agent that exists now."""
        out = []
        if self.hero:
            for a in HERO_AGENTS:
                if self.has(a[3]):
                    n = self.hero_node(a)
                    out.append((a[0], HERO, a[4], a[3], n["closed"], n["herdr"] or "idle"))
        for o in OTHERS:
            tools = {a[0]: a[5] for a in o["agents"]}
            for n in self.other_nodes(o):
                out.append((n["name"], o["id"], tools[n["name"]], (n["created_at"] - START) / 60, n["closed"], n["herdr"] or "idle"))
        return out

    def work(self):
        days = [(dt.date(2026, 12, 18) - dt.timedelta(days=29 - i)) for i in range(30)]
        starts = [int(dt.datetime.combine(d, dt.time()).timestamp()) for d in days]
        today = days[-1].isoformat()
        agents = []
        for name, task, tool, made, closed, state in self.all_agents():
            mins = max(1, min(self.m, 120) - max(made, -240))
            rate = 1 if tool == "claude" else 0.7
            agents.append({"name": name, "at": T(made), "repo": REPO, "task": task, "closed": closed,
                           "state": "closed" if closed else state, "tool": tool,
                           "context": int(38000 + mins * 900 * rate), "recent": int(mins * 9000 * rate),
                           "days": {today: {"seconds": int(mins * 60 * 0.7), "cost": round(mins * 0.05 * rate, 2),
                                            "tokens": int(mins * 9000 * rate), "missing": []}}})
        lines = {HERO: [{"url": pr_url(n), "lines": [[int(p["added"] * 0.7), int(p["removed"] * 0.8)],
                                                     [int(p["added"] * 0.3), int(p["removed"] * 0.2)], [0, 0]],
                         "merged": today if self.has(p["merged"]) else None}
                        for n, p in PRS.items() if self.pr_open(n)]}
        for o in OTHERS:
            lines[o["id"]] = [{"url": p["url"], "lines": [[120 + p["number"] % 7 * 30, 20], [40, 5], [0, 0]],
                               "merged": today if p["state"] == "merged" else None} for p in self.other_prs(o)]
        waits = [[HERO, T(QH["at"]), T(QH["answered"])]] if self.hero and self.has(QH["answered"]) else []
        return {"agents": agents, "starts": starts, "days": [d.isoformat() for d in days], "loading": False,
                "lines": {REPO: lines}, "waits": {REPO: waits}}

    def computer(self):
        live = [(name, tool) for name, _, tool, _, closed, _ in self.all_agents() if not closed]
        return {"name": "This Mac", "at": self.now, "memory_total": 64 * 2**30, "memory_used": 52, "pressure": "Normal",
                "processor": 24, "cores": 12, "history": [],
                "agents": [{"name": n, "memory": int(1.1e9 if tool == "claude" else 0.6e9), "processor": 3.0, "processes": 4,
                            "repo": REPO, "state": "working", "runs": "", "pane": f"p{i}"} for i, (n, tool) in enumerate(live)]}

    def limits(self):
        return {"now": self.now, "reading": False, "tools": [
            {"tool": "claude", "at": self.now - 60, "limits": [
                {"name": "5 hours", "percent": 38, "window": 18000, "resets_at": self.now + 3 * 3600},
                {"name": "Week", "percent": 27, "window": 604800, "resets_at": self.now + 4 * 86400}]},
            {"tool": "codex", "at": self.now - 60, "limits": [
                {"name": "5 hours", "percent": 24, "window": 18000, "resets_at": self.now + 3.5 * 3600},
                {"name": "Week", "percent": 15, "window": 604800, "resets_at": self.now + 5 * 86400}]}]}


def node(name, parent, depth, role, made, about, last, *, closed, finished, herdr, derived, question, done_at):
    return {"name": name, "parent": parent, "depth": depth, "role": role, "state": "done" if closed else "running",
            "derived": derived, "display": None, "gone": False, "finished": finished, "last_activity": last,
            "created_at": made, "branch": name, "about": about, "question": question,
            "done": {"text": "Reported", "at": done_at} if closed else None, "menu": False, "herdr": herdr,
            "folder": f"~/.worktrees/switchboard/{name}", "closed": closed, "deleted": False}


def pr_row(n, title, branch, opened, stage, at, ended, approved):
    return {"url": pr_url(n), "number": n, "title": title, "branch": branch, "draft": False, "review": "",
            "checks": "checks passing" if stage in ("Merge ready", "Merging", "Done") else "checks running",
            "created_at": utc(opened), "state": "merged" if ended else "open", "ended_at": ended or None,
            "unchecked": False, "stage": stage, "stage_at": at, "stage_assumed": False,
            "no_summary": stage not in ("Merge ready", "Merging", "Done"), "approved_at": approved}


def _talk(i, minute, kind, **rest):
    return {"id": f"e{i}", "at": minute, "kind": kind, **rest}


def _step(i, minute, tool, result="", **inp):
    return [_talk(i, minute, "step", step=f"s{i}", tool=tool, input=inp),
            _talk(f"{i}r", minute + 0.2, "result", step=f"s{i}", text=result)]


def _from(i, minute, who, text, msg=None):
    return _talk(i, minute, "user", **{"from": who, "text": text, **({"message": msg} if msg else {})})


def _worker_talk(n, view_steps):
    p = PRS[n]
    w, rv = p["worker"], p["reviewer"]
    ask, fix = FIX_ASKS[n]
    return [
        _from(1, p["made"], MAIN, f"{p['title']}. This branch is yours: open the pull request, "
                                  "and have an agent from the other vendor review it.", 700 + n),
        *_step(3, p["made"] + 1, "Read", "", file_path=view_steps[0]),
        *_step(4, p["made"] + 3, "Edit", "", file_path=view_steps[1]),
        *_step(5, p["made"] + 9, "Edit", "", file_path=view_steps[2]),
        *_step(6, p["opened"] - 3, "Bash", view_steps[3], command=view_steps[4]),
        *_step(7, p["opened"], "Bash", f"opened #{n}", command=f'gh pr create --title "{p["title"]}"'),
        _talk(8, p["opened"] + 0.5, "agent", text=f"#{n} is open. Asking **{rv}** to review it."),
        *_step(9, p["review"], "Bash", f"spawned {rv}",
               command=f'sb delegate "Review #{n}" --role reviewer --name {rv.split("-", 1)[1]}'),
        _from(10, p["ask"], rv, ask, 800 + n),
        *_step(11, p["ask"] + 0.5, "Read", "", file_path=view_steps[0]),
        *_step(12, p["ask"] + 1, "Edit", "", file_path=view_steps[1]),
        *_step(13, p["fix"] - 0.6, "Bash", view_steps[3], command=view_steps[4]),
        _talk(14, p["fix"], "agent", text=fix),
        *_step(15, p["fix"] + 0.2, "Bash", "sent", command=f'sb tell {rv} "{fix} Please re-read."'),
        _from(16, p["pass"], rv, "Read it again at the new head. It is right now, and the tests cover it. Passing it.", 900 + n),
        _talk(17, p["pass"] + 0.5, "agent", text=f"Review passed. Marking #{n} Merge ready once the checks finish, and telling {MAIN}."),
        *_step(18, p["ready"], "Bash", "sent", command=f'sb tell {MAIN} "#{n} is Merge ready"'),
    ]


def _reviewer_talk(n):
    p = PRS[n]
    w, rv = p["worker"], p["reviewer"]
    ask, fix = FIX_ASKS[n]
    return [
        _from(1, p["review"], w, f"Review #{n}, {p['title'].lower()}. Read it as a stranger would.", 750 + n),
        *_step(2, p["review"] + 0.5, "Bash", "", command=f"gh pr diff {n}"),
        *_step(3, p["review"] + 2, "Bash", "all passed", command="python -m pytest tests -x -q"),
        _talk(4, p["ask"] - 0.4, "agent", text=f"One real problem. {ask}"),
        *_step(5, p["ask"], "Bash", "sent", command=f'sb tell {w} "{ask}"'),
        _from(6, p["fix"] + 0.2, w, f"{fix} Please re-read.", 850 + n),
        *_step(7, p["fix"] + 1, "Bash", "", command=f"gh pr diff {n}"),
        _talk(8, p["pass"] - 0.3, "agent", text="The fix is right and tested. Passing it."),
        *_step(9, p["pass"], "Bash", "sent", command=f'sb tell {w} "Passed"'),
    ]


CONVERSATIONS = {
    MAIN: [
        _from(1, 0, "human", HERO_TEXT),
        _talk(2, 0.5, "agent", text="Three parts: the server serves a branch's diff, the page shows it, and line comments go back to the agent. "
                                    "The diff viewer decides how the page part is built, so that comes first."),
        *_step(3, 1, "Grep", "web/src/Workbench.tsx\nweb/src/Pull.tsx", pattern="tab|Files"),
        *_step(4, 3.5, "Bash", "spawned researcher-diff-viewer",
               command='sb delegate "Compare diff viewers for the Files tab" --role researcher --name diff-viewer'),
        _from(5, 18, "researcher-diff-viewer", "You chose react-diff-view. The comparison is in notes/diff-viewer.md.", 601),
        _talk(6, 19, "agent", text="Splitting the work into three branches, one pull request each, so they can be built and reviewed at once."),
        *_step(7, 20, "Bash", "spawned worker-diff-api", command='sb delegate "Serve each branch\'s diff" --role worker --name diff-api'),
        *_step(8, 20.5, "Bash", "spawned worker-diff-view", command='sb delegate "Show diffs in the Files tab" --role worker --name diff-view'),
        *_step(9, 21, "Bash", "spawned worker-review-send", command='sb delegate "Send line comments to the agent" --role worker --name review-send'),
        _talk(10, 21.5, "agent", text="**worker-diff-api** and **worker-review-send** run on Codex, **worker-diff-view** on Claude. "
                                      "Each one's reviewer comes from the other vendor."),
        _from(11, 58, "worker-diff-api", "#431 is Merge ready", 611),
        _from(12, 63, "worker-diff-view", "#432 is Merge ready", 612),
        _from(13, 67, "worker-review-send", "#433 is Merge ready", 613),
        _talk(14, 68, "agent", text="All three pull requests are reviewed and Merge ready. #433 is the task's last one."),
        *_step(15, 68.5, "Bash", "marked", command="sb done \"Files tab: diffs, line comments, sent to the agent\" --last"),
    ],
    "researcher-diff-viewer": [
        _from(1, 3.5, MAIN, "Compare diff viewers for a Files tab in sb web. It must take a click on a line, for comments. "
                            "Weigh size against how it looks.", 600),
        _talk(2, 4, "agent", text="Checking what sb web ships today, then the candidates."),
        *_step(3, 4.4, "Bash", "index.js 372 KB, index.css 31 KB", command="ls -lh switchboard/web_dist/assets"),
        *_step(4, 5, "WebSearch", "react-diff-view, diff2html, monaco-editor diff, CodeMirror merge", query="react diff viewer line comments"),
        *_step(5, 5.8, "Bash", "react-diff-view: 41.2 KB min+gz", command="npx bundle-phobia react-diff-view"),
        *_step(6, 6.4, "Bash", "monaco-editor: 2.1 MB min+gz", command="npx bundle-phobia monaco-editor"),
        _talk(7, 7, "agent", text="Two real options. **react-diff-view** is about 40 KB and has a click on every line. "
                                  "**Monaco's diff editor** looks like VS Code but is about 2 MB, five times the whole page."),
        *_step(8, 7.6, "Read", "", file_path="web/src/styles.css"),
        *_step(9, 8.2, "Grep", "web/src/Pull.tsx: 3 matches", pattern="diff|patch"),
        _talk(10, 8.8, "agent", text="react-diff-view draws plain HTML, so sb web's own CSS styles it. Writing the comparison down now."),
        _talk(11, 9.2, "step", step="s11", tool="Write", input={"file_path": "notes/diff-viewer.md"}),
        _talk("11r", 10, "result", step="s11", text="written"),
        _talk(12, 13.5, "agent", text="Size against look is a product call, so I'm asking rather than choosing."),
        *_step(13, 14, "Bash", "asked", command='sb ask human "Which diff viewer: react-diff-view or Monaco\'s diff editor?"'),
        _from(14, 17, "human", "react-diff-view"),
        *_step(15, 17.5, "Bash", "done", command='sb done "react-diff-view chosen. See notes/diff-viewer.md"'),
    ],
    "worker-diff-api": _worker_talk(431, ["switchboard/web.py",
                                          "switchboard/web.py", "tests/test_web.py", "14 passed",
                                          "python -m pytest tests/test_web.py -q"]),
    "worker-diff-view": _worker_talk(432, ["web/src/Workbench.tsx", "web/src/Files.tsx", "web/src/styles.css", "built",
                                           "npm run build"]),
    "worker-review-send": _worker_talk(433, ["web/src/Files.tsx", "switchboard/web.py", "tests/test_web.py", "9 passed",
                                             "python -m pytest tests/test_web.py -q -k comments"]),
    "reviewer-diff-api": _reviewer_talk(431),
    "reviewer-diff-view": _reviewer_talk(432),
    "reviewer-review-send": _reviewer_talk(433),
}

COMMENTS = {
    431: "## What changed\n- `GET /api/diff/<repo>?branch=` returns a branch's diff against main, file by file.\n"
         "- Renames come back as one entry.\n\n"
         "## Verified and reviewed\n- `pytest tests/test_web.py`: 15 passed.\n- reviewer-diff-api (Claude) read it at a41c9e2 and passed it.\n",
    432: "## What changed\n- A Files tab on each task and pull request, drawn with react-diff-view (41 KB).\n"
         "- Long lines wrap; line numbers stay put.\n\n"
         "## Verified and reviewed\n- `npm run build` clean, checked by hand in Chrome and Safari.\n"
         "- reviewer-diff-view (Codex) read it at 5be07f1 and passed it.\n",
    433: "## What changed\n- Click a line to comment. Comments collect, then go to the branch's agent as one message.\n"
         "- A resend skips comments already sent.\n\n"
         "## Verified and reviewed\n- `pytest -k comments`: 9 passed.\n- reviewer-review-send (Claude) read it at c93d21a and passed it.\n",
}

ICON = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"><rect width="16" height="16" rx="4" fill="#6a98ff"/>'
        b'<path d="M4 8h8M8 4v8" stroke="#fff" stroke-width="2"/></svg>')


def demo_page(name: str) -> bytes:
    """Sets the cookie, the dark theme and the page's stored choices, then opens the state's view."""
    ACTIONS.pop(name, None)
    store = {
        "sb:look": {"theme": "dark", "picks": {"light": ORIGINAL_LIGHT, "dark": ORIGINAL_DARK}},
        "sb:left": True, "sb:panel": True, "sb:agent-view": "conversation", "sb:inside-seen": True,
    }
    script = (
        "localStorage.clear();"
        f"for (const [k, v] of Object.entries({json.dumps(store)})) localStorage.setItem(k, JSON.stringify(v));"
        f"localStorage.setItem('sb:repo', {json.dumps(REPO)});"
        + (f"localStorage.setItem('sb:{REPO}:new', {json.dumps(HERO_TEXT)});" if name in DRAFT else "")
        + f"document.cookie = '{COOKIE}={name}; path=/';"
        f"location.replace('/{REPO}' + {json.dumps(STATES[name][1])});"
    )
    return f"<!doctype html><meta charset=utf-8><script>{script}</script>".encode()


class Handler(BaseHTTPRequestHandler):
    default = "v2-track-busy"

    def log_message(self, *args):
        pass

    def send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, code, data):
        self.send(code, json.dumps(data).encode(), "application/json")

    def world(self) -> World:
        cookies = dict(c.strip().split("=", 1) for c in (self.headers.get("Cookie") or "").split(";") if "=" in c)
        name = cookies.get(COOKIE)
        return World(name if name in STATES else self.default)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/")]
        if parts[0] == "demo" and len(parts) == 2 and parts[1] in STATES:
            return self.send(200, demo_page(parts[1]), "text/html")
        if parts[0] == "demo":
            links = "".join(f'<li><a href="/demo/{n}">{n}</a></li>' for n in STATES)
            return self.send(200, f"<!doctype html><ul>{links}</ul>".encode(), "text/html")
        if parts[0] != "api":
            return self.static(url.path)
        w = self.world()
        if url.path == "/api/state":
            return self.json(200, w.state(agents=q.get("agents", [None])[0] == REPO))
        if parts[1] == "icon":
            return self.send(200, ICON, "image/svg+xml")
        if parts[1] == "task" and len(parts) == 4:
            other = next((o for o in OTHERS if o["id"] == parts[3]), None)
            if other:
                return self.json(200, {"now": w.now, "task": w.other_full(other)})
            if parts[3] != HERO or not w.hero:
                return self.json(404, {"error": "no such task"})
            return self.json(200, {"now": w.now, "task": w.hero_full()})
        if parts[1] == "agent" and len(parts) == 4:
            return self.json(*w.agent_page(parts[3]))
        if parts[1] == "agent" and len(parts) == 5:
            return self.json(200, w.conversation(parts[3]))
        if parts[1] == "pr" and len(parts) == 4:
            return self.json(200, w.github(q.get("url", [""])[0]))
        if parts[1] == "pr":
            got = w.pull(q.get("url", [""])[0])
            return self.json(404, {"error": "no such pull request"}) if got is None else self.json(200, got)
        if url.path == "/api/work":
            return self.json(200, w.work())
        if url.path == "/api/computer":
            return self.json(200, w.computer())
        if url.path == "/api/limits":
            return self.json(200, w.limits())
        if url.path == "/api/terminals":
            return self.json(200, {"terminals": []})
        if url.path == "/api/repos":
            return self.json(200, {"near": []})
        if url.path == "/api/find":
            return self.json(200, {"repos": [], "files": [], "prs": [], "issues": []})
        return self.json(200, {})

    do_HEAD = do_GET

    def do_POST(self):
        """Starting the task, answering and approving merges change what the API says next, as `sb` would."""
        parts = [urllib.parse.unquote(p) for p in urllib.parse.urlsplit(self.path).path.strip("/").split("/")]
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        w = self.world()
        if parts[:2] == ["api", "new"] and parts[4:] == ["start"]:
            w.acts["started"] = {"id": parts[3], "at": w.now, "text": body.get("text", "")}
        if parts[:2] == ["api", "q"] and parts[4:] in (["answer"], ["resolve"]):
            w.acts["answered"][int(parts[3])] = w.now
        if parts[:2] == ["api", "task"] and parts[3:] == ["pr", "approve"]:
            n = int(body["url"].rstrip("/").rsplit("/", 1)[-1])
            w.acts["approved"][n] = {"at": w.now, "close": body.get("close") is True}
        self.json(200, {"ok": True, "error": None, "result": {}})

    def static(self, path):
        rel = path.lstrip("/") or "index.html"
        f = (DIST / rel).resolve()
        if not f.is_relative_to(DIST.resolve()) or not f.is_file():
            f = DIST / "index.html"
        self.send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--state", default=Handler.default, choices=list(STATES),
                    help="what the API answers when the browser has no demo_state cookie")
    args = ap.parse_args()
    Handler.default = args.state
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"http://127.0.0.1:{args.port}/demo  (states: {', '.join(STATES)})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
