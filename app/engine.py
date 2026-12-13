"""Condition evaluation and ruleset execution (Rule Language §1.2–1.4)."""
from __future__ import annotations

import unicodedata

from .keywords import ALL_KEYWORDS, EVENT_FIELDS

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def _num(v) -> bool:
    return type(v) is int


def _same(a, b) -> bool:
    return type(a) is type(b) and a == b


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(op: str, fact, value) -> bool:
    if op == "is_missing":
        return fact is None
    if fact is None:
        return False
    if op == "eq":
        return _same(fact, value)
    if op == "neq":
        return type(fact) is type(value) and fact != value
    if op in ("gt", "gte", "lt", "lte"):
        if not (_num(fact) and _num(value)):
            return False
        return {"gt": fact > value, "gte": fact >= value,
                "lt": fact < value, "lte": fact <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or isinstance(fact, (list, dict)):
            return False
        hit = any(_same(fact, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(fact, str) or not isinstance(value, list):
            return False
        f = _norm(fact)
        return any(isinstance(x, str) and _norm(x) in f for x in value)
    return False


def evaluate(cond: dict, get) -> bool:
    if "all" in cond:
        return all(evaluate(c, get) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, get) for c in cond["any"])
    if "not" in cond:
        return not evaluate(cond["not"], get)
    return eval_leaf(cond["op"], get(cond["fact"]), cond.get("value"))


def facts_read(cond: dict, out: list):
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")):
            facts_read(c, out)
    elif "not" in cond:
        facts_read(cond["not"], out)
    elif cond["fact"] not in out:
        out.append(cond["fact"])


class CompiledRuleset:
    """rules: list of {id, priority, when, then{decision,reason,freeze}, stop}; enabled only."""

    def __init__(self, version: str, default: dict, rules: list):
        self.version = version
        self.default = default
        self.rules = sorted(rules, key=lambda r: (r["priority"], r["id"]))
        names: list = []
        for r in self.rules:
            facts_read(r["when"], names)
        # facts echoed in responses: features and built-ins only, from the table
        self.reported_facts = [n for n in names if n in ALL_KEYWORDS and n not in EVENT_FIELDS]

    def run(self, get):
        matched = []
        for r in self.rules:
            if evaluate(r["when"], get):
                matched.append(r)
                if r["stop"]:
                    break
        if not matched:
            return self.default["decision"], [self.default["reason"]], [], False
        decision = max((r["then"]["decision"] for r in matched), key=SEVERITY.__getitem__)
        reasons: list = []
        for r in matched:
            code = r["then"]["reason"]
            if code != "NONE" and code not in reasons:
                reasons.append(code)
        freeze = decision == "DECLINE" and any(
            r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)
        return decision, reasons or ["NONE"], [r["id"] for r in matched], freeze
