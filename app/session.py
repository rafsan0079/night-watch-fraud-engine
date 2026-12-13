"""One simulated night: ordering, ledger, holds, freezes and decisions.

All state lives in one asyncio event loop, so there is no data race: events
of a night are processed strictly one at a time, in seq order, by a single
drain task. Rush-hour concurrency is therefore safe by construction.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os

from .engine import CompiledRuleset
from .keywords import fact_value
from .validation import MONEY_IN, MONEY_OUT, parse_ts

log = logging.getLogger("nightwatch.session")

# Max seconds a ruleset may spend compiling before money events go ahead.
# Compiling counts toward the 8 s limit of the requests waiting on it (§1.8);
# 1.5 s gap wait + 5 s compile + processing stays under 8 s.
COMPILE_BUDGET = float(os.environ.get("NW_COMPILE_BUDGET", "5.0"))

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}


def canon(ev: dict) -> str:
    """Payload identity for duplicate detection (received_at is network noise)."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True,
                      ensure_ascii=False)


class Session:
    def __init__(self, start: dict, compiler):
        cfg = start["config"]
        self.id = start["session_id"]
        self.compiler = compiler
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.capacity = cfg["hold_capacity_per_hour"]
        self.available = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.accounts = set(self.available)
        self.frozen: set = set()
        self.fraud_payees: set = set()
        self.history: list = []          # (event, epoch) of processed events, seq order
        self.records: dict = {}          # seq -> money-out record (for verdicts)
        self.holds_used: dict = {}       # "YYYY-MM-DDTHH" -> final HOLDs that hour

        seq = start["seq"]
        self.results = {seq: (200, ACK)}
        self.canons = {seq: canon(start)}
        self.pending: dict = {}          # seq -> (canon, future, event)
        self.next_seq = seq + 1
        self.draining = False
        self.timer_seq = None
        self.history.append((start, parse_ts(start["ts"]).timestamp()))
        self.rules_gen = 0
        self._set_rules(cfg["rules"], None)

    # ------------------------------------------------------------ rules
    def _set_rules(self, rs: dict, previous):
        """Start compiling a new ruleset; money events wait on self.rules_task."""
        self.rules_gen += 1
        self.rules_task = asyncio.ensure_future(self._compile(rs, previous, self.rules_gen))

    async def _compile(self, rs: dict, previous, gen: int):
        """Never takes longer than COMPILE_BUDGET, so waiting events stay under 8 s.

        * Everything compiled in time: the new ruleset.
        * Some rules late or failed: the new ruleset without them (closer to the
          desk's intent than the old ruleset); late ones are added when they land.
        * Nothing compiled: §1.8 — the previous ruleset stays (RULES_UPDATE), or
          the default only (SESSION_START).
        """
        version = rs.get("version", "")
        try:
            res = await self.compiler.compile_ruleset(rs, budget=COMPILE_BUDGET)
        except Exception as e:  # noqa: BLE001
            log.error("session %s: ruleset %s did not compile (%s)", self.id, version, e)
            res = None
        if res is not None and res.rest is not None:
            asyncio.ensure_future(self._upgrade(rs, res.rest, gen))
        if res is None or res.nothing_compiled:
            if previous is not None:
                return await previous
            return CompiledRuleset(version, rs["default"], [])
        if res.missing:
            log.warning("session %s: ruleset %s live without %s", self.id, version, res.missing)
        return res.ruleset

    async def _upgrade(self, rs: dict, rest, gen: int):
        await rest
        if gen != self.rules_gen:
            return  # a newer ruleset has replaced this one
        res = await self.compiler.compile_ruleset(rs, budget=COMPILE_BUDGET)  # all cached now
        if gen == self.rules_gen and not res.missing:
            log.info("session %s: ruleset %s now complete", self.id, rs.get("version"))
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(res.ruleset)
            self.rules_task = fut

    # ------------------------------------------------------------ ordering
    async def submit(self, ev: dict):
        seq, c = ev["seq"], canon(ev)
        if seq in self.results:
            if self.canons[seq] != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return self.results[seq]
        if seq in self.pending:
            if self.pending[seq][0] != c:
                return 409, {"error": "PAYLOAD_MISMATCH"}
            return await asyncio.shield(self.pending[seq][1])
        if seq < self.next_seq:
            return 409, {"error": "STALE_SEQ"}  # its slot was given up
        fut = asyncio.get_running_loop().create_future()
        self.pending[seq] = (c, fut, ev)
        self._kick()
        return await asyncio.shield(fut)

    def _kick(self):
        if not self.draining:
            self.draining = True
            asyncio.ensure_future(self._drain())

    async def _drain(self):
        try:
            while self.next_seq in self.pending:
                seq = self.next_seq
                c, fut, ev = self.pending[seq]
                try:
                    resp = await self._process(ev)
                except Exception:  # noqa: BLE001
                    log.exception("session %s seq %s failed", self.id, seq)
                    resp = (500, {"error": "INTERNAL"})
                self.results[seq] = resp
                self.canons[seq] = c
                del self.pending[seq]
                self.next_seq += 1
                if not fut.done():
                    fut.set_result(resp)
        finally:
            self.draining = False
        if self.pending and self.timer_seq != self.next_seq:
            self.timer_seq = self.next_seq
            asyncio.get_running_loop().call_later(self.gap, self._on_gap, self.next_seq)

    def _on_gap(self, seq: int):
        if self.draining:
            # a drain is about to run or running; check again shortly so the
            # give-up is never lost (otherwise the night could stall)
            asyncio.get_running_loop().call_later(0.02, self._on_gap, seq)
            return
        if self.next_seq == seq and seq not in self.pending:
            log.info("session %s: giving up seq %s", self.id, seq)
            self.next_seq += 1
            self._kick()

    # ------------------------------------------------------------ processing
    async def _process(self, ev: dict):
        typ = ev["type"]
        t = parse_ts(ev["ts"]).timestamp()
        try:
            if typ == "RULES_UPDATE":
                self._set_rules(ev["rules"], self.rules_task)
                return 200, ACK
            if typ == "ANALYST_VERDICT":
                self._verdict(ev)
                return 200, ACK
            if typ in MONEY_IN:
                acct = ev["account_id"]
                self.available[acct] += ev["amount"]
                return 200, {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [],
                             "actions": [], "balance_after": self.available[acct],
                             "explanation": f"Incoming {typ} of {ev['amount']} Taka credited."}
            if typ in MONEY_OUT:
                return 200, await self._money_out(ev, t)
            return 200, ACK
        finally:
            self.history.append((ev, t))

    def _credit_internal(self, ev: dict):
        if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
            dest = ev["counterparty"]["account_id"]
            if dest in self.available:
                self.available[dest] += ev["amount"]

    def _verdict(self, ev: dict):
        rec = self.records.get(ev["ref_seq"])
        if rec is None:
            return
        target = rec["event"]
        if rec["hold_open"]:
            rec["hold_open"] = False
            if ev["verdict"] == "FRAUD":
                self.available[target["account_id"]] += target["amount"]  # released
            else:
                self._credit_internal(target)  # captured
        if ev["verdict"] == "FRAUD" and target["type"] == "TRANSFER":
            self.fraud_payees.add(target["counterparty"]["account_id"])

    async def _money_out(self, ev: dict, t: float) -> dict:
        acct, amt, seq = ev["account_id"], ev["amount"], ev["seq"]
        rec = {"event": ev, "decision": None, "hold_open": False}
        self.records[seq] = rec

        def out(decision, reasons, matched=(), actions=(), facts=None, why=""):
            rec["decision"] = decision
            body = {"decision": decision, "reason_codes": list(reasons), "matched_rules": list(matched),
                    "actions": list(actions), "balance_after": self.available[acct], "explanation": why}
            if facts is not None:
                body["facts"] = facts
            return body

        if acct in self.frozen:
            return out("DECLINE", ["ACCOUNT_FROZEN"], why=f"Declined: account {acct} is frozen.")
        if self.available[acct] < amt:
            return out("DECLINE", ["INSUFFICIENT_FUNDS"],
                       why=f"Declined: available balance {self.available[acct]} is lower than {amt}.")

        rules = await self.rules_task
        memo: dict = {}

        def get(name):
            if name not in memo:
                memo[name] = fact_value(name, ev, t, ev["ts"], self)
            return memo[name]

        decision, reasons, matched, freeze = rules.run(get)
        facts = {n: get(n) for n in rules.reported_facts}
        note = ""
        if decision == "HOLD":
            bucket = ev["ts"][:13]
            if self.holds_used.get(bucket, 0) >= self.capacity:
                decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
                note = " Analyst hold capacity for this hour is used up, so it is approved."
            else:
                self.holds_used[bucket] = self.holds_used.get(bucket, 0) + 1
        actions = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": acct}]
            self.frozen.add(acct)

        if decision == "APPROVE":
            self.available[acct] -= amt
            self._credit_internal(ev)
        elif decision == "HOLD":
            self.available[acct] -= amt
            rec["hold_open"] = True

        fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        by = f"by {', '.join(matched)}" if matched else f"by default of ruleset {rules.version}"
        why = f"{decision} {by} ({', '.join(reasons)}); facts: {fact_txt or 'none'}.{note}"
        if actions:
            why += f" Account {acct} frozen."
        return out(decision, reasons, matched, actions, facts, why)
