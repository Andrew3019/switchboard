"""Which process belongs to which agent, what a finished child's time counts for, and stopping."""

from __future__ import annotations

import signal
import sqlite3
from types import SimpleNamespace

import pytest

from switchboard import machine
from switchboard.machine import Identity, Proc

HERE, ELSEWHERE = "/run/herdr.sock", "/run/other/herdr.sock"


def proc(pid, parent=1, name="node", agent=None, pane=None, socket=None, start=None,
         spent=0.0, children=0.0):
    return Proc(pid, parent, start or pid, spent, children, 100,
                Identity(name, name, agent, pane, socket))


def test_a_finished_childs_time_counts_once():
    before = {1: proc(1, spent=5, children=10), 2: proc(2, parent=1, spent=3)}
    now = {1: proc(1, spent=5, children=14), 3: proc(3, parent=1, spent=2)}
    assert machine.spent_since(before, now) == {1: pytest.approx(1), 3: pytest.approx(2)}


def test_only_three_values_are_kept_of_an_environment_and_no_argument_that_can_be_a_secret():
    who = machine._identity("/opt/node", ["/opt/node", "--token=hunter2", "/srv/bench.js"],
                            [b"API_KEY=hunter2", b"SB_AGENT=worker-a", b"SB_AGENT_X=hunter2"])
    assert who == Identity("node", "node", "worker-a", None, None)
    title = machine._identity("/opt/node", ["npm exec server --api-key hunter2"], [])
    assert title.name == title.runs == "npm"
    simulator = machine._identity(
        "/Library/Developer/CoreSimulator/Volumes/iOS_22A/Library/Developer/CoreSimulator/Profiles/Runtimes/iOS 18.0.simruntime/Contents/Resources/RuntimeRoot/usr/libexec/launchd_sim",
        ["launchd_sim"], [])
    assert simulator.name == "iOS Simulator"
    docker, vendor, python = (machine._identity(p, [p], []) for p in (
        "/Applications/Docker.app/Contents/MacOS/com.docker.backend",
        "/Applications/Vendor/Player.app/Contents/MacOS/Player",
        "/Applications/Xcode.app/Contents/Developer/Library/Python.app/Contents/MacOS/Python"))
    assert (docker.app, vendor.app, python.app) == (True, True, False)
    assert machine._label(["curl", "https://x?key=hunter2"]) == "curl"
    assert machine._label(["npm", "run", "dev"]) == "npm run dev"
    assert machine._label(["/usr/bin/python3.11", "-m", "pytest", "-k", "x"]) == \
        "python3.11 -m pytest"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """A `Machine` over made-up processes, panes and one store. -> (machine, repos, killed)."""
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE agents (name, pane_id, state, ended_at)")
        db.executemany("INSERT INTO agents VALUES (?,?,?,?)", [
            ("open", "p1", "working", None), ("closed", None, "done", 50),
            ("lost", "p9", "working", None)])
        db.execute("CREATE TABLE events (kind, payload, created_at)")
        db.execute("INSERT INTO events VALUES ('agent_forgotten', '{\"name\": \"swept\"}', 70)")

    def connect(path, readonly):
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        return db

    monkeypatch.setattr(machine.store, "connect", connect)
    m, killed = machine.Machine(), []
    m.socket = HERE
    m.herdr = SimpleNamespace(binary="herdr", pane_ids=lambda: {"p1", "p2"})
    procs = [proc(10, name="herdr"), proc(11, 10, name="zsh"),
             proc(12, 11, name="claude", agent="open", pane="p1", socket=HERE),
             proc(13, 12, name="zsh"), proc(14, 13),
             proc(15, 10, name="zsh"),
             proc(20, agent="closed", pane="p5", socket=HERE), proc(21, 20),
             proc(30, agent="closed", pane="p5", socket=ELSEWHERE),
             proc(40, agent="lost", pane="p9", socket=HERE),
             proc(50, agent="closed", pane="p2", socket=HERE),
             proc(60, name="Browser"), proc(70, agent="closed", pane="p5")]
    m.os = SimpleNamespace(
        name="x", processes=lambda fresh=False: procs, memory=lambda: (1, 50.0, None), ticks=lambda: None,
        swap=lambda: None, window_server=lambda: None, system_times=lambda: None,
        began=lambda start: start, folder=lambda pid: None)
    monkeypatch.setattr(machine, "_worktrees", lambda: None)
    monkeypatch.setattr(machine, "_ports", lambda pids: {})

    def kill(pid, sig):
        killed.append((pid, sig))
        procs[:] = [p for p in procs if p.pid != pid]

    monkeypatch.setattr(machine.os, "kill", kill)
    return m, [SimpleNamespace(id="repo", db_path=path)], killed


def test_each_process_lands_in_one_row(fleet):
    m, repos, _ = fleet
    got = m.read(repos)
    assert {(a["name"], a["repo"], a["processes"], a["runs"]) for a in got["agents"]} == {
        ("open", "repo", 4, "node"), ("closed", None, 1, None)}
    assert {o["name"]: o["processes"] for o in got["others"]} == {
        machine.NO_AGENT: 1, machine.OTHER_SESSION: 2, machine.NO_PANE: 1, "herdr": 1,
        "Browser": 1}
    assert [(x["pid"], x["agent"], x["processes"], x["closed_at"]) for x in got["left"]] == [
        (20, "closed", 2, 50)]


def test_nothing_is_left_behind_when_neither_session_is_known(fleet):
    m, repos, killed = fleet
    m.socket, m.herdr.binary = None, "/nonexistent"
    assert m.read(repos)["left"] == []
    assert not m.stop(repos, [(70, 70)])["ok"]
    assert killed == []


def test_reported_done_in_a_moved_pane_is_not_left_running(fleet):
    m, repos, killed = fleet
    with sqlite3.connect(repos[0].db_path) as db:
        db.execute("UPDATE agents SET state='done', pane_id='p2', ended_at=50 WHERE name='open'")
    m.herdr.pane_ids = lambda: {"p2"}
    procs = m.os.processes()
    procs.append(proc(80, agent="open", pane="p1", socket=HERE))
    procs.append(proc(90, 11, agent="closed", pane="p1", socket=HERE))
    assert [x["pid"] for x in m.read(repos)["left"]] == [20]
    for pid in (12, 80, 90):
        assert not m.stop(repos, [(pid, pid)])["ok"]
    assert killed == []


def test_stop_ends_only_what_a_closed_agent_left_running(fleet):
    m, repos, killed = fleet
    for pid, start in ((20, 999), (30, 30), (40, 40), (50, 50), (60, 60), (70, 70), (12, 12), (99, 99)):
        assert not m.stop(repos, [(pid, start)])["ok"]
    panes, m.herdr.pane_ids = m.herdr.pane_ids, lambda: set()
    assert not m.stop(repos, [(20, 20)])["ok"]

    def reused_while_herdr_answers():
        procs[:] = [p._replace(start=999) if p.pid == 20 else p for p in procs]
        return panes()

    procs = m.os.processes()
    m.herdr.pane_ids = reused_while_herdr_answers
    assert not m.stop(repos, [(20, 20)])["ok"]
    procs[:] = [p._replace(start=20) if p.pid == 20 else p for p in procs]
    m.herdr.pane_ids = panes
    assert killed == []
    assert m.stop(repos, [(20, 20)]) == {"ok": True, "error": None}
    assert killed == [(20, signal.SIGTERM), (21, signal.SIGTERM)]


def test_a_script_that_restarts_its_program_is_one_row_and_is_stopped_first(fleet):
    """macOS hides a script's environment, so only what it runs names the agent.

    A person's own shell, which is not an orphan, is never part of a row.
    """
    m, repos, killed = fleet
    m.os.processes().extend([
        proc(102, 101, agent="closed", pane="p5", socket=HERE), proc(101, name="bash"),
        proc(103, 101, name="tail"),
        proc(112, 111, agent="swept", pane="p6", socket=HERE), proc(111, name="bash"),
        proc(121, 9, name="zsh"), proc(122, 121, agent="closed", pane="p5", socket=HERE)])
    left = m.read(repos)["left"]
    assert [(x["pid"], x["agent"], x["processes"], x["closed_at"]) for x in left] == [
        (101, "closed", 3, 50), (20, "closed", 2, 50), (111, "swept", 2, 70), (122, "closed", 1, 50)]
    assert m.stop(repos, [(101, 101), (111, 111)])["ok"]
    assert [pid for pid, _ in killed] == [101, 102, 103, 111, 112]
