"""What agents' saved conversations say about tokens, time, context and list price."""

import json
import os
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from switchboard import store, work_usage
from switchboard.work_usage import Call, Usage, list_price

M = 1e-6
PRICES = {
    "big": {"input_cost_per_token": 4 * M, "output_cost_per_token": 20 * M,
            "cache_creation_input_token_cost": 5 * M,
            "cache_creation_input_token_cost_above_1hr": 8 * M,
            "cache_read_input_token_cost": .2 * M, "fast": 2, "search": .01},
    "steps": {"input_cost_per_token": .1 * M, "input_cost_per_token_above_100k_tokens": .5 * M,
              "output_cost_per_token": .5 * M, "output_cost_per_token_above_100k_tokens": 2.5 * M,
              "cache_read_input_token_cost": .01 * M,
              "cache_read_input_token_cost_above_100k_tokens": .05 * M},
}


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


def answer(at, mid, out, model="big", **usage):
    return {"type": "assistant", "timestamp": stamp(at), "message": {
        "id": mid, "model": model, "usage": {"input_tokens": 10, "output_tokens": out, **usage}}}


def count(at, total, **last):
    return {"type": "event_msg", "timestamp": stamp(at), "payload": {
        "type": "token_count", "info": {"total_token_usage": {"total_tokens": total},
                                        "last_token_usage": last}}}


def save(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.writelines(json.dumps(r) + "\n" for r in records)


@pytest.fixture
def place(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps(PRICES))
    repo = SimpleNamespace(db_path=tmp_path / "store" / "state.db")
    agent = {"name": "worker-a", "created_at": 1, "session_id": "s1", "cwd": "/w"}
    return SimpleNamespace(repo=repo, prices=prices, agent=agent,
                           claude=store.transcript_dir("/w") / "s1.jsonl",
                           codex=tmp_path / "store" / "codex-homes" / "worker-a" / "sessions")


def test_claude_counts_a_message_once_and_added_bytes_equal_a_full_read(place):
    noon = datetime.now().replace(hour=12, minute=0, second=0).timestamp()
    usage = Usage(place.prices)
    save(place.claude, answer(noon, "m1", 1), answer(noon, "m1", 100, cache_read_input_tokens=50))
    usage.read(place.repo, [place.agent])
    last = json.dumps(answer(noon, "m2", 7, "unknown", cache_creation_input_tokens=30)) + "\n"
    with place.claude.open("a") as f:
        f.write(last[:40])
    usage.read(place.repo, [place.agent])
    with place.claude.open("a") as f:
        f.write(last[40:])
    save(place.claude, {"type": "system", "subtype": "turn_duration", "durationMs": 90_000,
                        "timestamp": stamp(noon)})
    save(place.claude.with_suffix("") / "subagents" / "agent-x.jsonl", answer(noon, "m3", 1000))
    got = usage.read(place.repo, [place.agent])
    assert got == Usage(place.prices).read(place.repo, [place.agent])
    a = got["worker-a", 1]
    assert (a["tool"], a["context"]) == ("claude", 40)
    [day] = a["days"].values()
    assert (day["tokens"], day["seconds"], day["missing"]) == (110 + 47 + 1010, 90, ["unknown"])
    assert day["cost"] == pytest.approx((20 * 4 + 1100 * 20 + 50 * .2) * M)


def test_codex_skips_a_repeated_count_and_another_agent_of_the_same_name(place):
    now = time.time()
    for session, out in (("s1", 5), ("s0", 900)):
        c = count(now, 105, input_tokens=100, cached_input_tokens=60,
                  cache_write_input_tokens=0, output_tokens=out)
        save(place.codex / "2026" / f"rollout-x-{session}.jsonl",
             {"type": "session_meta", "payload": {"id": session, "session_id": session}},
             {"type": "turn_context", "payload": {"model": "big"}}, c, c)
    a = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]
    assert (a["tool"], a["context"], a["recent"]) == ("codex", 100, 45)


def test_an_agent_with_no_conversation_has_no_numbers(place):
    a = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]
    assert a == {"tool": None, "context": None, "recent": None, "days": {}}


@pytest.mark.parametrize("call, dollars", [
    (Call(0, "big", input=1000, output=100, write=10, write_hour=1000, read=5000), .01505),
    (Call(0, "big", input=1000, output=100, searches=2, fast=True), .032),
    (Call(0, "steps", input=1000, output=100, read=99_000), .00114),
    (Call(0, "steps", input=1001, output=100, read=99_000), .0057005),
    (Call(0, "steps", input=1, tier="_priority"), None),
])
def test_list_price_of_one_answer(call, dollars):
    assert list_price(call, PRICES[call.model]) == (dollars and pytest.approx(dollars))


def test_the_price_list_is_asked_for_once_a_day_also_offline_and_after_a_restart(
        place, monkeypatch):
    tried = []

    def offline(*a, **k):
        tried.append(a)
        raise OSError("no internet")

    monkeypatch.setattr(work_usage.urllib.request, "urlopen", offline)
    monkeypatch.setattr(work_usage.threading, "Thread",
                        lambda target, daemon: SimpleNamespace(start=target))
    Usage(place.prices).read(place.repo, [])
    assert not tried
    os.utime(place.prices, (1, 1))
    for _ in range(2):
        usage = Usage(place.prices)
        usage.read(place.repo, [])
        usage.read(place.repo, [])
    assert len(tried) == 1 and usage.prices.table == PRICES
    new = place.prices.with_name("none.json")
    for _ in range(2):
        Usage(new).read(place.repo, [])
    assert len(tried) == 2


@pytest.mark.parametrize("text", ["{not json", "[]", '{"big": 3}', "\xff"])
def test_a_broken_price_file_costs_only_the_prices(place, text):
    place.prices.write_bytes(text.encode("latin-1"))
    save(place.claude, answer(time.time(), "m1", 5))
    a = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]
    [day] = a["days"].values()
    assert (day["tokens"], day["cost"], day["missing"]) == (15, None, [])


def test_time_is_the_main_session_only_while_tokens_include_an_overlapping_subagent(place):
    for name, at, seconds in (("s1", "12:01:00", 60), ("sub", "12:00:50", 40)):
        save(place.codex / f"rollout-x-{name}.jsonl",
             {"type": "session_meta", "payload": {"id": name, "session_id": "s1"}},
             count(datetime.fromisoformat("2026-01-02T12:00:30+00:00").timestamp(), 15,
                   input_tokens=10, output_tokens=5),
             {"type": "event_msg", "timestamp": f"2026-01-02T{at}Z",
              "payload": {"type": "task_complete", "duration_ms": seconds * 1000}})
    a = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]
    [day] = a["days"].values()
    assert (day["tokens"], day["seconds"]) == (30, 60)


def test_a_day_with_only_time_has_no_tokens(place):
    save(place.claude, {"type": "system", "subtype": "turn_duration", "durationMs": 2000,
                        "timestamp": "2026-01-02T12:00:00Z"})
    a = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]
    [day] = a["days"].values()
    assert day == {"tokens": None, "seconds": 2, "cost": None, "missing": [], "saved": None, "unsaved": []}


def test_an_answer_that_names_no_model_is_counted_and_said_to_be_unpriced(place):
    save(place.claude, answer(time.time(), "m1", 5, model=None))
    a = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]
    [day] = a["days"].values()
    assert (day["tokens"], day["cost"], day["missing"]) == (15, None, ["unknown model"])


def test_savings_count_returns_within_an_hour_of_a_ping_less_every_ping(place):
    noon = datetime.now().replace(hour=12, minute=0, second=0).timestamp() - 86400
    read = {"cache_read_input_tokens": 100_000}
    ping = {"type": "ping", "timestamp": stamp(noon + 3240), "model": "big", "usage": {
        "input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, **read}}
    save(place.claude, answer(noon, "m1", 1), answer(noon + 6000, "m2", 1, **read),
         answer(noon + 12000, "m3", 1, **read), answer(noon + 22000, "m4", 1, **read))
    save(place.repo.db_path.parent / "keepalive" / "s1.jsonl", ping,
         {**ping, "timestamp": stamp(noon + 15240)}, {**ping, "model": "unknown"})
    day, = Usage(place.prices).read(place.repo, [place.agent])["worker-a", 1]["days"].values()
    assert day["saved"] == pytest.approx(100_000 * (8 - .2) * M - 2 * 100_000 * .2 * M)
    assert day["unsaved"] == ["unknown"]
