"""End-to-end tests of /decide, run in-process. Rule texts are pre-seeded in the
compiler cache, so no model call is made."""
import asyncio
import itertools
from datetime import datetime, timedelta

import httpx
import pytest

from app import main

pytestmark = pytest.mark.asyncio
_ids = itertools.count()

CUST = {"id": "C-1", "segment": "SALARIED", "age_band": "26-35", "account_age_days": 100,
        "last_active_days": 1, "avg_monthly_out": 30000, "home_geo": "Dhaka"}
CUST2 = dict(CUST, id="C-2")


def rule(rid, prio, text, compiled, enabled=True):
    main.compiler.cache[text] = compiled
    return {"id": rid, "priority": prio, "enabled": enabled, "text": text}


def leaf(f, op, v):
    return {"fact": f, "op": op, "value": v}


def comp(when, decision, reason="NONE", freeze=False, stop=False):
    return {"when": when, "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


def ruleset(*rules, default=("APPROVE", "NONE")):
    return {"version": "T", "default": {"decision": default[0], "reason": default[1]}, "rules": list(rules)}


class Night:
    def __init__(self, client, rules, balances=None, capacity=5, gap_ms=300):
        self.c = client
        self.sid = f"T-{next(_ids)}"
        self.seq = 1
        self.minute = 0
        self.rules = rules
        self.balances = balances or {"A-1": ("C-1", 100000), "A-2": ("C-2", 5000)}
        self.capacity, self.gap = capacity, gap_ms

    def ts(self, minute):
        t = datetime(2026, 12, 10, 22, 0) + timedelta(minutes=minute)
        return t.strftime("%Y-%m-%dT%H:%M:%S+06:00")

    def ev(self, typ, minute=None, **fields):
        if minute is None:
            self.minute += 1
            minute = self.minute
        self.minute = minute
        self.seq += 1
        e = {"session_id": self.sid, "seq": self.seq, "type": typ, "ts": self.ts(minute),
             "received_at": self.ts(minute)}
        e.update(fields)
        return e

    async def start(self):
        e = {"session_id": self.sid, "seq": 1, "type": "SESSION_START", "ts": self.ts(0),
             "received_at": self.ts(0),
             "config": {"night_start": self.ts(0), "night_end": self.ts(300),
                        "hold_capacity_per_hour": self.capacity, "gap_timeout_ms": self.gap,
                        "accounts": [{"account_id": a, "customer_id": c, "balance": b}
                                     for a, (c, b) in self.balances.items()],
                        "rules": self.rules}}
        return await self.send(e)

    async def send(self, e):
        r = await self.c.post("/decide", json=e)
        return r.status_code, r.json()

    def transfer(self, amount, minute=None, cp="X-9", first_seen=None, rail="NPSB", acct="A-1",
                 cust=CUST, device="D-1", geo="Dhaka", memo=None):
        return self.ev("TRANSFER", minute, customer=cust, account_id=acct, amount=amount, rail=rail,
                       device_id=device, geo=geo, memo=memo,
                       counterparty={"account_id": cp, "bank": "B", "name": "N", "first_seen": first_seen})


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        yield c


# ---------------------------------------------------------------- validation
async def test_validation_errors(client):
    n = Night(client, ruleset())
    await n.start()
    r = await client.post("/decide", content=b"{not json")
    assert (r.status_code, r.json()) == (400, {"error": "MALFORMED_JSON"})
    r = await client.post("/decide", content=b"[1,2]")
    assert r.json() == {"error": "MALFORMED_JSON"}
    e = n.transfer(100); del e["rail"]
    assert await n.send(e) == (400, {"error": "MISSING_FIELD"})
    e = n.transfer(100); e["amount"] = 0
    assert await n.send(e) == (400, {"error": "INVALID_FIELD"})
    e = n.transfer(100); e["amount"] = 10.5
    assert await n.send(e) == (400, {"error": "INVALID_FIELD"})
    e = n.transfer(100, rail="SWIFT")
    assert await n.send(e) == (400, {"error": "INVALID_FIELD"})
    e = n.transfer(100); e["ts"] = "2026-12-10 22:00:00"
    assert await n.send(e) == (400, {"error": "INVALID_FIELD"})
    e = n.transfer(100); e["type"] = "WIRE"
    assert await n.send(e) == (400, {"error": "UNKNOWN_TYPE"})
    e = n.transfer(100); e["session_id"] = "nope"
    assert await n.send(e) == (400, {"error": "UNKNOWN_SESSION"})
    e = n.transfer(100, acct="A-404")
    assert await n.send(e) == (400, {"error": "UNKNOWN_ACCOUNT"})
    e = n.transfer(100, rail="INTERNAL", cp="A-404")
    assert await n.send(e) == (400, {"error": "UNKNOWN_ACCOUNT"})
    e = n.transfer(100); e["customer"] = dict(CUST); del e["customer"]["home_geo"]
    assert await n.send(e) == (400, {"error": "MISSING_FIELD"})
    # invalid events did not take a seq: n.seq advanced in the helper, so reset
    n.seq = 1
    s, b = await n.send(n.transfer(100))
    assert s == 200 and b["decision"] == "APPROVE" and b["balance_after"] == 99900


# ---------------------------------------------------------------- idempotency
async def test_duplicates_and_mismatch(client):
    t = "dup rule"
    n = Night(client, ruleset(rule("R1", 1, t, comp(leaf("event.amount", "gte", 500), "HOLD", "MULE_ACTIVITY"))))
    await n.start()
    e = n.transfer(600)
    first = await n.send(e)
    assert first[1]["decision"] == "HOLD", first
    dup = dict(e, received_at="2026-12-10T23:59:59+06:00")
    assert await n.send(dup) == first
    assert await n.send(dict(e, amount=700)) == (409, {"error": "PAYLOAD_MISMATCH"})
    # balance unchanged by duplicate
    s, b = await n.send(n.transfer(1))
    assert b["balance_after"] == 100000 - 600 - 1


# ---------------------------------------------------------------- ordering
async def test_out_of_order_and_gap(client):
    n = Night(client, ruleset(), gap_ms=300)
    await n.start()
    e2, e3, e4 = n.transfer(10), n.transfer(20), n.transfer(30)
    r4, r3, r2 = await asyncio.gather(n.send(e4), n.send(e3), n.send(e2))
    assert [r2[1]["balance_after"], r3[1]["balance_after"], r4[1]["balance_after"]] == [99990, 99970, 99940]
    # seq 5 lost; seq 6 must be processed after the gap timeout
    e5, e6 = n.transfer(1), n.transfer(2)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    s, b = await n.send(e6)
    assert loop.time() - t0 >= 0.29 and b["balance_after"] == 99938
    assert await n.send(e5) == (409, {"error": "STALE_SEQ"})


# ---------------------------------------------------------------- concurrency
async def test_rush_never_overdraws(client):
    n = Night(client, ruleset(), balances={"A-1": ("C-1", 1000)})
    await n.start()
    evs = [n.transfer(100) for _ in range(30)]
    res = await asyncio.gather(*(n.send(e) for e in reversed(evs)))
    decisions = sorted(b["decision"] for _, b in res)
    assert decisions.count("APPROVE") == 10 and decisions.count("DECLINE") == 20
    by_seq = {e["seq"]: r for e, r in zip(reversed(evs), res)}
    assert by_seq[evs[10]["seq"]][1]["reason_codes"] == ["INSUFFICIENT_FUNDS"]


# ---------------------------------------------------------------- bank mechanics
async def test_hold_capacity_verdicts_and_freeze(client):
    hold = rule("H", 10, "hold big", comp(leaf("event.amount", "gte", 1000), "HOLD", "MULE_ACTIVITY"))
    frz = rule("F", 5, "freeze fraud payee",
               comp(leaf("counterparty.confirmed_fraud", "eq", True), "DECLINE", "MULE_ACTIVITY", freeze=True, stop=True))
    n = Night(client, ruleset(hold, frz), capacity=1)
    await n.start()
    s, b1 = await n.send(n.transfer(1000, cp="X-1"))            # seq 2 HOLD
    assert b1["decision"] == "HOLD" and b1["balance_after"] == 99000
    s, b2 = await n.send(n.transfer(2000, cp="X-2"))            # capacity used up
    assert b2["decision"] == "APPROVE" and b2["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b2["matched_rules"] == ["H"] and b2["balance_after"] == 97000
    await n.send(n.ev("ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))   # release
    s, b = await n.send(n.transfer(1, cp="X-3"))
    assert b["balance_after"] == 97999
    await n.send(n.ev("ANALYST_VERDICT", ref_seq=2, verdict="FRAUD"))   # repeated: nothing
    s, b = await n.send(n.transfer(5, cp="X-1"))                # payee confirmed fraud
    assert b["decision"] == "DECLINE" and b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert b["matched_rules"] == ["F"] and b["facts"]["counterparty.confirmed_fraud"] is True
    s, b = await n.send(n.transfer(5, cp="X-3"))
    assert b["reason_codes"] == ["ACCOUNT_FROZEN"] and b["matched_rules"] == []
    s, b = await n.send(n.ev("SALARY_CREDIT", customer=CUST, account_id="A-1", amount=50, source="Co"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 97999 + 50


async def test_internal_transfer_and_legit_capture(client):
    hold = rule("H2", 10, "hold internal", comp(leaf("event.rail", "eq", "INTERNAL"), "HOLD", "NONE"))
    n = Night(client, ruleset(hold))
    await n.start()
    s, b = await n.send(n.transfer(1000, rail="INTERNAL", cp="A-2"))   # seq 2 held
    assert b["decision"] == "HOLD"
    await n.send(n.ev("ANALYST_VERDICT", ref_seq=2, verdict="LEGIT"))
    s, b = await n.send(n.ev("BILL_PAY", customer=CUST2, account_id="A-2", amount=6000, biller_category="GAS"))
    assert b["decision"] == "APPROVE" and b["balance_after"] == 0       # 5000 + 1000 credited


# ---------------------------------------------------------------- rules & features
async def test_rule_semantics_and_facts(client):
    rs = ruleset(
        rule("A", 20, "unknown fact negated",
             comp({"not": leaf("UNDEFINED:risk score", "gte", 1)}, "HOLD", "ACCOUNT_TAKEOVER")),
        rule("B", 10, "memo words",
             comp(leaf("event.memo", "contains_any", ["BONUS"]), "DECLINE", "SOCIAL_ENGINEERING_SCAM")),
        rule("C", 30, "neq on missing", comp(leaf("event.merchant.category", "neq", "X"), "DECLINE", "CARD_TESTING")),
        rule("D", 5, "disabled", comp({"all": []}, "DECLINE", "MULE_ACTIVITY"), enabled=False),
        rule("E", 40, "counts", comp({"all": [leaf("f.out_count_10m", "gte", 2), leaf("f.out_sum_30m_inc", "gte", 300),
                                             leaf("f.mins_since_out", "lte", 5), leaf("txn.geo_is_home", "eq", True),
                                             leaf("counterparty.is_new", "eq", 1)]}, "APPROVE", "NONE")),
    )
    n = Night(client, rs)
    await n.start()
    await n.send(n.transfer(100, minute=1))
    await n.send(n.transfer(100, minute=5))
    s, b = await n.send(n.transfer(100, minute=10, memo="Invest bonus now"))
    assert b["decision"] == "DECLINE" and b["matched_rules"] == ["B", "A"]
    assert b["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM", "ACCOUNT_TAKEOVER"]
    f = b["facts"]
    assert f["f.out_count_10m"] == 2 and f["f.out_sum_30m_inc"] == 300 and f["f.mins_since_out"] == 5
    assert f["txn.geo_is_home"] is True and f["counterparty.is_new"] is True
    assert "event.memo" not in f and "UNDEFINED:risk score" not in f


async def test_features_history_types(client):
    text = "sim swap & logins"
    rs = ruleset(rule("S", 1, text, comp({"all": [leaf("f.failed_logins_30m", "gte", 2),
                                                 leaf("f.mins_since_sim_swap", "lte", 10),
                                                 leaf("f.devices_60m", "gte", 2),
                                                 leaf("counterparty.mins_since_beneficiary_add", "lte", 3)]},
                                        "HOLD", "ACCOUNT_TAKEOVER")))
    n = Night(client, rs)
    await n.start()
    login = lambda dev, ok, m: n.ev("LOGIN", m, customer=CUST, device_id=dev, geo="Dhaka", success=ok)
    await n.send(login("D-1", False, 1))
    await n.send(login("D-2", False, 20))
    await n.send(login("D-2", True, 25))
    await n.send(n.ev("SIM_SWAP", 26, customer=CUST))
    await n.send(n.ev("BENEFICIARY_ADD", 28, customer=CUST,
                      beneficiary={"account_id": "X-7", "bank": "B", "name": "N"}))
    s, b = await n.send(n.transfer(50, minute=31, cp="X-7"))
    f = b["facts"]
    assert f == {"f.failed_logins_30m": 2, "f.mins_since_sim_swap": 5, "f.devices_60m": 2,
                 "counterparty.mins_since_beneficiary_add": 3}
    assert b["decision"] == "HOLD"
