"""Request validation (Problem Statement §7 and §8.4).

Each check returns an (http_status, error_code) tuple or None. Invalid events
change no state, so all validation happens before an event enters ordering.
"""
from __future__ import annotations

import re
from datetime import date, datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY = MONEY_IN | MONEY_OUT

EVENT_TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE",
    "LOGIN", "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE",
    "SALARY_CREDIT", "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class Invalid(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code


def _is_int(v) -> bool:
    return type(v) is int  # bool is excluded on purpose


def parse_ts(s: str) -> datetime:
    """Parse a contest timestamp; raises ValueError when malformed."""
    if not isinstance(s, str) or not TS_RE.match(s):
        raise ValueError("bad ts")
    return datetime.fromisoformat(s)


# --- field kinds -----------------------------------------------------------

def _check(kind, v):
    """Return True when v is a valid value of the given kind."""
    if kind == "str":
        return isinstance(v, str)
    if kind == "int":
        return _is_int(v)
    if kind == "nonneg":
        return _is_int(v) and v >= 0
    if kind == "pos":
        return _is_int(v) and v > 0
    if kind == "bool":
        return isinstance(v, bool)
    if kind == "ts":
        try:
            parse_ts(v)
            return True
        except ValueError:
            return False
    if isinstance(kind, set):
        return isinstance(v, str) and v in kind
    raise AssertionError(kind)


CUSTOMER = {
    "id": "str", "segment": SEGMENTS, "age_band": AGE_BANDS,
    "account_age_days": "nonneg", "last_active_days": "nonneg",
    "avg_monthly_out": "nonneg", "home_geo": "str",
}
COUNTERPARTY = {"account_id": "str", "bank": "str", "name": "str", "first_seen": "date?"}
MERCHANT = {"id": "str", "category": "str", "country": "str"}
BENEFICIARY = {"account_id": "str", "bank": "str", "name": "str"}

TYPE_FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": "int", "verdict": VERDICTS},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "biller_category": "str"},
    "CARD_TXN": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "card_id": "str",
                 "merchant": MERCHANT, "entry_mode": ENTRY_MODES},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": "str", "new_device_id": "str"},
    "LOGIN": {"customer": CUSTOMER, "device_id": "str", "geo": "str", "success": "bool"},
    "MFS_CASHOUT": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "agent_id": "str",
                    "geo": "str", "memo": "memo"},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": "str", "method": "str"},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "source_country": "str"},
    "RULES_UPDATE": {"rules": "ruleset"},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "source": "str"},
    "SESSION_END": {},
    "SESSION_START": {"config": "config"},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {"customer": CUSTOMER, "account_id": "str", "amount": "pos", "rail": RAILS,
                 "device_id": "str", "geo": "str", "counterparty": COUNTERPARTY, "memo": "memo"},
}


def _validate_block(obj: dict, spec: dict):
    # presence pass
    for name, kind in spec.items():
        if kind == "memo":
            continue  # optional, may be absent or null
        if name not in obj:
            raise Invalid(400, "MISSING_FIELD")
        if obj[name] is None and kind != "date?":
            raise Invalid(400, "MISSING_FIELD")
    # nested presence before any type check
    for name, kind in spec.items():
        if isinstance(kind, dict) and isinstance(obj.get(name), dict):
            _presence_only(obj[name], kind)
    # type pass
    for name, kind in spec.items():
        v = obj.get(name)
        if kind == "memo":
            if v is not None and not isinstance(v, str):
                raise Invalid(400, "INVALID_FIELD")
        elif kind == "date?":
            if v is not None and not _valid_date(v):
                raise Invalid(400, "INVALID_FIELD")
        elif kind == "ruleset":
            _validate_ruleset(v)
        elif kind == "config":
            _validate_config(v)
        elif isinstance(kind, dict):
            if not isinstance(v, dict):
                raise Invalid(400, "INVALID_FIELD")
            _validate_block(v, kind)
        elif not _check(kind, v):
            raise Invalid(400, "INVALID_FIELD")


def _presence_only(obj: dict, spec: dict):
    for name, kind in spec.items():
        if kind == "memo":
            continue
        if name not in obj or (obj[name] is None and kind != "date?"):
            raise Invalid(400, "MISSING_FIELD")


def _valid_date(v) -> bool:
    if not isinstance(v, str) or not DATE_RE.match(v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def _validate_ruleset(r):
    # Rulesets from the grader are always well-formed (Rule Language §1.1);
    # only check the shape we rely on.
    if not isinstance(r, dict) or not isinstance(r.get("rules"), list) or not isinstance(r.get("default"), dict):
        raise Invalid(400, "INVALID_FIELD")


def _validate_config(c):
    if not isinstance(c, dict):
        raise Invalid(400, "INVALID_FIELD")
    spec = {"night_start": "ts", "night_end": "ts", "hold_capacity_per_hour": "nonneg",
            "gap_timeout_ms": "nonneg", "accounts": "accounts", "rules": "ruleset"}
    for name in spec:
        if c.get(name) is None:
            raise Invalid(400, "MISSING_FIELD")
    for name, kind in spec.items():
        v = c[name]
        if kind == "accounts":
            if not isinstance(v, list):
                raise Invalid(400, "INVALID_FIELD")
            for a in v:
                if not isinstance(a, dict):
                    raise Invalid(400, "INVALID_FIELD")
                for k in ("account_id", "customer_id", "balance"):
                    if a.get(k) is None:
                        raise Invalid(400, "MISSING_FIELD")
                if not (isinstance(a["account_id"], str) and isinstance(a["customer_id"], str)
                        and _is_int(a["balance"])):
                    raise Invalid(400, "INVALID_FIELD")
        elif kind == "ruleset":
            _validate_ruleset(v)
        elif not _check(kind, v):
            raise Invalid(400, "INVALID_FIELD")


def validate_envelope(ev) -> None:
    if not isinstance(ev, dict):
        raise Invalid(400, "MALFORMED_JSON")
    for name in ("session_id", "seq", "type", "ts", "received_at"):
        if ev.get(name) is None:
            raise Invalid(400, "MISSING_FIELD")
    if not isinstance(ev["session_id"], str) or not _is_int(ev["seq"]) or ev["seq"] < 1:
        raise Invalid(400, "INVALID_FIELD")
    if not isinstance(ev["type"], str):
        raise Invalid(400, "INVALID_FIELD")
    if ev["type"] not in EVENT_TYPES:
        raise Invalid(400, "UNKNOWN_TYPE")
    if not _check("ts", ev["ts"]) or not _check("ts", ev["received_at"]):
        raise Invalid(400, "INVALID_FIELD")


def validate_type_fields(ev: dict) -> None:
    _validate_block(ev, TYPE_FIELDS[ev["type"]])


def validate_accounts(ev: dict, accounts: dict) -> None:
    if ev["type"] in MONEY:
        if ev["account_id"] not in accounts:
            raise Invalid(400, "UNKNOWN_ACCOUNT")
        if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL":
            if ev["counterparty"]["account_id"] not in accounts:
                raise Invalid(400, "UNKNOWN_ACCOUNT")
