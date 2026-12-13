"""Compile deadline, plus one test per spec point we rely on.

Each test names the section of the Problem Statement / Rule Language it pins.
"""
import asyncio

import pytest

from app import main, session
from app.compiler import CompileError
from test_service import CUST, Night, client, comp, leaf, rule, ruleset  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture
def slow_compiler(monkeypatch):
    """Texts starting with SLOW take `delay` s; texts starting with BAD fail."""
    real = main.compiler.compile_text
    state = {"delay": 1.0, "done": set()}

    async def fake(text):
        if text.startswith("SLOW"):
            if text not in state["done"]:  # like the real cache: slow only once
                await asyncio.sleep(state["delay"])
                state["done"].add(text)
            return main.compiler.cache[text]
        if text.startswith("BAD"):
            raise CompileError("cannot read")
        return await real(text)

    monkeypatch.setattr(main.compiler, "compile_text", fake)
    monkeypatch.setattr(session, "COMPILE_BUDGET", 0.3)
    return state


# ---------------------------------------------------------------- deadline (§5.1, §1.8: 8 s incl. compiling)
async def test_slow_rule_left_out_then_added(client, slow_compiler):
    fast = rule("FAST", 10, "fast rule", comp(leaf("event.amount", "gte", 500), "HOLD", "MULE_ACTIVITY"))
    slow = rule("SLOW", 5, "SLOW rule", comp(leaf("event.amount", "gte", 900), "DECLINE", "ACCOUNT_TAKEOVER",
                                             stop=True))
    n = Night(client, ruleset(fast, slow))
    await n.start()
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    s, b = await n.send(n.transfer(1000))
    assert loop.time() - t0 < 0.8, "answer must not wait for the slow rule"
    assert b["matched_rules"] == ["FAST"] and b["decision"] == "HOLD"
    await asyncio.sleep(1.0)  # slow rule lands, ruleset upgrades
    s, b = await n.send(n.transfer(1000))
    assert b["matched_rules"] == ["SLOW"] and b["decision"] == "DECLINE"


async def test_failed_update_keeps_previous_ruleset(client, slow_compiler):
    """Rule Language §1.8: after a failed RULES_UPDATE the previous ruleset stays."""
    old = rule("OLD", 1, "old rule", comp(leaf("event.amount", "gte", 1), "HOLD", "MULE_ACTIVITY"))
    n = Night(client, ruleset(old))
    await n.start()
    bad = {"id": "NEW", "priority": 1, "enabled": True, "text": "BAD unreadable"}
    s, b = await n.send(n.ev("RULES_UPDATE", rules=ruleset(bad)))
    assert (s, b["decision"]) == (200, "ACK")  # the expected answer is always the ACK
    s, b = await n.send(n.transfer(10))
    assert b["matched_rules"] == ["OLD"]


async def test_failed_start_uses_default_only(client, slow_compiler):
    """Rule Language §1.8: after a failed SESSION_START every event gets the default."""
    bad = {"id": "X", "priority": 1, "enabled": True, "text": "BAD unreadable"}
    n = Night(client, ruleset(bad, default=("HOLD", "NONE")))
    s, b = await n.start()
    assert b["decision"] == "ACK"
    s, b = await n.send(n.transfer(10))
    assert (b["decision"], b["matched_rules"], b["reason_codes"]) == ("HOLD", [], ["NONE"])


async def test_one_bad_rule_does_not_sink_the_update(client, slow_compiler):
    good = rule("GOOD", 2, "good rule", comp(leaf("event.amount", "gte", 1), "HOLD", "CARD_TESTING"))
    bad = {"id": "BADR", "priority": 1, "enabled": True, "text": "BAD unreadable"}
    n = Night(client, ruleset())
    await n.start()
    await n.send(n.ev("RULES_UPDATE", rules=ruleset(good, bad)))
    s, b = await n.send(n.transfer(10))
    assert b["matched_rules"] == ["GOOD"]


async def test_disabled_rule_never_compiled(client, slow_compiler):
    """Rule Language §1.2: enabled=false is skipped completely (even unreadable text)."""
    off = {"id": "OFF", "priority": 1, "enabled": False, "text": "BAD never read"}
    on = rule("ON", 2, "on rule", comp(leaf("event.amount", "gte", 1), "HOLD", "NONE"))
    n = Night(client, ruleset(off, on))
    await n.start()
    s, b = await n.send(n.transfer(10))
    assert b["matched_rules"] == ["ON"]


# ---------------------------------------------------------------- ordering (§6, §6.2)
async def test_gap_wait_is_bounded_in_a_rush(client):
    """A lost seq is given up after gap_timeout_ms even while later events keep arriving."""
    n = Night(client, ruleset(), gap_ms=300)
    await n.start()
    lost = n.transfer(1)
    later = [n.transfer(1) for _ in range(20)]
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    res = await asyncio.gather(*(n.send(e) for e in later))
    assert loop.time() - t0 < 1.5
    assert all(s == 200 for s, _ in res)
    assert await n.send(lost) == (409, {"error": "STALE_SEQ"})


async def test_duplicate_ignores_received_at_only(client):
    """§6: a duplicate is the same seq and payload; received_at is network timing (§7.2)."""
    n = Night(client, ruleset())
    await n.start()
    e = n.transfer(5)
    first = await n.send(e)
    assert await n.send(dict(e, received_at="2026-12-11T01:00:00+06:00")) == first
    assert await n.send(dict(e, ts="2026-12-10T22:30:00+06:00")) == (409, {"error": "PAYLOAD_MISMATCH"})


async def test_duplicate_repeats_first_answer_after_rules_change(client):
    """§6: answer a duplicate exactly as the first time, even if the rules changed."""
    r1 = rule("R1", 1, "r1 text", comp(leaf("event.amount", "gte", 1), "HOLD", "MULE_ACTIVITY"))
    n = Night(client, ruleset(r1))
    await n.start()
    e = n.transfer(10)
    first = await n.send(e)
    await n.send(n.ev("RULES_UPDATE", rules=ruleset()))
    assert await n.send(e) == first


# ---------------------------------------------------------------- engine (Rule Language §1.2, §10.2)
async def test_stop_rule_ends_evaluation_and_priority_ties_by_id(client):
    a = rule("B-2", 10, "tie b", comp(leaf("event.amount", "gte", 1), "HOLD", "MULE_ACTIVITY"))
    b = rule("A-1", 10, "tie a", comp(leaf("event.amount", "gte", 1), "HOLD", "CARD_TESTING", stop=True))
    c = rule("Z", 1, "first", comp(leaf("event.amount", "gte", 1), "APPROVE", "NONE"))
    n = Night(client, ruleset(a, b, c))
    await n.start()
    s, body = await n.send(n.transfer(10))
    assert body["matched_rules"] == ["Z", "A-1"]
    assert body["reason_codes"] == ["CARD_TESTING"]


async def test_hold_capacity_turns_hold_into_approve(client):
    """§10.2 step 5 and §10.3: capacity per Dhaka hour; matched_rules unchanged."""
    h = rule("H", 1, "cap hold", comp(leaf("event.amount", "gte", 1), "HOLD", "MULE_ACTIVITY"))
    n = Night(client, ruleset(h), capacity=1)
    await n.start()
    _, b1 = await n.send(n.transfer(10, minute=5))
    _, b2 = await n.send(n.transfer(10, minute=6))
    _, b3 = await n.send(n.transfer(10, minute=65))  # next hour: capacity is back
    assert b1["decision"] == "HOLD"
    assert (b2["decision"], b2["reason_codes"], b2["matched_rules"]) == ("APPROVE", ["HOLD_CAPACITY_EXCEEDED"], ["H"])
    assert b3["decision"] == "HOLD"


async def test_money_in_credits_frozen_account(client):
    """§10.1 / §10.5: money coming in is always credited, even into a frozen account."""
    f = rule("F", 1, "freeze it", comp(leaf("event.amount", "gte", 1), "DECLINE", "MULE_ACTIVITY", freeze=True,
                                       stop=True))
    n = Night(client, ruleset(f))
    await n.start()
    _, b = await n.send(n.transfer(10))
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    _, b = await n.send(n.ev("SALARY_CREDIT", customer=CUST, account_id="A-1", amount=500, source="ACME"))
    assert (b["decision"], b["balance_after"]) == ("APPROVE", 100500)
    _, b = await n.send(n.transfer(10))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
