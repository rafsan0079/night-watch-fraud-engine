"""The keyword table (Rule Language §2) and how each fact is computed."""
from __future__ import annotations

from datetime import date

from .validation import MONEY_OUT

MISSING = None  # a missing fact is represented as None everywhere

# ---------------------------------------------------------------- event fields
EVENT_FIELDS = {
    "event.type", "event.amount", "event.account_id", "event.customer.id",
    "event.customer.segment", "event.customer.age_band", "event.customer.account_age_days",
    "event.customer.last_active_days", "event.customer.avg_monthly_out",
    "event.customer.home_geo", "event.geo", "event.device_id", "event.rail", "event.memo",
    "event.counterparty.account_id", "event.counterparty.bank", "event.counterparty.name",
    "event.counterparty.first_seen", "event.agent_id", "event.card_id", "event.merchant.id",
    "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country", "event.success",
    "event.old_device_id", "event.new_device_id", "event.method",
    "event.beneficiary.account_id", "event.beneficiary.bank", "event.beneficiary.name",
    "event.ref_seq", "event.verdict",
}

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def get_path(ev: dict, path: str):
    """Dotted lookup; None when any part is absent or null."""
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


# ---------------------------------------------------------------- features
OUT = frozenset(MONEY_OUT)


def _f(kind, types, key, win=None, inc=False, field=None, flt=None, empty=0):
    return dict(kind=kind, types=frozenset(types), key=key, win=win, inc=inc,
                field=field, flt=flt, empty=empty)


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


def _big(e):
    a = e.get("amount")
    return type(a) is int and a >= 10000


def _small(e):
    a = e.get("amount")
    return type(a) is int and a <= 100


def _new_payee(e):
    return get_path(e, "counterparty.first_seen") is None


ACC, CUST, CARD, DEV, CP = "account_id", "customer.id", "card_id", "device_id", "counterparty.account_id"
CASH, CARDT = {"MFS_CASHOUT"}, {"CARD_TXN"}

FEATURES: dict[str, dict] = {
    "f.agents_90m": _f("distinct", CASH, ACC, 90, inc=True, field="agent_id"),
    "f.bills_20m": _f("count", {"BILL_PAY"}, ACC, 20),
    "f.card_30m": _f("count", CARDT, CARD, 30),
    "f.card_cnt_5m": _f("count", CARDT, CARD, 5),
    "f.card_count_10m": _f("count", CARDT, CARD, 10),
    "f.card_max_120m": _f("max", CARDT, CARD, 120, inc=True, field="amount", empty=MISSING),
    "f.card_max_30m": _f("max", CARDT, CARD, 30, field="amount", empty=MISSING),
    "f.card_txn_15m": _f("count", CARDT, CARD, 15),
    "f.cash_count_60m": _f("count", CASH, CUST, 60),
    "f.cash_max_45m": _f("max", CASH, ACC, 45, field="amount", empty=MISSING),
    "f.cashouts_10m": _f("count", CASH, ACC, 10),
    "f.cp_senders_30m": _f("distinct", {"TRANSFER"}, CP, 30, inc=True, field="account_id"),
    "f.cust_amt_60m": _f("sum", {"TRANSFER", "LOGIN"}, CUST, 60, field="amount"),
    "f.dev_big_60m": _f("count", {"TRANSFER", "MFS_CASHOUT"}, DEV, 60, flt=_big),
    "f.dev_fail_30m": _f("count", {"LOGIN"}, DEV, 30, flt=_failed),
    "f.dev_people_60m": _f("distinct", {"LOGIN", "TRANSFER"}, DEV, 60, field="customer.id"),
    "f.devices_60m": _f("distinct", {"LOGIN"}, CUST, 60, field="device_id"),
    "f.failed_25m": _f("count", {"LOGIN"}, CUST, 25, flt=_failed),
    "f.last_memo": _f("last", {"TRANSFER"}, ACC, field="memo", empty=MISSING),
    "f.last_out_memo": _f("last", {"TRANSFER", "MFS_CASHOUT"}, ACC, field="memo", empty=MISSING),
    "f.last_reset_method": _f("last", {"PASSWORD_RESET"}, CUST, field="method", empty=MISSING),
    "f.mins_since_device_change": _f("since", {"DEVICE_CHANGE"}, CUST, empty=MISSING),
    "f.mins_since_fail": _f("since", {"LOGIN"}, CUST, flt=_failed, empty=MISSING),
    "f.mins_since_login": _f("since", {"LOGIN"}, CUST, flt=_succeeded, empty=MISSING),
    "f.mins_since_out": _f("since", OUT, ACC, empty=MISSING),
    "f.mins_since_reset": _f("since", {"PASSWORD_RESET"}, CUST, empty=MISSING),
    "f.mins_since_sim_swap": _f("since", {"SIM_SWAP"}, CUST, empty=MISSING),
    "f.new_device": _f("last", {"DEVICE_CHANGE"}, CUST, field="new_device_id", empty=MISSING),
    "f.out_cnt_60m": _f("count", OUT, ACC, 60),
    "f.out_new_sum_90m": _f("sum", {"TRANSFER"}, ACC, 90, field="amount", flt=_new_payee),
    "f.out_sum_30m_inc": _f("sum", OUT, ACC, 30, inc=True, field="amount"),
    "f.payers_60m": _f("distinct", {"TRANSFER"}, CP, 60, field="account_id"),
    "f.senders_15m": _f("distinct", {"TRANSFER"}, CP, 15, inc=True, field="account_id"),
    "f.senders_to_cp_60m": _f("distinct", {"TRANSFER"}, CP, 60, inc=True, field="account_id"),
    "f.small_card_10m": _f("count", CARDT, CARD, 10, flt=_small),
    "f.tr_max_60m": _f("max", {"TRANSFER"}, ACC, 60, field="amount", empty=MISSING),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _f("count", {"LOGIN"}, CUST, _n, flt=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _f("count", OUT, ACC, _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _f("sum", OUT, ACC, _n, field="amount")

ALL_KEYWORDS = EVENT_FIELDS | BUILTINS | set(FEATURES)


def _same(a, b) -> bool:
    """JSON equality with strict types (booleans are not numbers)."""
    return type(a) is type(b) and a == b


def _tagged(v):
    return (type(v).__name__, v)


def compute_feature(name: str, ev: dict, t: float, history: list) -> object:
    """history: list of (event_dict, epoch_seconds) already processed, in seq order."""
    spec = FEATURES[name]
    key_val = get_path(ev, spec["key"])
    if key_val is None:
        return MISSING

    def qualifies(e):
        if e["type"] not in spec["types"]:
            return False
        kv = get_path(e, spec["key"])
        if kv is None or not _same(kv, key_val):
            return False
        return spec["flt"] is None or spec["flt"](e)

    kind = spec["kind"]
    if kind in ("since", "last"):
        for e, te in reversed(history):
            if qualifies(e):
                if kind == "since":
                    return int((t - te) // 60)
                return get_path(e, spec["field"])
        return spec["empty"]

    lo = t - spec["win"] * 60
    pool = [e for e, te in history if lo <= te <= t and qualifies(e)]
    if spec["inc"] and qualifies(ev):
        pool.append(ev)

    if kind == "count":
        return len(pool)
    if kind == "distinct":
        vals = {_tagged(v) for v in (get_path(e, spec["field"]) for e in pool) if v is not None}
        return len(vals)
    amounts = [e["amount"] for e in pool if type(e.get("amount")) is int]
    if kind == "sum":
        return sum(amounts)
    if kind == "max":
        return max(amounts) if amounts else spec["empty"]
    raise AssertionError(kind)


def compute_builtin(name: str, ev: dict, t: float, ts_str: str, session) -> object:
    typ = ev["type"]
    is_out = typ in MONEY_OUT
    is_tr = typ == "TRANSFER"
    if name == "account.balance":
        return session.available[ev["account_id"]] if is_out else MISSING
    if name == "txn.hour":
        return int(ts_str[11:13]) if is_out else MISSING
    if name == "txn.geo_is_home":
        if not is_out or ev.get("geo") is None:
            return MISSING
        return ev["geo"] == get_path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not is_out:
            return MISSING
        avg = get_path(ev, "customer.avg_monthly_out") or 0
        return (ev["amount"] * 100) // max(1, avg)
    if not is_tr:
        return MISSING
    cp = ev["counterparty"]
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        return (date.fromisoformat(ts_str[:10]) - date.fromisoformat(fs)).days
    if name == "counterparty.confirmed_fraud":
        return cp["account_id"] in session.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        cust = get_path(ev, "customer.id")
        for e, te in reversed(session.history):
            if (e["type"] == "BENEFICIARY_ADD" and _same(get_path(e, "customer.id"), cust)
                    and _same(get_path(e, "beneficiary.account_id"), cp["account_id"])):
                return int((t - te) // 60)
        return MISSING
    return MISSING


def fact_value(name: str, ev: dict, t: float, ts_str: str, session) -> object:
    if name in EVENT_FIELDS:
        return get_path(ev, name[len("event."):])
    if name in BUILTINS:
        return compute_builtin(name, ev, t, ts_str, session)
    if name in FEATURES:
        return compute_feature(name, ev, t, session.history)
    return MISSING  # anything the table does not define
