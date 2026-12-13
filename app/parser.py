"""Offline parser: the desk's English rule text -> compiled rule, with no AI call.

It relies on the conventions of Rule Language §1.7 (fixed outcome words,
explicit grouping words, fixed boundary phrases, quoted open values, digits
for numbers) and on the keyword table's meanings.

It is built to FAIL CLOSED. parse_rule() returns None whenever:
  * any part of the text is not accounted for (unknown words such as
    "risk score" are a reason to give up, not to guess),
  * a phrase matches no keyword, or more than one,
  * the sentence can be grouped in more than one way.
A None makes the compiler fall back to Claude, so a wrong guess here is the
only real failure mode, and every rule below is written to avoid one.
"""
from __future__ import annotations

import itertools
import json
import re

from .keywords import FEATURES

# =====================================================================  helpers


class ParseFail(Exception):
    pass


def _canon(c) -> str:
    return json.dumps(c, sort_keys=True, ensure_ascii=False)


def _flatten(c):
    """Same-kind nesting is equivalent: all(a, all(b, c)) == all(a, b, c)."""
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        out = []
        for x in c[k]:
            x = _flatten(x)
            if k in x and len(x) == 1:
                out.extend(x[k])
            else:
                out.append(x)
        return {k: out}
    if "not" in c:
        return {"not": _flatten(c["not"])}
    return c


def _dedupe(conds):
    seen, out = set(), []
    for c in conds:
        c = _flatten(c)
        k = _canon(c)
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


# =====================================================================  enums

ENUM_WORDS = {
    # rails
    "npsb": ("rail", "NPSB"), "beftn": ("rail", "BEFTN"), "rtgs": ("rail", "RTGS"),
    "internal": ("rail", "INTERNAL"),
    # segments
    "students": ("segment", "STUDENT"), "student": ("segment", "STUDENT"),
    "salaried": ("segment", "SALARIED"), "business": ("segment", "BUSINESS"),
    "elderly": ("segment", "ELDERLY"), "expat family": ("segment", "EXPAT_FAMILY"),
    "expat_family": ("segment", "EXPAT_FAMILY"), "expat families": ("segment", "EXPAT_FAMILY"),
    "general": ("segment", "GENERAL"),
    # entry modes
    "online": ("entry", "ONLINE"), "pos": ("entry", "POS"), "point of sale": ("entry", "POS"),
    "point-of-sale": ("entry", "POS"),
    # verdicts
    "fraud": ("verdict", "FRAUD"), "legit": ("verdict", "LEGIT"),
    # event types
    "transfer": ("type", "TRANSFER"), "mfs cash-out": ("type", "MFS_CASHOUT"),
    "mfs cash out": ("type", "MFS_CASHOUT"), "mfs_cashout": ("type", "MFS_CASHOUT"),
    "card payment": ("type", "CARD_TXN"), "card_txn": ("type", "CARD_TXN"),
    "bill payment": ("type", "BILL_PAY"), "bill_pay": ("type", "BILL_PAY"),
    "login": ("type", "LOGIN"), "device change": ("type", "DEVICE_CHANGE"),
    "sim swap": ("type", "SIM_SWAP"), "password reset": ("type", "PASSWORD_RESET"),
    "beneficiary add": ("type", "BENEFICIARY_ADD"), "salary credit": ("type", "SALARY_CREDIT"),
    "incoming remittance": ("type", "REMITTANCE_IN"), "analyst verdict": ("type", "ANALYST_VERDICT"),
}
for _band in ("18-25", "26-35", "36-45", "46-59", "60+"):
    ENUM_WORDS[_band] = ("age", _band)

_ENUM_ALT = "|".join(re.escape(k) for k in sorted(ENUM_WORDS, key=len, reverse=True))
ENUM_FACT = {"rail": "event.rail", "segment": "event.customer.segment", "entry": "event.entry_mode",
             "verdict": "event.verdict", "type": "event.type", "age": "event.customer.age_band"}

NUM = r"-?\d+"
Q = r"⟦q\d+⟧"
L = r"⟦l\d+⟧"
# one value: typed number/string, quoted string, number, boolean, null, enum word
VAL = (rf"(?:the\s+number\s+{NUM}|the\s+string\s+{Q}|{Q}|{NUM}(?![\d-])|true|false|null"
       rf"|(?:(?<=\s)|^)(?:{_ENUM_ALT})(?![\w-]))")
UNIT = r"(?:taka|tk|minutes?|mins?|times?|days?|hours?|ago|percent|%)"
UNITS = rf"((?:\s+{UNIT})*)"


class Text:
    """Holds the protected pieces of one rule text."""

    def __init__(self):
        self.quotes: list[str] = []
        self.parens: list[str] = []
        self.lists: list[tuple] = []

    def value(self, raw: str):
        """Parse one VAL match -> (python value, kind). kind: num|str|bool|null|enum:<cat>|typed."""
        raw = raw.strip()
        m = re.fullmatch(rf"the\s+number\s+({NUM})", raw)
        if m:
            return int(m.group(1)), "typed"
        m = re.fullmatch(rf"the\s+string\s+⟦q(\d+)⟧", raw)
        if m:
            return self.quotes[int(m.group(1))], "typed"
        m = re.fullmatch(r"⟦q(\d+)⟧", raw)
        if m:
            return self.quotes[int(m.group(1))], "str"
        if re.fullmatch(NUM, raw):
            return int(raw), "num"
        if raw in ("true", "false"):
            return raw == "true", "bool"
        if raw == "null":
            return None, "null"
        if raw in ENUM_WORDS:
            cat, v = ENUM_WORDS[raw]
            return v, f"enum:{cat}"
        raise ParseFail(f"bad value {raw!r}")


# =====================================================================  preprocessing

def _protect(text: str, T: Text) -> str:
    text = (text.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
            .replace("–", "-").replace("—", " - "))

    def q(m):
        T.quotes.append(m.group(1))
        return f" ⟦q{len(T.quotes) - 1}⟧ "
    text = re.sub(r'"([^"]*)"', q, text)
    if '"' in text:
        raise ParseFail("unbalanced quotes")
    low = re.sub(r"\s+", " ", text.lower()).strip()

    def p(m):
        T.parens.append(m.group(1).strip())
        return f" ⟦p{len(T.parens) - 1}⟧ "
    prev = None
    while prev != low:
        prev = low
        low = re.sub(r"\(([^()]*)\)", p, low)
    if "(" in low or ")" in low:
        raise ParseFail("unbalanced parentheses")
    low = re.sub(r"\s+", " ", low)
    low = re.sub(r"\s+([,;:.])", r"\1", low)
    return low.strip()


def _collapse_lists(s: str, T: Text) -> str:
    """Turn 'is one of "A", "B" and "C"' (and friends) into one ⟦lN⟧ token."""
    sep = r"(?:\s*,\s*(?:and\s+|or\s+)?|\s+and\s+|\s+or\s+)"
    items = rf"{VAL}(?:{sep}{VAL})*"
    heads = [
        (r"contains\s+any\s+of\s+(?:these|the\s+following)(?:\s+(?:words|values|strings|terms|texts))?,?\s*"
         r"(?:while\s+|when\s+)?ignoring\s+case\s*:?\s*", "contains_any"),
        (r"(?:is|are)\s+(?:none\s+of|not\s+one\s+of|not\s+any\s+of)(?:\s+(?:these|the\s+following)"
         r"(?:\s+values)?)?\s*:?\s*", "not_in"),
        (r"(?:is|are)\s+(?:one\s+of|any\s+of)(?:\s+(?:these|the\s+following)(?:\s+values)?)?\s*:?\s*", "in"),
    ]
    empty = (r"(?:an\s+)?empty\s+list(?:\s+of\s+(?:values|words|strings|terms))?"
             r"(?:,\s*which\s+is\s+(?:never|always)\s+(?:true|false))?")
    for head, op in heads:
        def repl(m, op=op):
            body = m.group("body")
            if re.fullmatch(empty, body.strip()):
                vals = []
            else:
                vals = [T.value(v.group(0)) for v in re.finditer(VAL, body)]
                # every character of the body must belong to a value or a separator
                rest = re.sub(VAL, "", body)
                if re.sub(r"[\s,]|\band\b|\bor\b", "", rest):
                    raise ParseFail("odd list")
            T.lists.append((op, vals))
            return f" ⟦l{len(T.lists) - 1}⟧ "
        s = re.sub(rf"{head}(?P<body>{empty}|{items})", repl, s)
    return re.sub(r"\s+", " ", s).strip()


# =====================================================================  outcome

DECISION_RE = re.compile(
    r"(?:\b(?:it|this(?:\s+one)?|the\s+(?:payment|transaction|event|transfer|request))\s+)?"
    r"(?:\b(?:should|must|will|gets?|is\s+to|is)\s+(?:be\s+)?)?"
    r"\b(?P<w>decline[sd]?|declining|hold(?:s|ing)?|held|put(?:s|ting)?\s+(?:it\s+|this\s+|the\s+\w+\s+)?on\s+hold"
    r"|approve[sd]?|approving)\b"
    r"(?:\s+(?:it|this(?:\s+one)?|the\s+(?:payment|transaction|event|transfer|request)"
    r"|this\s+(?:payment|transaction|event|transfer)))?"
    r"(?:\s+for\s+(?:the\s+)?(?:bank's\s+)?analysts?(?:'s?)?(?:\s+(?:to\s+)?review)?)?")
REASON_RE = re.compile(
    r"(?:,?\s*(?:as|for|under|with\s+the\s+reason|with\s+reason|with)\s+(?:an?\s+|the\s+)?(?:case\s+of\s+)?)?"
    r"\b(?P<r>account\s+takeover|mule\s+activity|social\s+engineering\s+scam|card\s+testing"
    r"|dormant\s+reactivation|no\s+fraud\s+reason)\b")
FREEZE_RE = re.compile(
    r"(?:,?\s*(?:and\s+)?(?:also\s+)?)\b(?:freez(?:e|es|ing)\s+(?:the|their|this)\s+account(?:\s+(?:too|as\s+well))?"
    r"|(?:the|their|this)\s+account\s+(?:is|gets|should\s+be|will\s+be|must\s+be)\s+frozen)\b")
STOP_RE = re.compile(
    r"(?:,?\s*(?:and\s+)?(?:then\s+)?)\b(?:(?:do\s+not|don't|dont|does\s+not|doesn't|never|not\s+to|you\s+don't)"
    r"\s+check\s+any\s+(?:further|more|other|later)\s+rules?"
    r"|no\s+further\s+rules?\s+(?:are|is|get|gets|should\s+be|will\s+be)\s+checked)\b")
CONT_RE = re.compile(
    r"(?:,?\s*(?:and\s+)?(?:then\s+)?)\bkeep(?:s|ing)?\s+checking\s+(?:the\s+rest(?:\s+of\s+the\s+rules)?"
    r"|the\s+(?:remaining|other|later|following)\s+rules|the\s+rules\s+after\s+(?:it|this\s+one))\b")
FILLER_RE = re.compile(
    r"\b(?:once|if|when|after)\s+(?:that|it|this(?:\s+rule)?|the\s+rule)\s+(?:matches|has\s+matched|happens|applies)\b"
    r"|\bin\s+that\s+case\b|\bif\s+so\b|\bin\s+which\s+case\b|\bwhen\s+matched\b|\bonce\s+matched\b")
REASON_CODES = {"account takeover": "ACCOUNT_TAKEOVER", "mule activity": "MULE_ACTIVITY",
                "social engineering scam": "SOCIAL_ENGINEERING_SCAM", "card testing": "CARD_TESTING",
                "dormant reactivation": "DORMANT_REACTIVATION", "no fraud reason": "NONE"}
FILLER_WORDS = {"then", "and", "if", "when", "whenever", "so", "also", "it", "should", "be", "just", "but",
                "this", "that", "rule", "matches", "with", "as", "please", "you", "we", "do", "to"}


def _outcome(s: str):
    found = {}

    def take(rx, key, s):
        ms = list(rx.finditer(s))
        if len(ms) > 1:
            raise ParseFail(f"{key} said more than once")
        if ms:
            found[key] = ms[0]
            s = s[:ms[0].start()] + " ⟦o⟧ " + s[ms[0].end():]
        return s

    s = take(STOP_RE, "stop", s)
    s = take(CONT_RE, "cont", s)
    s = take(FREEZE_RE, "freeze", s)
    s = take(REASON_RE, "reason", s)
    s = take(DECISION_RE, "decision", s)
    s = FILLER_RE.sub(" ⟦o⟧ ", s)
    if "decision" not in found or "reason" not in found:
        raise ParseFail("outcome incomplete")
    if ("stop" in found) == ("cont" in found):
        raise ParseFail("stop flag not said exactly once")
    w = found["decision"].group("w")
    decision = "DECLINE" if w.startswith("declin") else "APPROVE" if w.startswith("approv") else "HOLD"
    reason = REASON_CODES[re.sub(r"\s+", " ", found["reason"].group("r"))]
    freeze = "freeze" in found
    if freeze and decision != "DECLINE":
        raise ParseFail("freeze on a non-DECLINE rule")
    return s, decision, reason, freeze, "stop" in found


def _condition_text(s: str) -> str:
    parts = re.split(r"⟦o⟧|\.(?=\s|$)", s)
    cands = []
    for p in parts:
        words = re.findall(r"[a-z0-9'+-]+|⟦[qpl]\d+⟧", p)
        if any(w not in FILLER_WORDS for w in words):
            cands.append(p)
    if len(cands) != 1:
        raise ParseFail("condition is not one span")
    c = cands[0].strip(" ,;:.")
    c = re.sub(r"^(?:(?:and|then|so|but)\s+)*(?:if|when|whenever|where|in\s+case|provided\s+that)\b[\s,]*", "", c)
    c = re.sub(r"[\s,]*\b(?:then|and)\s*$", "", c)
    return c.strip(" ,;:.")


# =====================================================================  grouping

LEAD_RE = re.compile(
    r"^(?:and|or|also|plus|additionally|in\s+addition|then|that|whether|while|besides(?:\s+that)?"
    r"|on\s+top\s+of\s+(?:all\s+|both\s+)?(?:of\s+)?(?:those|that|these|this|them|both)"
    r"|as\s+well\s+as|at\s+the\s+same\s+time)\b[\s,:]*")
NUMWORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}
SEP_RE = re.compile(r",\s*(and|or)\s+|;\s*(?:(and|or)\s+)?|,\s+|\s+(and|or)\s+")


def _clean(s: str) -> str:
    s = s.strip(" ,;:.")
    prev = None
    while prev != s:
        prev = s
        s = LEAD_RE.sub("", s).strip(" ,;:.")
    return s


class _Parser:
    def __init__(self, T: Text):
        self.T = T
        self.memo: dict = {}

    def parse(self, s: str) -> list:
        s = _clean(s)
        if not s:
            return []
        if s in self.memo:
            return self.memo[s]
        self.memo[s] = []  # recursion guard
        out = []

        m = re.fullmatch(r"(all|any)(?:\s+one)?\s+of\s+an\s+empty\s+(?:list|group)\s+of\s+conditions"
                         r"(?:\s+(?:is|are)\s+(?:met|true))?(?:,?\s*which\s+is\s+(?:always|never)\s+(?:true|false))?", s)
        if m:
            out.append({m.group(1): []})

        m = re.match(r"^it(?:'s|\s+is)\s+not\s+(?:the\s+case|true)\s+that\s+(.+)$", s)
        if m:
            out += [{"not": c} for c in self.parse(m.group(1))]

        m = re.match(r"^(?:(?P<all>all|each|every\s+one)|(?P<any>any(?:\s+one)?|at\s+least\s+one|one|one\s+or\s+more|either\s+one))"
                     r"\s+of\s+(?:these|the\s+following)(?:\s+(?P<n>\w+))?(?:\s+(?:things|conditions|checks))?"
                     r"(?:\s+(?:is|are|holds?|applies|apply|must\s+be|needs?\s+to\s+be|has\s+to\s+be)(?:\s+(?:true|met))?)?"
                     r"\s*:\s*(?P<rest>.+)$", s)
        if m:
            kind = "all" if m.group("all") else "any"
            n = NUMWORDS.get(m.group("n") or "", None)
            if m.group("n") and n is None and not m.group("n").isdigit():
                n = -1  # unknown word before the colon: not this pattern
            elif m.group("n") and m.group("n").isdigit():
                n = int(m.group("n"))
            if n != -1:
                out += self._list(m.group("rest"), kind, n, need_word=False)

        m = re.match(r"^(?:all\s+)?(?P<n>two|three|four|five|six|seven|\d+)\s+(?:things|conditions|checks)\b[^:]*:\s*(?P<rest>.+)$", s)
        if m and not re.search(r"\b(?:any|one\s+of|either)\b", s[:m.start("rest")]):
            n = NUMWORDS.get(m.group("n")) or int(m.group("n"))
            out += self._list(m.group("rest"), "all", n, need_word=False)

        m = re.match(r"^both\s+(.+)$", s)
        if m:
            out += self._list(m.group(1), "all", 2, need_word=True, only_word=True)

        m = re.match(r"^either\s+(.+)$", s)
        if m:
            out += self._list(m.group(1), "any", None, need_word=True)

        out += self._list(s, "all", None, need_word=True)
        out += self._list(s, "any", None, need_word=True)
        out += self.leaf(s)
        out = _dedupe(out)
        self.memo[s] = out
        return out

    def _list(self, s, kind, n, need_word, only_word=False):
        word = "and" if kind == "all" else "or"
        seps = []
        for m in SEP_RE.finditer(s):
            w = m.group(1) or m.group(2) or m.group(3)
            if w and w != word:
                continue  # the other connective can never split this list
            if only_word and not w:
                continue
            seps.append((m.start(), m.end(), w))
        if not seps or len(seps) > 14:
            return []
        results = []
        for r in range(1, len(seps) + 1):
            if n is not None and r != n - 1:
                continue
            for chosen in itertools.combinations(seps, r):
                if need_word and not any(c[2] for c in chosen):
                    continue
                items, pos = [], 0
                for a, b, _ in chosen:
                    items.append(s[pos:a])
                    pos = b
                items.append(s[pos:])
                parsed = []
                for it in items:
                    p = self.parse(it)
                    if not p:
                        break
                    parsed.append(p)
                else:
                    for combo in itertools.product(*parsed):
                        results.append({kind: list(combo)})
                if len(results) > 50:
                    raise ParseFail("too ambiguous")
        return results

    # ----------------------------------------------------------- leaves
    def leaf(self, s: str) -> list:
        if re.search(r"\b(?:both|either)\b|⟦o⟧|:", s):
            return []
        T = self.T
        found = []
        for op, rx in COMPARISONS:
            for m in rx.finditer(s):
                found.append((op, m))
        results = []
        for op, m in found:
            desc = (s[:m.start()] + " " + s[m.end():]).strip()
            units = m.groupdict().get("units") or ""
            desc = (desc + " " + units).strip()
            if op == "list":
                lop, items = T.lists[int(m.group("l"))]
                fact = classify(self._expand(desc), lop, [k for _, k in items], self)
                if fact:
                    results.append({"fact": fact, "op": lop, "value": self._list_values(fact, items)})
                continue
            if op == "is_missing":
                fact = classify(self._expand(desc), op, [], self)
                if fact:
                    results.append({"fact": fact, "op": op, "value": None})
                continue
            if op == "rail":
                v = ENUM_WORDS[m.group("v")][1]
                if classify(self._expand(desc), "eq", ["enum:rail"], self, hint="rail") == "event.rail":
                    results.append({"fact": "event.rail", "op": "eq", "value": v})
                continue
            value, kind = T.value(m.group("v"))
            fact = classify(self._expand(desc), op, [kind], self)
            if fact:
                results.append({"fact": fact, "op": op, "value": value})
        # booleans said without a comparison: "it's a transfer to a payee they have never paid before"
        fact = classify(self._expand(s), "implicit", [], self)
        if fact:
            results.append({"fact": fact, "op": "eq", "value": True})
        return _dedupe(results)

    def _expand(self, desc: str) -> str:
        if re.search(r"⟦[ql]\d+⟧", desc):
            return "⟦bad⟧"  # a stray value means we misread the leaf
        return re.sub(r"⟦p(\d+)⟧", lambda m: " " + self.T.parens[int(m.group(1))].lower() + " ", desc)

    @staticmethod
    def _list_values(fact, items):
        return [v for v, _ in items]


_NOT_AFTER = rf"(?!{UNITS}\s+or\s+(?:more|less|fewer|greater|higher|lower|longer|earlier|later))"
COMPARISONS = [
    ("is_missing", re.compile(r"\b(?:is|are|was)\s+missing\s+or\s+null\b")),
    ("list", re.compile(r"⟦l(?P<l>\d+)⟧")),
    ("neq", re.compile(rf"\b(?:is|are|was)\s+(?:not\s+equal\s+to|something\s+other\s+than|anything\s+other\s+than"
                       rf"|different\s+from)\s+(?P<v>{VAL})|\bdoes\s+not\s+equal\s+(?P<v2>{VAL})")),
    ("gte", re.compile(rf"(?:\b(?:at\s+least|no\s+less\s+than|no\s+fewer\s+than|not\s+less\s+than|not\s+fewer\s+than)"
                       rf"\s+(?P<v>{NUM})(?P<units>(?:\s+{UNIT})*)|(?P<v2>{NUM})(?P<units2>(?:\s+{UNIT})*)\s+or\s+(?:more|greater|higher|longer|later))\b")),
    ("lte", re.compile(rf"(?:\b(?:no\s+more\s+than|not\s+more\s+than|at\s+most|no\s+greater\s+than|no\s+longer\s+than)"
                       rf"\s+(?P<v>{NUM})(?P<units>(?:\s+{UNIT})*)|(?P<v2>{NUM})(?P<units2>(?:\s+{UNIT})*)\s+or\s+(?:less|fewer|lower|earlier|sooner))\b")),
    ("gt", re.compile(rf"(?<!\bno\s)(?<!\bnot\s)\b(?:more|greater|longer|later)\s+than\s+(?P<v>{NUM})(?P<units>(?:\s+{UNIT})*)\b")),
    ("lt", re.compile(rf"(?<!\bno\s)(?<!\bnot\s)\b(?:less|fewer|lower|shorter|earlier)\s+than\s+(?P<v>{NUM})(?P<units>(?:\s+{UNIT})*)\b")),
    ("rail", re.compile(rf"\b(?:sent|made|goes|going|paid|travels?|moves?)\s+(?:by|over|via|through|on|using)\s+(?:the\s+)?"
                        rf"(?P<v>npsb|beftn|rtgs|internal)(?:\s+rail)?\b")),
    ("eq", re.compile(rf"(?:\b(?:is|are|was|equals?|is\s+equal\s+to|is\s+exactly|exactly\s+equals)|'s)\s+(?:an?\s+)?(?P<v>{VAL}){_NOT_AFTER}")),
]


class _M:
    """Wrap a regex match so alternatives v2/units2 read as v/units."""

    def __init__(self, m):
        self.m = m

    def group(self, k):
        if k == "v":
            return self.m.group("v") if self.m.groupdict().get("v") is not None else self.m.group("v2")
        return self.m.group(k)

    def groupdict(self):
        d = dict(self.m.groupdict())
        if d.get("units") is None and d.get("units2") is not None:
            d["units"] = d["units2"]
        return d

    def start(self):
        return self.m.start()

    def end(self):
        return self.m.end()


def _wrap_finditer(rx):
    class W:
        def finditer(self, s):
            return (_M(m) for m in rx.finditer(s))
    return W()


COMPARISONS = [(op, _wrap_finditer(rx)) for op, rx in COMPARISONS]


# =====================================================================  keywords

def _has(d, rx):
    return re.search(rx, d) is not None


KIND_PATTERNS = [
    ("TRANSFER", r"\btransfer(?:s|red)?\b"),
    ("MFS_CASHOUT", r"\bcash[- ]?outs?\b|\bcashouts?\b|\bmfs\b"),
    ("CARD_TXN", r"\bcard\b|\bcards\b"),
    ("BILL_PAY", r"\bbill\s+payments?\b|\bbills?\b"),
    ("LOGIN", r"\blog(?:ged|ging)?[- ]?ins?\b|\blogins?\b|\bsign(?:ed)?[- ]?ins?\b"),
    ("SIM_SWAP", r"\bsim\b"),
    ("DEVICE_CHANGE", r"\bdevice\s+changes?\b|\bchanged\s+(?:their\s+|the\s+|to\s+a\s+new\s+)?devices?\b"
                      r"|\bdevices?\s+(?:was\s+|were\s+|has\s+been\s+)?changed\b|\bmoved\b.*\bdevice\b|\bswitched\s+(?:to\s+a\s+new\s+)?devices?\b|\bnew\s+device\b"),
    ("PASSWORD_RESET", r"\bpassword\b"),
]
OUT_KINDS = frozenset({"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"})


def detect(d: str) -> dict:
    sig: dict = {}
    wins = set(int(x) for x in re.findall(r"(\d+)\s+minutes?\s+(?:before|prior|leading|preceding|up\s+to)", d))
    wins |= set(int(x) for x in re.findall(r"\b(?:last|past|previous|preceding)\s+(\d+)\s+minutes?\b", d))
    if len(wins) > 1:
        raise ParseFail("two windows")
    sig["window"] = wins.pop() if wins else None
    kinds = set()
    if _has(d, r"\boutgoing\b"):
        kinds |= OUT_KINDS
    for k, rx in KIND_PATTERNS:
        if _has(d, rx):
            kinds.add(k)
    sig["kinds"] = frozenset(kinds)
    sig["failed"] = _has(d, r"\bfail(?:ed|s|ing)?\b|\bunsuccessful(?:ly)?\b")
    sig["success"] = _has(d, r"\bsuccessful(?:ly)?\b|\bsucceeded\b|\bworked\b")
    sig["big"] = _has(d, r"(?:at\s+least|of)\s+10000\b|\b10000\s+(?:taka\s+)?or\s+more\b")
    sig["small"] = _has(d, r"(?:at\s+most|no\s+more\s+than|of)\s+100\b|\b100\s+(?:taka\s+)?or\s+less\b")
    sig["newpayee"] = _has(d, r"\bnever\s+(?:been\s+)?paid\b|\bnew\s+payees?\b|\bpayee\s+is\s+new\b|\bnot\s+paid\b.*\bbefore\b"
                              r"|\bhad\s+never\b|\bhave\s+never\b|\bhas\s+never\b|\bfirst[- ]time\s+payees?\b")
    sig["inc"] = _has(d, r"\b(?:including|counting|plus|and|with)\s+(?:this|the\s+current)\s+(?:one|event|payment|transfer|cash-out|card\s+payment)\b"
                         r"|\bthis\s+one\s+(?:included|counts|too|as\s+well)\b|\b(?:this|the\s+current)\s+(?:one|event)\s+(?:also\s+)?counts\b"
                         r"|\bthis\s+one\s+also\s+counts\b")
    m = re.search(r"\b(?:different|distinct|unique|separate)\s+(?:mfs\s+)?(?:sending\s+)?"
                  r"(agents?|accounts?|senders?|payers?|customers?|people|persons?|users?|devices?)\b", d)
    sig["distinct"] = None
    if m:
        w = m.group(1)
        sig["distinct"] = ("agent_id" if w.startswith("agent") else
                           "device_id" if w.startswith("device") else
                           "customer.id" if w[:4] in ("cust", "peop", "pers", "user") else "account_id")
    sig["last_field"] = ("memo" if _has(d, r"\bmemos?\b|\bnotes?\b") else
                         "method" if _has(d, r"\bmethod\b|\bhow\b.*\breset\b") else
                         "new_device_id" if _has(d, r"\bnew\s+device\b|\bdevice\s+(?:they|it)\s+(?:moved|switched|changed)\s+to\b") else None)
    sig["since"] = _has(d, r"\bminutes?\s+(?:ago|since|have\s+passed|has\s+passed|passed|elapsed)\b|\bago\b"
                           r"|\bsince\s+(?:the|their|this|it|they|its|his|her)\b|\bhow\s+long\b|\bhow\s+many\s+minutes\b")
    sig["latest"] = _has(d, r"\b(?:latest|last|most\s+recent|previous|prior|earlier)\b")
    sig["max"] = _has(d, r"\b(?:largest|biggest|highest|maximum|max|greatest)\b")
    sig["sum"] = _has(d, r"\b(?:sum|total|combined|altogether|summed)\b|\badded\s+up\b|\badd\s+up\b")
    sig["pct"] = _has(d, r"\bpercent(?:age)?\b|%")
    sig["dev"] = _has(d, r"\b(?:same|this|that|one|the|a|single)\s+device\b(?!\s+change)")
    sig["card"] = _has(d, r"\bcard\b")
    sig["payee"] = _has(d, r"\b(?:same|this|that|the|one|a|single)\s+(?:payee|recipient|counterparty)(?:'s)?(?:\s+account)?\b(?!s)")
    sig["account"] = _has(d, r"\baccount(?:'s)?\b(?!\s+(?:was\s+)?opened)")
    sig["customer"] = _has(d, r"\bcustomers?(?:'s)?\b|\bthey\b|\btheir\b|\bthem\b|\bthis\s+person\b")
    return sig


def _measure(sig):
    if sig["last_field"] and sig["latest"] and not sig["since"] and sig["window"] is None:
        return "last"
    if sig["since"] and sig["window"] is None:
        return "since"
    if sig["max"]:
        return "max"
    if sig["sum"]:
        return "sum"
    if sig["distinct"]:
        return "distinct"
    if sig["window"] is not None:
        return "count"
    return None


FILTERS = {"_failed": "failed", "_succeeded": "success", "_big": "big", "_small": "small",
           "_new_payee": "newpayee"}


def _feature_candidates(sig):
    meas = _measure(sig)
    if meas is None or not sig["kinds"]:
        return set()
    flt_detected = {k for k in ("failed", "success", "big", "small", "newpayee") if sig[k]}
    out = set()
    for name, spec in FEATURES.items():
        if spec["kind"] != meas or spec["types"] != sig["kinds"] or spec["win"] != sig["window"]:
            continue
        flt = FILTERS.get(spec["flt"].__name__) if spec["flt"] else None
        if flt_detected != ({flt} if flt else set()):
            continue
        if meas == "distinct" and spec["field"] != sig["distinct"]:
            continue
        if meas == "last" and spec["field"] != sig["last_field"]:
            continue
        key = spec["key"]
        # a device / payee named as the shared key must be the feature's key
        if sig["dev"] and key != "device_id" and spec["field"] != "device_id":
            continue
        if key == "device_id" and not sig["dev"]:
            continue
        if sig["payee"] and key != "counterparty.account_id":
            continue
        if key == "counterparty.account_id" and not sig["payee"]:
            continue
        if key == "account_id" and sig["customer"] and not sig["account"]:
            continue
        if key == "customer.id" and sig["account"] and not sig["customer"]:
            continue
        out.add(name)
    # payee-count siblings that differ only in whether this event counts
    if len(out) > 1:
        out = {n for n in out if FEATURES[n]["inc"] == sig["inc"]}
    return out


def _no_feature_cues(sig):
    return (sig["window"] is None and not sig["since"] and not sig["max"] and not sig["sum"]
            and not sig["distinct"] and not sig["pct"])


SIMPLE = [
    # built-in facts ------------------------------------------------
    ("account.balance", lambda d, s: _has(d, r"\bbalance\b|\bcould\s+still\s+spend\b|\bavailable\b") and _no_feature_cues(s)),
    ("txn.hour", lambda d, s: _has(d, r"\bhour\b|\bo'clock\b") and _no_feature_cues(s)),
    ("txn.geo_is_home", lambda d, s: _has(d, r"\bhome\b") and _has(d, r"\b(?:place|city|district|location|area|town|geo)\b")
        and _no_feature_cues(s)),
    ("txn.amount_pct_of_monthly_avg", lambda d, s: s["pct"] and _has(d, r"\baverage\b|\bmonthly\b") and s["window"] is None),
    ("counterparty.is_new", lambda d, s: s["newpayee"] and _no_feature_cues(s) and not _has(d, r"\bdays?\b")),
    ("counterparty.first_seen_days", lambda d, s: _has(d, r"\bdays?\b") and _has(d, r"\bfirst\b") and _has(d, r"\bpa(?:id|y)")
        and s["window"] is None),
    ("counterparty.confirmed_fraud", lambda d, s: _has(d, r"\bconfirm") and _has(d, r"\bfraud")),
    ("counterparty.mins_since_beneficiary_add", lambda d, s: _has(d, r"\bbeneficiar|\b(?:added|saved)\b.*\bpayee\b")
        and _has(d, r"\bminutes?\b") and s["window"] is None),
    # event fields --------------------------------------------------
    ("event.amount", lambda d, s: _has(d, r"\bamount\b|\bsize\b") and _no_feature_cues(s) and not _has(d, r"\baverage\b")),
    ("event.customer.avg_monthly_out", lambda d, s: _has(d, r"\baverage\b") and _has(d, r"\bmonthly\b|\bmonth\b") and not s["pct"]),
    ("event.customer.account_age_days", lambda d, s: _has(d, r"\bopened\b|\baccount\s+age\b|\bold\b") and _has(d, r"\bdays?\b")),
    ("event.customer.last_active_days", lambda d, s: _has(d, r"\b(?:last\s+)?active\b|\bactivity\b|\binactive\b") and _has(d, r"\bdays?\b")),
    ("event.customer.home_geo", lambda d, s: _has(d, r"\bhome\b") and _has(d, r"\b(?:place|city|district|location|area|town|geo)\b")
        and _no_feature_cues(s)),
    ("event.geo", lambda d, s: _has(d, r"\b(?:place|city|district|location|where|area|town)\b") and not _has(d, r"\bhome\b")
        and _no_feature_cues(s)),
    ("event.memo", lambda d, s: _has(d, r"\bmemo\b|\bnote\b") and not s["latest"] and _no_feature_cues(s)),
    ("event.rail", lambda d, s: _has(d, r"\brail\b") and _no_feature_cues(s)),
    ("event.device_id", lambda d, s: _has(d, r"\bdevice\b") and not _has(d, r"\b(?:change|changed|new|old)\b") and _no_feature_cues(s)),
    ("event.agent_id", lambda d, s: _has(d, r"\bagent\b") and _no_feature_cues(s)),
    ("event.card_id", lambda d, s: _has(d, r"\bcard\b") and _has(d, r"\b(?:id|used|number)\b") and _no_feature_cues(s)),
    ("event.merchant.category", lambda d, s: _has(d, r"\bmerchant\b") and _has(d, r"\b(?:category|sells|kind|type)\b")),
    ("event.merchant.country", lambda d, s: _has(d, r"\bmerchant\b") and _has(d, r"\bcountry\b")),
    ("event.merchant.id", lambda d, s: _has(d, r"\bmerchant\b") and _has(d, r"\bid\b")),
    ("event.entry_mode", lambda d, s: _has(d, r"\bentry\s+mode\b|\bhow\s+the\s+card\s+(?:was|is)\s+used\b")),
    ("event.biller_category", lambda d, s: _has(d, r"\bbill(?:er)?\b") and _has(d, r"\b(?:category|kind|type)\b")),
    ("event.counterparty.bank", lambda d, s: _has(d, r"\bpayee(?:'s)?\b") and _has(d, r"\bbank\b") and _no_feature_cues(s)),
    ("event.counterparty.name", lambda d, s: _has(d, r"\bpayee(?:'s)?\b") and _has(d, r"\bname\b") and _no_feature_cues(s)),
    ("event.counterparty.account_id", lambda d, s: _has(d, r"\bpayee(?:'s)?\b") and _has(d, r"\baccount\b")
        and not _has(d, r"\b(?:bank|name)\b") and _no_feature_cues(s) and not s["newpayee"]),
    ("event.customer.segment", lambda d, s: _has(d, r"\bsegment\b")),
    ("event.customer.age_band", lambda d, s: _has(d, r"\bage\s+band\b|\bage\s+group\b")),
]

FACT_TYPE = {
    "account.balance": "num", "txn.hour": "num", "txn.geo_is_home": "bool",
    "txn.amount_pct_of_monthly_avg": "num", "counterparty.is_new": "bool",
    "counterparty.first_seen_days": "num", "counterparty.confirmed_fraud": "bool",
    "counterparty.mins_since_beneficiary_add": "num",
    "event.amount": "num", "event.customer.avg_monthly_out": "num",
    "event.customer.account_age_days": "num", "event.customer.last_active_days": "num",
}
for _n, _s in FEATURES.items():
    FACT_TYPE[_n] = "str" if _s["kind"] == "last" else "num"


def _ftype(fact):
    return FACT_TYPE.get(fact, "str")


def _compatible(fact, op, kinds):
    ft = _ftype(fact)
    if op == "implicit":
        return ft == "bool"
    if op == "is_missing":
        return True
    if op in ("gt", "gte", "lt", "lte"):
        return ft == "num" and kinds == ["num"]
    if op == "contains_any":
        return ft == "str"
    for k in kinds:
        if k == "typed" or k == "null":
            continue
        if k.startswith("enum:"):
            if ENUM_FACT[k[5:]] != fact:
                return False
        elif k != ft:
            return False
    return True


# words a description may contain; anything else means "we don't understand this"
ALLOWED = set("""
a an the of in to by from for on at with this that these those it it's its is are was were be been being has have
had having already made make makes making sent send sends sending did does do done there than so any all one ones
them they their they've they're theirs he she his her who which what when where how many much number count counted
counts counting times time total sum summed combined altogether added up amount amounts payment payments event events
current same ever yet still just also both ends end included including plus window before prior previous preceding
last latest most recent earlier past minute minutes ago since passed elapsed whole full rounded down customer
customer's customers account account's accounts person transfer transfers transferred mfs cash-out cash-outs cashout
cashouts cash out outs card cards bill bills payment's outgoing log logged logging login logins in-app sign signed
failed fail fails failing unsuccessful unsuccessfully successful successfully succeeded worked tried attempt attempts
attempted sim swap swapped swaps replaced device devices change changes changed changing moved switched new old
password reset resets method methods payee payee's payees recipient recipients counterparty paid pay paying never
not before first beneficiary beneficiaries added saved agent agents different distinct unique separate sender senders
payers payer people users user largest biggest highest maximum max greatest single memo memos note notes text wrote
written balance could spend available hour clock dhaka o'clock home place city district location area town geo
percent percentage average monthly month outgoing size days day old opened age active activity inactive confirmed
fraud fraudster fraudsters analysts analyst bank's bank name rail merchant merchant's category sells kind type country
id used number entry mode biller whether taka tk or and because via over through using who's other
as among sending after during while been least most
""".split())


def _explained(desc: str, sig, fact: str) -> bool:
    # "or more" / "or less" are only understood inside the two amount filters
    desc = re.sub(r"\b(?:10000\s+(?:taka\s+)?or\s+more|100\s+(?:taka\s+)?or\s+less)\b",
                  lambda m: m.group(0).split()[0], desc)
    words = re.findall(r"⟦[a-z]+\d*⟧|[a-z0-9'%+-]+", desc)
    for w in words:
        if w in ALLOWED:
            continue
        if re.fullmatch(r"\d+", w) and (int(w) == sig["window"] or (int(w) == 10000 and sig["big"])
                                         or (int(w) == 100 and sig["small"])):
            continue
        return False
    # negation is only understood inside the new-payee phrase
    neg = re.sub(r"\b(?:never\s+(?:been\s+)?paid|not\s+paid\b.*?\bbefore|(?:had|have|has)\s+never)\b", "", desc)
    if re.search(r"\bnot\b|n't\b|\bnever\b", neg):
        return False
    return True


def classify(desc: str, op: str, kinds: list, parser=None, hint=None):
    if "⟦bad⟧" in desc:
        return None
    d = " " + re.sub(r"\s+", " ", desc) + " "
    sig = detect(d)
    cands = _feature_candidates(sig)
    for name, test in SIMPLE:
        if test(d, sig):
            cands.add(name)
    # an enum value names its own field, e.g. "the customer is elderly"
    for k in kinds:
        if k.startswith("enum:"):
            f = ENUM_FACT[k[5:]]
            bare = re.sub(r"(?:\bit's|'s)|\b(?:it|is|the|this|event|one|a|an|customer|customer's|a|type|payment|transaction"
                          r"|segment|kind|of|sent|rail|age|band|group|entry|mode|card|was|used|by|verdict|analysts?)\b", "", d)
            if not bare.strip():
                cands.add(f)
    cands = {c for c in cands if _compatible(c, op, kinds)}
    if len(cands) != 1:
        return None
    fact = cands.pop()
    if not _explained(d, sig, fact):
        return None
    return fact


# =====================================================================  entry point

def parse_rule(text: str):
    """English rule text -> {"when", "decision", "reason", "freeze", "stop"} or None."""
    try:
        T = Text()
        s = _protect(text, T)
        s = _collapse_lists(s, T)
        s, decision, reason, freeze, stop = _outcome(s)
        cond = _condition_text(s)
        results = _Parser(T).parse(cond)
        if len(results) != 1:
            return None
        return {"when": results[0], "decision": decision, "reason": reason, "freeze": freeze, "stop": stop}
    except ParseFail:
        return None
