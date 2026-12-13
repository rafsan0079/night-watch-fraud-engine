"""Corpus for the offline parser.

GOOD: reworded rules in the desk's conventions with their exact compiled form.
REFUSE: texts the parser must NOT guess at (they go to Claude instead).
"""
import pytest

from app.parser import parse_rule


def L(fact, op, value=None):
    return {"fact": fact, "op": op, "value": value}


def R(when, decision, reason, freeze=False, stop=False):
    return {"when": when, "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}


OUT4 = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"

GOOD = [
    ("If the amount is more than 20000 Taka and it's sent by RTGS, hold it for the analysts as mule activity, "
     "and keep checking the rest.",
     R({"all": [L("event.amount", "gt", 20000), L("event.rail", "eq", "RTGS")]}, "HOLD", "MULE_ACTIVITY")),

    ("Decline it as card testing when the number of card payments with the same card in the 10 minutes before "
     "this one is 3 or more. Don't check any further rules.",
     R(L("f.card_count_10m", "gte", 3), "DECLINE", "CARD_TESTING", stop=True)),

    ('If the memo contains any of these, ignoring case: "invest", "bonus", "Lottery", then hold it as a social '
     'engineering scam and keep checking the rest.',
     R(L("event.memo", "contains_any", ["invest", "bonus", "Lottery"]), "HOLD", "SOCIAL_ENGINEERING_SCAM")),

    ("If both the customer is elderly and the amount is at least 30000 Taka, decline it as a social engineering "
     "scam and don't check any further rules.",
     R({"all": [L("event.customer.segment", "eq", "ELDERLY"), L("event.amount", "gte", 30000)]},
       "DECLINE", "SOCIAL_ENGINEERING_SCAM", stop=True)),

    ('Hold it for the analysts with no fraud reason if it is not the case that the merchant\'s country is one of '
     'these: "BD", and keep checking the rest.',
     R({"not": L("event.merchant.country", "in", ["BD"])}, "HOLD", "NONE")),

    ("If any one of these is true: the payee has been confirmed as a fraudster by the analysts; the number of "
     "different sending accounts that made transfers to the same payee account in the 15 minutes before this one, "
     "including this one, is 3 or more; then decline it as mule activity, freeze the account and don't check any "
     "further rules.",
     R({"any": [L("counterparty.confirmed_fraud", "eq", True), L("f.senders_15m", "gte", 3)]},
       "DECLINE", "MULE_ACTIVITY", freeze=True, stop=True)),

    ("Decline it as a dormant reactivation, and keep checking the rest, when both the customer was last active "
     "365 days ago or more and the amount is 300 percent or more of the customer's average monthly outgoing amount.",
     R({"all": [L("event.customer.last_active_days", "gte", 365), L("txn.amount_pct_of_monthly_avg", "gte", 300)]},
       "DECLINE", "DORMANT_REACTIVATION")),

    ("If the customer has logged in from 2 or more different devices in the 60 minutes before this one, hold it "
     "for the analysts as an account takeover and keep checking the rest.",
     R(L("f.devices_60m", "gte", 2), "HOLD", "ACCOUNT_TAKEOVER")),

    (f"If the sum of {OUT4} from this account in the 30 minutes before this one, counting this one, is 100000 Taka "
     "or more, hold it as mule activity and keep checking the rest.",
     R(L("f.out_sum_30m_inc", "gte", 100000), "HOLD", "MULE_ACTIVITY")),

    (f"If the sum of {OUT4} from this account in the 30 minutes before this one is 100000 Taka or more, hold it as "
     "mule activity and keep checking the rest.",
     R(L("f.out_sum_30m", "gte", 100000), "HOLD", "MULE_ACTIVITY")),

    ('Hold it for the analysts as an account takeover when two things come together: the customer\'s password was '
     'reset 30 minutes ago or less, and the method of the customer\'s latest password reset is "CALL_CENTER". '
     'Keep checking the rest.',
     R({"all": [L("f.mins_since_reset", "lte", 30), L("f.last_reset_method", "eq", "CALL_CENTER")]},
       "HOLD", "ACCOUNT_TAKEOVER")),

    ("If the hour on a Dhaka clock is one of 0, 1, 2 and 3, hold it with no fraud reason and keep checking the rest.",
     R(L("txn.hour", "in", [0, 1, 2, 3]), "HOLD", "NONE")),

    ("Approve it with no fraud reason if the memo is missing or null, and don't check any further rules.",
     R(L("event.memo", "is_missing"), "APPROVE", "NONE", stop=True)),

    ('If the payee\'s bank is not equal to "Eastern Bank", hold it as mule activity and keep checking the rest.',
     R(L("event.counterparty.bank", "neq", "Eastern Bank"), "HOLD", "MULE_ACTIVITY")),

    ("If whether the payee is new equals the number 1, decline it as mule activity and keep checking the rest.",
     R(L("counterparty.is_new", "eq", 1), "DECLINE", "MULE_ACTIVITY")),

    ("Approve it with no fraud reason when all of an empty list of conditions are met, which is always true, and "
     "keep checking the rest.",
     R({"all": []}, "APPROVE", "NONE")),

    ("If the account's available balance is less than 5000 Taka, hold it with no fraud reason and keep checking the rest.",
     R(L("account.balance", "lt", 5000), "HOLD", "NONE")),

    ("If the number of different MFS agents that paid out cash-outs from this account in the 90 minutes before this "
     "one, counting this one, is 3 or more, decline it as mule activity and don't check any further rules.",
     R(L("f.agents_90m", "gte", 3), "DECLINE", "MULE_ACTIVITY", stop=True)),

    ('If the memo of the latest earlier transfer from this account contains any of these, ignoring case: "urgent", '
     'hold it as a social engineering scam and keep checking the rest.',
     R(L("f.last_memo", "contains_any", ["urgent"]), "HOLD", "SOCIAL_ENGINEERING_SCAM")),

    ("If the customer added this payee as a beneficiary 10 minutes ago or less, hold it as a social engineering scam "
     "and keep checking the rest.",
     R(L("counterparty.mins_since_beneficiary_add", "lte", 10), "HOLD", "SOCIAL_ENGINEERING_SCAM")),

    ("If both the amount is at least 10000 Taka and either it's sent by RTGS or the customer is a student, decline "
     "it as mule activity, freeze the account, and don't check any further rules.",
     R({"all": [L("event.amount", "gte", 10000),
                {"any": [L("event.rail", "eq", "RTGS"), L("event.customer.segment", "eq", "STUDENT")]}]},
       "DECLINE", "MULE_ACTIVITY", freeze=True, stop=True)),

    ("Decline it as card testing and don't check any further rules when three things come together: the number of "
     "card payments of 100 Taka or less with the same card in the 10 minutes before this one is 3 or more; the "
     "amount is more than 5000 Taka; and the entry mode is online.",
     R({"all": [L("f.small_card_10m", "gte", 3), L("event.amount", "gt", 5000),
                L("event.entry_mode", "eq", "ONLINE")]}, "DECLINE", "CARD_TESTING", stop=True)),

    ("If the customer has failed to log in 3 or more times in the 20 minutes before this event, decline it as an "
     "account takeover and keep checking the rest.",
     R(L("f.failed_logins_20m", "gte", 3), "DECLINE", "ACCOUNT_TAKEOVER")),

    ("If there were 2 or more failed logins on the same device in the 30 minutes before this one, hold it as an "
     "account takeover and keep checking the rest.",
     R(L("f.dev_fail_30m", "gte", 2), "HOLD", "ACCOUNT_TAKEOVER")),

    ("If the largest amount among transfers from this account in the 60 minutes before this one is 40000 Taka or "
     "more, hold it as mule activity and keep checking the rest.",
     R(L("f.tr_max_60m", "gte", 40000), "HOLD", "MULE_ACTIVITY")),

    ("If it is not the case that the place this payment was made is the customer's home city, and the amount is at "
     "least 20000 Taka, hold it as an account takeover and keep checking the rest.",
     None),  # ambiguous scope of "it is not the case that": must go to Claude

    ("If the customer's device changed 15 minutes ago or less, hold it as an account takeover and keep checking "
     "the rest.",
     R(L("f.mins_since_device_change", "lte", 15), "HOLD", "ACCOUNT_TAKEOVER")),

    ('If the merchant\'s category is none of these: "GROCERY", "PHARMACY", hold it with no fraud reason and keep '
     'checking the rest.',
     R(L("event.merchant.category", "not_in", ["GROCERY", "PHARMACY"]), "HOLD", "NONE")),

    (f"If the number of {OUT4} from the same account in the 25 minutes before this one is 4 or more, decline it as "
     "mule activity and don't check any further rules.",
     R(L("f.out_count_25m", "gte", 4), "DECLINE", "MULE_ACTIVITY", stop=True)),

    ('If the payee\'s name is the string "7000", hold it with no fraud reason and keep checking the rest.',
     R(L("event.counterparty.name", "eq", "7000"), "HOLD", "NONE")),

    ("If the payee has been confirmed as a fraudster by the analysts, decline it as mule activity, freeze the "
     "account and don't check any further rules.",
     R(L("counterparty.confirmed_fraud", "eq", True), "DECLINE", "MULE_ACTIVITY", freeze=True, stop=True)),
]

REFUSE = [
    "If the customer's risk score is 80 or more, decline it as an account takeover and don't check any further rules.",
    "If the customer has failed to log in 2 or more times in the 50 minutes before this one, hold it as an account "
    "takeover and keep checking the rest.",
    f"If the customer made 3 or more {OUT4} in the 10 minutes before this one, hold it as mule activity and keep "
    "checking the rest.",
    "If the amount is large, decline it as mule activity and don't check any further rules.",
    "If the payee has not been confirmed as a fraudster, approve it with no fraud reason and keep checking the rest.",
    "If the amount is 5000 or more, decline it as mule activity.",                   # stop flag missing
    "If the amount is 5000 or more, hold it as mule activity, and approve it and keep checking the rest.",
]


@pytest.mark.parametrize("text,expected", GOOD, ids=[f"good{i}" for i in range(len(GOOD))])
def test_good(text, expected):
    assert parse_rule(text) == expected


@pytest.mark.parametrize("text", REFUSE, ids=[f"refuse{i}" for i in range(len(REFUSE))])
def test_refuse(text):
    assert parse_rule(text) is None


C = "and keep checking the rest."
MORE = [
    ("If the number of bill payments from the same account in the 20 minutes before this one is 2 or more, hold it as "
     f"mule activity {C}", L("f.bills_20m", "gte", 2)),
    ("If the number of MFS cash-outs by the same customer in the 60 minutes before this one is 3 or more, hold it as "
     f"mule activity {C}", L("f.cash_count_60m", "gte", 3)),
    ("If the number of MFS cash-outs from this account in the 10 minutes before this one is 2 or more, hold it as "
     f"mule activity {C}", L("f.cashouts_10m", "gte", 2)),
    ("If the total amount of the customer's transfers and logins in the 60 minutes before this one is 70000 Taka or "
     f"more, hold it as mule activity {C}", L("f.cust_amt_60m", "gte", 70000)),
    ("If the sum of transfers from this account to payees it has never paid before in the 90 minutes before this one "
     f"is 50000 Taka or more, hold it as mule activity {C}", L("f.out_new_sum_90m", "gte", 50000)),
    ("If the number of different sending accounts that made transfers to the same payee account in the 60 minutes "
     f"before this one is 3 or more, hold it as mule activity {C}", L("f.payers_60m", "gte", 3)),
    ("If the number of different sending accounts that made transfers to the same payee account in the 60 minutes "
     f"before this one, counting this one, is 3 or more, hold it as mule activity {C}", L("f.senders_to_cp_60m", "gte", 3)),
    ("If the number of different sending accounts that made transfers to the same payee account in the 30 minutes "
     f"before this one, including this one, is 4 or more, hold it as mule activity {C}", L("f.cp_senders_30m", "gte", 4)),
    (f"If the customer's latest successful login was 5 minutes ago or less, hold it as an account takeover {C}",
     L("f.mins_since_login", "lte", 5)),
    (f"If the customer's latest failed login was 10 minutes ago or less, hold it as an account takeover {C}",
     L("f.mins_since_fail", "lte", 10)),
    ('If the new device of the customer\'s latest device change is "D-9", hold it as an account takeover ' + C,
     L("f.new_device", "eq", "D-9")),
    ('If the memo of the latest earlier transfer or MFS cash-out from this account contains any of these, ignoring '
     f'case: "gift", hold it as a social engineering scam {C}', L("f.last_out_memo", "contains_any", ["gift"])),
    (f"If it is made in the customer's home city, approve it with no fraud reason {C}", L("txn.geo_is_home", "eq", True)),
    (f"If the customer first paid this payee 2 days ago or less, hold it as a social engineering scam {C}",
     L("counterparty.first_seen_days", "lte", 2)),
    ("If the number of different customers who logged in or made transfers on the same device in the 60 minutes "
     f"before this one is 2 or more, hold it as an account takeover {C}", L("f.dev_people_60m", "gte", 2)),
    ("If the number of transfers or MFS cash-outs of at least 10000 Taka from the same device in the 60 minutes "
     f"before this one is 2 or more, hold it as mule activity {C}", L("f.dev_big_60m", "gte", 2)),
    ("If the largest amount among card payments with the same card in the 120 minutes before this one, including "
     f"this one, is 20000 Taka or more, hold it as card testing {C}", L("f.card_max_120m", "gte", 20000)),
    (f"If the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from this account "
     f"in the 60 minutes before this one is 6 or more, hold it as mule activity {C}", L("f.out_cnt_60m", "gte", 6)),
    (f"If the minutes since the latest outgoing payment (a transfer, MFS cash-out, card payment or bill payment) "
     f"from this account are less than 2, hold it as mule activity {C}", L("f.mins_since_out", "lt", 2)),
]


@pytest.mark.parametrize("text,leaf", MORE, ids=[f"more{i}" for i in range(len(MORE))])
def test_feature_family(text, leaf):
    got = parse_rule(text)
    assert got is not None and got["when"] == leaf


def test_night0_texts():
    import json, pathlib
    seed = json.loads((pathlib.Path(__file__).parents[1] / "app" / "seed_cache.json").read_text())
    for text, expected in seed.items():
        assert parse_rule(text) == expected
