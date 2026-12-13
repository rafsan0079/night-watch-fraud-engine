"""Turns the desk's spoken English rules into exact compiled rules.

Each enabled rule text is compiled by Claude into the condition language of
Rule Language §1.1, then strictly validated. Results are cached by text (in
memory and on disk), so a text that has been seen once always compiles the
same way. Two samples are drawn per new text; if they disagree, a third
breaks the tie (majority vote), which removes most one-off misreadings.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path

from .engine import CompiledRuleset
from .keywords import ALL_KEYWORDS
from .parser import parse_rule

log = logging.getLogger("nightwatch.compiler")

MODEL = os.environ.get("NW_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("NW_EFFORT", "low")
SAMPLES = int(os.environ.get("NW_SAMPLES", "2"))
USE_PARSER = os.environ.get("NW_PARSER", "1") != "0"
CACHE_PATH = Path(os.environ.get("NW_CACHE", Path(__file__).resolve().parent.parent / "data" / "compiled_cache.json"))
SEED_PATH = Path(__file__).resolve().parent / "seed_cache.json"

OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}


class CompileError(Exception):
    pass


SYSTEM_PROMPT = r"""You translate one spoken bank fraud rule into an exact compiled rule. You are a precise compiler, not an analyst: encode exactly what the text says, nothing more, nothing less, even if it looks like a mistake.

# Output
Reply with ONLY one JSON object, no prose, no code fence:
{"when": <condition>, "decision": "APPROVE"|"HOLD"|"DECLINE", "reason": <reason>, "freeze": true|false, "stop": true|false}

condition := {"fact": <keyword>, "op": <op>, "value": <value>}
           | {"all": [condition, ...]} | {"any": [condition, ...]} | {"not": condition}

reason: "ACCOUNT_TAKEOVER" ("as an account takeover"), "MULE_ACTIVITY" ("as mule activity"), "SOCIAL_ENGINEERING_SCAM" ("as a social engineering scam"), "CARD_TESTING" ("as card testing"), "DORMANT_REACTIVATION" ("as a dormant reactivation"), "NONE" ("with no fraud reason").
decision: "approve it" -> APPROVE, "hold it (for the analysts)" -> HOLD, "decline it" -> DECLINE.
freeze: true only if the text says "freeze the account"; otherwise false.
stop: true for "don't check any further rules"; false for "keep checking the rest".

# Operators
eq / neq: "equals", "is" / "is not equal to", "is something other than". Value has the fact's JSON type unless the text names another type ("the number 1", "the string \"7000\"") - then use exactly that type (1 is a number, "7000" a string, true a boolean).
gte: "X or more", "at least X". lte: "X or less", "no more than X". gt: "more than X". lt: "less than X".
in: "is one of ...". not_in: "is none of ..." (also for one element). Keep every element, in order. An empty list stays [].
contains_any: "contains any of these, ignoring case: ...". Value is a list of strings.
is_missing: "is missing or null". Use "value": null.
not: "it is not the case that ..." wraps exactly the group it covers.
Grouping: "both ... and ...", "all of these", "N things", "when A, B and C come together" -> all. "either ... or ...", "any one of these" -> any. Respect the nesting exactly. "all of an empty list of conditions" -> {"all": []}; "any of an empty list" -> {"any": []}.
Quoted values are copied exactly (case, spacing, Bangla). Numbers are copied exactly as digits (whole numbers, may be negative or large).
Enum values said in plain words map to the exact enum: rails NPSB, BEFTN, RTGS, INTERNAL; segments STUDENT, SALARIED, BUSINESS, ELDERLY ("elderly customers"), EXPAT_FAMILY, GENERAL; age bands "18-25", "26-35", "36-45", "46-59", "60+" ("aged 60 or more" -> "60+"); entry modes ONLINE, POS ("at a point of sale"); verdicts FRAUD, LEGIT; event types (below).

# Keywords (facts). Use exactly these names.
## Event fields (fields of the current event)
event.type (one of: LOGIN login, DEVICE_CHANGE device change, SIM_SWAP SIM swap, PASSWORD_RESET password reset, BENEFICIARY_ADD beneficiary add, TRANSFER transfer, MFS_CASHOUT MFS cash-out, CARD_TXN card payment, BILL_PAY bill payment, SALARY_CREDIT salary credit, REMITTANCE_IN incoming remittance, ANALYST_VERDICT analyst verdict)
event.amount (amount in Taka) | event.account_id (customer's own account) | event.customer.id
event.customer.segment | event.customer.age_band | event.customer.account_age_days (days since account opened)
event.customer.last_active_days (days since last active before tonight) | event.customer.avg_monthly_out (average monthly outgoing amount)
event.customer.home_geo (usual city/district) | event.geo (where this event was made) | event.device_id (device used)
event.rail (transfer rail) | event.memo (free text the customer wrote) | event.counterparty.account_id (payee's account)
event.counterparty.bank | event.counterparty.name | event.counterparty.first_seen (date first paid this payee, or null)
event.agent_id (MFS agent) | event.card_id | event.merchant.id | event.merchant.category (what the merchant sells)
event.merchant.country | event.entry_mode (ONLINE/POS) | event.biller_category (kind of bill) | event.source (who paid the salary)
event.source_country (where the remittance came from) | event.success (whether login worked) | event.old_device_id | event.new_device_id
event.method (how the password was reset) | event.beneficiary.account_id | event.beneficiary.bank | event.beneficiary.name
event.ref_seq | event.verdict

## Built-in facts
account.balance: what the customer could still spend from the account just before this event (available balance).
txn.hour: hour on a Dhaka clock when it happened, 0-23.
txn.geo_is_home: whether the event's place is exactly the customer's home place (boolean).
txn.amount_pct_of_monthly_avg: the amount as a whole percentage of the customer's average monthly outgoing amount.
counterparty.is_new: whether it is a transfer to a payee this customer has never paid before (boolean). "a payee they have never paid before" -> {"fact":"counterparty.is_new","op":"eq","value":true}.
counterparty.first_seen_days: how many days ago (Dhaka calendar) the customer first paid this payee.
counterparty.confirmed_fraud: whether the bank's analysts have confirmed this payee as a fraudster (boolean).
counterparty.mins_since_beneficiary_add: full minutes since this customer last added this payee as a beneficiary.

## Features (computed from tonight's history). "outgoing payments" always means transfers, MFS cash-outs, card payments or bill payments.
"before this one/event" = the current event does NOT count. "including this one" / "counting this one" = the current event also counts. Choose the keyword whose measure, event kinds, shared key, window and inclusion ALL match.
f.agents_90m: number of different MFS agents among MFS cash-outs from the same account in the 90 minutes before this event, current event also counts.
f.bills_20m: number of bill payments from the same account in the 20 minutes before (current not counted).
f.card_30m / f.card_txn_15m / f.card_count_10m / f.card_cnt_5m: number of card payments with the same card in the 30 / 15 / 10 / 5 minutes before (current not counted).
f.card_max_120m: largest amount among card payments with the same card in the 120 minutes before, current also counts.
f.card_max_30m: largest amount among card payments with the same card in the 30 minutes before (current not counted).
f.cash_count_60m: number of MFS cash-outs by the same CUSTOMER in the 60 minutes before (current not counted).
f.cash_max_45m: largest amount among MFS cash-outs from the same account in the 45 minutes before (current not counted).
f.cashouts_10m: number of MFS cash-outs from the same account in the 10 minutes before (current not counted).
f.cp_senders_30m: number of different sending accounts among transfers to the same payee account in the 30 minutes before, current also counts.
f.cust_amt_60m: sum of amounts over transfers or logins by the same customer in the 60 minutes before (current not counted).
f.dev_big_60m: number of transfers or MFS cash-outs from the same device with amount at least 10000 in the 60 minutes before (current not counted).
f.dev_fail_30m: number of failed logins on the same DEVICE in the 30 minutes before (current not counted).
f.dev_people_60m: number of different customers among logins or transfers on the same device in the 60 minutes before (current not counted).
f.devices_60m: number of different devices among logins by the same customer in the 60 minutes before (current not counted).
f.failed_25m, f.failed_logins_20m, f.failed_logins_30m, f.failed_logins_45m, f.failed_logins_60m: number of failed logins by the same CUSTOMER in the 25/20/30/45/60 minutes before (current not counted). No other windows exist.
f.last_memo: the memo of the latest earlier transfer from the same account.
f.last_out_memo: the memo of the latest earlier transfer or MFS cash-out from the same account.
f.last_reset_method: the method of the customer's latest earlier password reset.
f.mins_since_device_change: minutes since the customer's latest device change. "device changed N minutes ago or less" -> lte N.
f.mins_since_fail: minutes since the customer's latest failed login.
f.mins_since_login: minutes since the customer's latest successful login.
f.mins_since_out: minutes since the latest earlier outgoing payment from the same account.
f.mins_since_reset: minutes since the customer's latest password reset.
f.mins_since_sim_swap: minutes since the customer's latest SIM swap. "SIM was swapped 60 minutes ago or less" -> {"fact":"f.mins_since_sim_swap","op":"lte","value":60}.
f.new_device: the new device id of the customer's latest earlier device change.
f.out_cnt_60m: number of outgoing payments from the same account in the 60 minutes before (current not counted).
f.out_count_10m, f.out_count_15m, f.out_count_20m, f.out_count_25m, f.out_count_30m: number of outgoing payments from the same account in the 10/15/20/25/30 minutes before (current not counted). No other windows exist (60 is f.out_cnt_60m).
f.out_new_sum_90m: sum of amounts of transfers from the same account to payees never paid before, in the 90 minutes before (current not counted).
f.out_sum_30m_inc: sum of amounts of outgoing payments from the same account in the 30 minutes before, current ALSO counts.
f.out_sum_15m, f.out_sum_30m, f.out_sum_60m, f.out_sum_90m: sum of amounts of outgoing payments from the same account in the 15/30/60/90 minutes before (current not counted).
f.payers_60m: number of different sending accounts among transfers to the same payee account in the 60 minutes before, current NOT counted.
f.senders_15m: number of different sending accounts among transfers to the same payee account in the 15 minutes before, current also counts.
f.senders_to_cp_60m: number of different sending accounts among transfers to the same payee account in the 60 minutes before, current ALSO counts.
f.small_card_10m: number of card payments with the same card of amount at most 100 in the 10 minutes before (current not counted).
f.tr_max_60m: largest amount among transfers from the same account in the 60 minutes before (current not counted).

# Things the table does not define
A rule may on purpose mention something not defined above (a risk score, a window that does not exist such as failed logins in 50 minutes, outgoing payments counted per customer, ...). Never approximate it with a nearby keyword. Use the fact "UNDEFINED:<short description>" for that leaf, with the op and value as said.

# Example
Text: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
{"when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false,"stop":false}

Text: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
{"when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true,"stop":true}
"""


# ---------------------------------------------------------------- validation

def _validate_cond(c, depth=0):
    if depth > 8 or not isinstance(c, dict):
        raise CompileError("bad condition")
    keys = set(c)
    if keys == {"all"} or keys == {"any"}:
        kids = c.get("all", c.get("any"))
        if not isinstance(kids, list):
            raise CompileError("bad group")
        return {next(iter(keys)): [_validate_cond(k, depth + 1) for k in kids]}
    if keys == {"not"}:
        return {"not": _validate_cond(c["not"], depth + 1)}
    if "fact" not in c or "op" not in c:
        raise CompileError("bad leaf")
    fact, op, value = c["fact"], c["op"], c.get("value")
    if not isinstance(fact, str) or op not in OPS:
        raise CompileError(f"bad leaf {c}")
    if fact not in ALL_KEYWORDS and not fact.startswith("UNDEFINED"):
        # unknown names are legal (they read as missing) but a typo is not;
        # treat a near-keyword as a compile failure so it gets retried
        raise CompileError(f"unknown fact {fact}")
    value = _normalize_value(value)
    if op in ("gt", "gte", "lt", "lte") and type(value) is not int:
        raise CompileError("numeric op needs integer value")
    if op in ("in", "not_in", "contains_any") and not isinstance(value, list):
        raise CompileError("list op needs list")
    if op == "contains_any" and not all(isinstance(x, str) for x in value):
        raise CompileError("contains_any needs strings")
    if op == "is_missing":
        value = None
    return {"fact": fact, "op": op, "value": value}


def _normalize_value(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_normalize_value(x) for x in v]
    return v


def validate_compiled(obj) -> dict:
    if not isinstance(obj, dict):
        raise CompileError("not an object")
    if obj.get("decision") not in DECISIONS or obj.get("reason") not in REASONS:
        raise CompileError("bad outcome")
    if not isinstance(obj.get("stop"), bool):
        raise CompileError("bad stop")
    freeze = obj.get("freeze") is True and obj["decision"] == "DECLINE"
    return {"when": _validate_cond(obj.get("when")), "decision": obj["decision"],
            "reason": obj["reason"], "freeze": freeze, "stop": obj["stop"]}


def _extract_json(text: str):
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise CompileError("no JSON in reply")
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError as e:
        raise CompileError(f"bad JSON: {e}") from e


# ---------------------------------------------------------------- compiler

class Compiler:
    def __init__(self):
        self.cache: dict[str, dict] = {}
        self.inflight: dict[str, asyncio.Future] = {}
        self._client = None
        paths = [CACHE_PATH] if os.environ.get("NW_SEED") == "0" else [SEED_PATH, CACHE_PATH]
        for path in paths:
            try:
                self.cache.update(json.loads(path.read_text()))
            except FileNotFoundError:
                pass
            except Exception as e:  # noqa: BLE001
                log.warning("could not load cache %s: %s", path, e)

    @property
    def client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic(timeout=20.0, max_retries=2)
        return self._client

    def _persist(self):
        try:
            CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = CACHE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1))
            tmp.replace(CACHE_PATH)
        except Exception as e:  # noqa: BLE001
            log.warning("could not persist cache: %s", e)

    async def _sample(self, text: str) -> dict:
        resp = await self.client.beta.messages.create(
            model=MODEL,
            max_tokens=8000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": EFFORT},
            system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": f"Text: {json.dumps(text, ensure_ascii=False)}"}],
        )
        if resp.stop_reason == "refusal":
            raise CompileError("model refused")
        reply = "".join(b.text for b in resp.content if b.type == "text")
        return validate_compiled(_extract_json(reply))

    async def _sample_safe(self, text):
        for _ in range(2):
            try:
                return await self._sample(text)
            except CompileError as e:
                log.warning("compile sample rejected: %s", e)
        return None

    async def _compile_text(self, text: str) -> dict:
        samples = [s for s in await asyncio.gather(*(self._sample_safe(text) for _ in range(SAMPLES))) if s]
        if len(samples) >= 2 and _canon(samples[0]) != _canon(samples[1]):
            extra = await self._sample_safe(text)
            if extra:
                samples.append(extra)
        if not samples:
            raise CompileError("no valid compilation")
        counts: dict[str, list] = {}
        for s in samples:
            counts.setdefault(_canon(s), []).append(s)
        best = max(counts.values(), key=len)[0]
        return best

    async def compile_text(self, text: str) -> dict:
        if text in self.cache:
            return self.cache[text]
        if text in self.inflight:
            return await self.inflight[text]
        if USE_PARSER:
            parsed = parse_rule(text)
            if parsed is not None:
                result = validate_compiled(parsed)
                self.cache[text] = result
                log.info("parsed offline: %.60s...", text)
                return result
        fut = asyncio.get_running_loop().create_future()
        self.inflight[text] = fut
        try:
            log.info("offline parser declined, asking Claude: %.60s...", text)
            result = await self._compile_text(text)
            self.cache[text] = result
            self._persist()
            fut.set_result(result)
            return result
        except Exception as e:
            fut.set_exception(e)
            fut.exception()  # mark retrieved
            raise
        finally:
            self.inflight.pop(text, None)

    async def compile_ruleset(self, rs: dict, budget: float | None = None) -> "RulesetResult":
        """Compile every enabled rule, waiting at most `budget` seconds.

        Rules not finished in time (or that failed) are left out and listed in
        `missing`; unfinished ones keep compiling in the background (`rest`), so
        the caller can upgrade to the full ruleset once they land.
        """
        enabled = [r for r in rs["rules"] if r.get("enabled") is True]
        tasks = [asyncio.ensure_future(self.compile_text(r["text"])) for r in enabled]
        if tasks:
            await asyncio.wait(tasks, timeout=budget)
        rules, missing = [], []
        for r, t in zip(enabled, tasks):
            if t.done() and not t.cancelled() and t.exception() is None:
                c = t.result()
                rules.append({"id": r["id"], "priority": r["priority"], "when": c["when"],
                              "then": {"decision": c["decision"], "reason": c["reason"],
                                       "freeze": c["freeze"]},
                              "stop": c["stop"]})
            else:
                missing.append(r["id"])
                if t.done() and not t.cancelled():
                    log.error("rule %s did not compile: %s", r["id"], t.exception())
        unfinished = [t for t in tasks if not t.done()]
        rest = asyncio.gather(*unfinished, return_exceptions=True) if unfinished else None
        return RulesetResult(CompiledRuleset(rs.get("version", ""), rs["default"], rules),
                             missing, rest, len(enabled))


class RulesetResult:
    def __init__(self, ruleset: CompiledRuleset, missing: list, rest, n_enabled: int):
        self.ruleset = ruleset
        self.missing = missing      # ids of enabled rules left out
        self.rest = rest            # awaitable for rules still compiling, or None
        self.n_enabled = n_enabled

    @property
    def nothing_compiled(self) -> bool:
        return self.n_enabled > 0 and len(self.missing) == self.n_enabled


def _canon(c: dict) -> str:
    return json.dumps(c, sort_keys=True, ensure_ascii=False)
