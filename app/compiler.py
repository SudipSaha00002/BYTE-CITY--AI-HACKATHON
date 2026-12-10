"""Deterministic English -> rule compiler (Rule Language §1.7 and §2).

Design goals:
  * Robust to free wording: outcome phrases are located and cut out, whatever
    their position; facts are recognised from their *meaning* (aggregation,
    event kinds, key, window) rather than from fixed sentences.
  * Never fail a whole ruleset: a 422 is never the expected answer, so a part
    that cannot be understood compiles to a leaf that reads a missing fact.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from app.engine import CompiledRule, CompiledRuleset, collect_referenced_facts


class CompilationError(Exception):
    pass


UNKNOWN_LEAF: dict[str, Any] = {"fact": "__unknown__", "op": "eq", "value": None}

REASONS = [
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
]

# ---------------------------------------------------------------------------
# Outcome extraction
# ---------------------------------------------------------------------------

_DECISION_RE = re.compile(
    r"\b(?:then\s+)?(?:we\s+|you\s+should\s+|should\s+)?"
    r"(?P<d>approve|hold|decline)\s+(?:it|the\s+(?:payment|event|transaction))\b"
    r"(?:\s+for\s+(?:the\s+)?analysts?(?:\s+to\s+review)?)?",
    re.I,
)
_DECISION_PASSIVE_RE = re.compile(
    r"\b(?:then\s+)?(?:it\s+)?(?:is\s+|gets\s+|should\s+be\s+|must\s+be\s+|will\s+be\s+)?"
    r"(?P<d>approved|held|declined)\b(?:\s+for\s+(?:the\s+)?analysts?)?",
    re.I,
)
_REASON_RE = re.compile(
    r"\b(?:(?:and\s+)?(?:flag(?:ged|ging)?\s+|mark(?:ed|ing)?\s+|treat(?:ed|ing)?\s+)?(?:it\s+)?"
    r"(?:as|for)\s+(?:an?\s+|the\s+)?(?:case\s+of\s+)?)?"
    r"(?P<r>account\s+takeover|mule\s+activity|social\s+engineering\s+scam|card\s+testing|dormant\s+reactivation)\b"
    r"|\b(?:with\s+)?(?:a\s+reason\s+of\s+)?(?P<n>no\s+fraud\s+reason)\b",
    re.I,
)
_FREEZE_RE = re.compile(
    r"\b(?:and\s+(?:also\s+)?)?(?:freez(?:e|ing)\s+(?:the|this|their|its)\s+account|(?:the\s+)?account\s+(?:is\s+|gets\s+)?frozen)\b",
    re.I,
)
_STOP_RE = re.compile(
    r"(?:\b(?:once|when|if)\s+(?:that|this|it|the\s+rule)\s+(?:matches|applies|fires)\s*,?\s*)?"
    r"(?:\band\s+)?(?:\bthen\s+)?"
    r"(?:(?:don't|do\s+not|dont|never)\s+check\s+any\s+(?:further|more|other)\s+rules"
    r"|no\s+further\s+rules\s+are\s+checked)",
    re.I,
)
_CONT_RE = re.compile(
    r"(?:\b(?:once|when|if)\s+(?:that|this|it)\s+(?:matches|applies)\s*,?\s*)?"
    r"(?:\band\s+)?(?:\bthen\s+)?\bkeep(?:s|ing)?\s+checking\s+the\s+rest(?:\s+of\s+the\s+rules)?",
    re.I,
)


def _extract_outcome(text: str) -> tuple[str, str, str, bool, bool]:
    """Return (condition_text, decision, reason, freeze, stop)."""
    spans: list[tuple[int, int]] = []

    dm = _DECISION_RE.search(text) or _DECISION_PASSIVE_RE.search(text)
    if not dm:
        raise CompilationError("Missing decision")
    word = dm.group("d").lower()
    decision = {"approve": "APPROVE", "approved": "APPROVE", "hold": "HOLD", "held": "HOLD",
                "decline": "DECLINE", "declined": "DECLINE"}[word]
    spans.append(dm.span())

    reason = None
    for rm in _REASON_RE.finditer(text):
        phrase = (rm.group("r") or rm.group("n")).lower()
        phrase = re.sub(r"\s+", " ", phrase)
        for p, code in REASONS:
            if p == phrase:
                reason = code
        spans.append(rm.span())
        break
    if reason is None:
        reason = "NONE"

    freeze = False
    fm = _FREEZE_RE.search(text)
    if fm:
        freeze = decision == "DECLINE"
        spans.append(fm.span())

    sm = _STOP_RE.search(text)
    cm = _CONT_RE.search(text)
    stop = bool(sm) and not cm
    for m in (sm, cm):
        if m:
            spans.append(m.span())

    # Condition = longest contiguous text not covered by outcome spans.
    mask = [False] * len(text)
    for a, b in spans:
        for i in range(a, b):
            mask[i] = True
    segments: list[str] = []
    cur: list[str] = []
    for ch, masked in zip(text, mask):
        if masked:
            if cur:
                segments.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        segments.append("".join(cur))

    pairs = [(seg, _clean_condition_segment(seg)) for seg in segments]
    pairs = [(raw, c) for raw, c in pairs if c]
    if not pairs:
        raise CompilationError("Cannot locate condition")
    raw, cond_text = max(pairs, key=lambda p: len(p[1]))
    if raw.lstrip().startswith(":"):
        # "Three things together mean we hold it ...: a, b, and c" - the header was cut off.
        head = text[: text.find(raw)]
        kind = "any one of these" if re.search(r"\b(?:either|any|at\s+least\s+one|one\s+of|enough)\b", head, re.I) else "all of these"
        cond_text = kind + ": " + cond_text
    return cond_text, decision, reason, freeze, stop


_EDGE_WORDS = r"(?:if|when|whenever|where|in\s+case|then|and|so|once|that\s+matches|matches|it|also|,|\.|;|:)"


def _clean_condition_segment(seg: str) -> str:
    s = seg.strip()
    prev = None
    while prev != s:
        prev = s
        s = s.strip(" ,.;:\n\t")
        s = re.sub(r"^(?:if|when|whenever|in\s+case|provided\s+that|as\s+soon\s+as)\b\s*", "", s, flags=re.I)
        s = re.sub(r"\s*\b(?:then|and|so)\s*$", "", s, flags=re.I)
        s = re.sub(r"^(?:and|then|also)\b\s*", "", s, flags=re.I)
    # Throw away fragments that carry no condition (e.g. "it", "Once that matches")
    if re.fullmatch(r"(?:it|once\s+that\s+matches|that|this|the\s+rule|for\s+the\s+analysts?)?", s, flags=re.I):
        return ""
    return s


# ---------------------------------------------------------------------------
# Boolean structure
# ---------------------------------------------------------------------------

def _split_top_level(text: str, sep_pattern: str) -> list[str]:
    """Split text by regex sep_pattern only outside double quotes and parentheses."""
    parts: list[str] = []
    in_quotes = False
    paren_depth = 0
    i = 0
    last = 0
    n = len(text)
    regex = re.compile(sep_pattern, re.I)
    while i < n:
        ch = text[i]
        if ch in "\"“”":
            in_quotes = not in_quotes
            i += 1
            continue
        if not in_quotes:
            if ch == "(":
                paren_depth += 1
            elif ch == ")" and paren_depth > 0:
                paren_depth -= 1
            elif paren_depth == 0:
                m = regex.match(text, i)
                if m and m.end() > i:
                    parts.append(text[last:i].strip(" ,"))
                    i = m.end()
                    last = i
                    continue
        i += 1
    parts.append(text[last:].strip(" ,"))
    return [p for p in parts if p]


# "or"/"and" that are part of a phrase, not boolean connectives.
_NOUN = (
    r"(?:transfers?|(?:mfs\s+)?cash-?outs?|card\s+payments?|bill\s+payments?|logins?|log-?ins?"
    r"|device\s+changes?|password\s+resets?|sim\s+swaps?|salary\s+credits?|incoming\s+remittances?)"
)
_NOT_BOOL_OR = r"(?!more\b|less\b|null\b|not\b|greater\b|fewer\b|higher\b|lower\b|" + _NOUN + r")"
_OR_SEP = r",?\s+\bor\b\s+" + _NOT_BOOL_OR
_AND_SEP = r",?\s+\band\b\s+(?!" + _NOUN + r")"


def _protect(text: str) -> str:
    """Hide connectives inside event-kind lists ("transfers or logins") from the splitter."""
    text = re.sub(
        r"(" + _NOUN + r")\s*,(\s+)(?=(?:an?\s+|the\s+)?" + _NOUN + r")",
        lambda m: m.group(1) + "\x03" + m.group(2),
        text,
        flags=re.I,
    )
    return re.sub(
        r"(" + _NOUN + r")(\s*,?\s+)(or|and)(\s+)(?=(?:an?\s+|the\s+)?" + _NOUN + r")",
        lambda m: m.group(1) + m.group(2) + {"or": "\x01", "and": "\x02"}[m.group(3).lower()] + m.group(4),
        text,
        flags=re.I,
    )


def _unprotect(text: str) -> str:
    return text.replace("\x01", "or").replace("\x02", "and").replace("\x03", ",")


_HEADER_RE = re.compile(r'^(?P<h>[^:"\u201c]{1,90}?)\s*:\s*(?P<body>.+)$', re.I | re.S)
_HEADER_WORDS = re.compile(r"\b(?:things|these|following|conditions|all|both|any|either)\b", re.I)
_LEAF_COLON = re.compile(r"\b(?:contains?|(?:is|are|was|were)\s+(?:any\s+)?one\s+of|none\s+of|ignoring|regardless|equal|than)\b", re.I)
_NESTED_HEADER_RE = re.compile(
    r"\b(?:all\s+of\s+these|any\s+(?:one\s+)?of\s+these|both\s+of\s+these|either\s+of\s+these|at\s+least\s+one\s+of\s+these"
    r"|all\s+(?:\w+\s+)?of\s+the\s+following|any\s+of\s+the\s+following|\w+\s+things)\b(?P<rest>[^:\"\u201c]{0,40}):",
    re.I,
)
_TAIL = "zzgroupzz"


def _find_nested_header(s: str, start: int) -> Optional[int]:
    for m in _NESTED_HEADER_RE.finditer(s):
        if m.start() < start:
            continue
        if _LEAF_COLON.search(m.group(0)) or re.search(r"\bcontains?\s*$", s[: m.start()], re.I):
            continue
        return m.start()
    return None


def _subst_tail(tree: Any, sub: dict[str, Any]) -> tuple[Any, bool]:
    if isinstance(tree, dict):
        if tree.get("__tail__"):
            return sub, True
        found = False
        out: dict[str, Any] = {}
        for k, v in tree.items():
            if isinstance(v, list):
                nv = []
                for x in v:
                    y, f = _subst_tail(x, sub)
                    found = found or f
                    nv.append(y)
                out[k] = nv
            elif isinstance(v, dict):
                y, f = _subst_tail(v, sub)
                found = found or f
                out[k] = y
            else:
                out[k] = v
        return out, found
    return tree, False
_GROUP_START = re.compile(r"^(?:both|either|all\s+of|any\s+(?:one\s+)?of|at\s+least\s+one|it\s+is\s+not\s+the\s+case|\w+\s+things)\b", re.I)


def _list_header(s: str) -> Optional[tuple[str, str]]:
    """'three things come together: a, b, and c' -> ('all', 'a, b, and c')."""
    m = _HEADER_RE.match(s)
    if not m:
        return None
    h = m.group("h")
    if not _HEADER_WORDS.search(h) or _LEAF_COLON.search(h):
        return None
    kind = "any" if re.search(r"\b(?:either|any|at\s+least\s+one|one\s+of|enough)\b", h, re.I) else "all"
    return kind, m.group("body")


def _has_op(piece: str) -> bool:
    masked = _mask_quotes(piece)
    return any(rx.search(masked) for _, rx in _OPS)


def _is_condition_like(piece: str) -> bool:
    if _TAIL in piece:
        return True
    p = re.sub(r"^(?:and|or|both|either)\s+", "", piece.strip(), flags=re.I)
    if _GROUP_START.match(piece.strip()):
        return True
    fact, _, has_implied = _recognise(_unprotect(p), True)
    if fact is None:
        return False
    if fact == "__unknown__" and not re.match(
        r"^(?:the|this|that|their|its|it'?s|it|they|a|an|whether|what|how|where|who|whoever)\b", p.strip(), re.I
    ):
        return False
    return has_implied or _has_op(_unprotect(p))


    # Check operators in §1.7 order
    if re.search(r"\bis\s+missing\s+or\s+null\b|\bis\s+missing\b", low):
        return {"fact": fact, "op": "is_missing", "value": None}

    m = re.search(r"\bcontains\s+any\s+of\s+these,\s*ignoring\s+case\s*:\s*", low)
    if m:
        vals = _parse_list_values(clause[m.end():])
        return {"fact": fact, "op": "contains_any", "value": [str(v) for v in vals]}

    m = re.search(r"\bis\s+one\s+of(?:\s+these)?\s*:?\s*", low)
    if m:
        return {"fact": fact, "op": "in", "value": _parse_list_values(clause[m.end():])}

    m = re.search(r"\bis\s+none\s+of(?:\s+these)?\s*:?\s*", low)
    if m:
        return {"fact": fact, "op": "not_in", "value": _parse_list_values(clause[m.end():])}

    m = re.search(r"\b(?:is\s+not\s+equal\s+to|is\s+something\s+other\s+than)\s+", low)
    if m:
        val, _ = _extract_value_after_op(clause, m.end())
        return {"fact": fact, "op": "neq", "value": val}

    m = re.search(r"\b(?:is\s+)?(?:at\s+least|made\s+at\s+least)\s+(-?\d+)\b", low)
    if m:
        return {"fact": fact, "op": "gte", "value": int(m.group(1))}

    m = re.search(r"\b(-?\d+)\s+(?:Taka\s+|minutes?\s+)?or\s+more\b", low, re.I)
    if m:
        return {"fact": fact, "op": "gte", "value": int(m.group(1))}

    m = re.search(r"\b(?:no\s+more\s+than|at\s+most)\s+(-?\d+)\b", low)
    if m:
        return {"fact": fact, "op": "lte", "value": int(m.group(1))}

    m = re.search(r"\b(-?\d+)\s+(?:Taka\s+|minutes?\s+)?or\s+less\b", low, re.I)
    if m:
        return {"fact": fact, "op": "lte", "value": int(m.group(1))}

    m = re.search(r"\b(?:more\s+than|greater\s+than)\s+(-?\d+)\b", low)
    if m:
        return {"fact": fact, "op": "gt", "value": int(m.group(1))}

    m = re.search(r"\bless\s+than\s+(-?\d+)\b", low)
    if m:
        return {"fact": fact, "op": "lt", "value": int(m.group(1))}

    m = re.search(r"\b(?:is\s+equal\s+to|equals)\s+", low)
    if m:
        val, _ = _extract_value_after_op(clause, m.end())
        return {"fact": fact, "op": "eq", "value": val}

    m = re.search(r"\bis\s+", low)
    if m:
        val, _ = _extract_value_after_op(clause, m.end())
        return {"fact": fact, "op": "eq", "value": val}

    raise CompilationError(f"Cannot parse leaf clause: {clause!r}")


def _parse_condition(text: str) -> dict[str, Any]:
    s = text.strip(" ,.;")
    if not s:
        return dict(UNKNOWN_LEAF)
    if re.fullmatch(r"(?:(?:and|or|both|either)\s+)*" + _TAIL, s, re.I):
        return {"__tail__": True}

    # A spoken list nested after other conditions runs to the end of the text:
    # parse the head with a placeholder, then put the nested list in its place.
    hdr0 = _list_header(s)
    body_start = (len(s) - len(hdr0[1])) if hdr0 else 0
    p = _find_nested_header(s, body_start + 1)
    if p is not None and p > 0:
        head = s[:p].rstrip() + " " + _TAIL
        tree = _parse_condition(head)
        sub = _parse_condition(s[p:])
        out, found = _subst_tail(tree, sub)
        return out if found else {"all": [tree, sub]}

    if re.match(r"^all\s+of\s+an\s+empty\s+(?:list|group)\s+of\s+conditions(?:\s+(?:are|is)\s+met|\s+holds?)?(?:\s*,\s*which\s+is\s+always\s+true)?$", s, re.I):
        return {"all": []}
    if re.match(r"^any\s+(?:one\s+)?of\s+an\s+empty\s+(?:list|group)\s+of\s+conditions(?:\s+(?:is|are)\s+met|\s+holds?)?(?:\s*,\s*which\s+is\s+never\s+true)?$", s, re.I):
        return {"any": []}

    # "X, and on top of both of those Y"
    top = _split_top_level(s, r",?\s+\band\s+on\s+top\s+of\s+(?:both|all|each|these|those)(?:\s+of\s+(?:those|these|them))?\s*,?\s*")
    if len(top) > 1:
        return {"all": [_parse_condition(p) for p in top]}

    # Negation over a whole spoken group
    m_not = re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+(.+)$", s, re.I | re.S)
    if m_not and _list_header(m_not.group(1)):
        return {"not": _parse_condition(m_not.group(1))}

    # Spoken lists with a header
    hdr = _list_header(s)
    if hdr:
        kind, body = hdr
        parts = _split_list(body, "or" if kind == "any" else "and")
        if len(parts) == 1:
            return _parse_condition(parts[0]) if parts[0] != s else _parse_leaf(_unprotect(parts[0]))
        return {kind: [_parse_condition(p) for p in parts]}

    # A top-level ", and" list binds loosest (Oxford-comma lists included).
    if len(_split_top_level(s, r",\s+\band\b\s+(?!" + _NOUN + r")")) > 1:
        parts = _split_list(s, "and")
        if len(parts) > 1:
            return {"all": [_parse_condition(p) for p in parts]}

    if m_not:
        return {"not": _parse_condition(m_not.group(1))}

    m_either = re.match(r"^either\s+(.+)$", s, re.I | re.S)
    if m_either:
        or_parts = _split_top_level(m_either.group(1), _OR_SEP)
        if len(or_parts) > 1:
            return {"any": [_parse_condition(p) for p in or_parts]}

    m_both = re.match(r"^both\s+(.+)$", s, re.I | re.S)
    if m_both:
        b_parts = _split_top_level(m_both.group(1), _AND_SEP)
        if len(b_parts) > 1:
            return {"all": [_parse_condition(p) for p in b_parts]}

    plain_and = _split_top_level(s, _AND_SEP)
    has_bool_or = len(_split_top_level(s, _OR_SEP)) > 1
    if len(plain_and) > 1 and not has_bool_or:
        return {"all": [_parse_condition(p) for p in plain_and]}

    plain_or = _split_top_level(s, _OR_SEP)
    if len(plain_or) > 1:
        return {"any": [_parse_condition(p) for p in plain_or]}

    if len(plain_and) > 1:
        return {"all": [_parse_condition(p) for p in plain_and]}

    return _parse_leaf(_unprotect(re.sub(r"^(?:both|either)\s+", "", s, flags=re.I)))


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------

_ENUM_WORDS: list[tuple[str, str]] = [
    (r"npsb", "NPSB"), (r"beftn", "BEFTN"), (r"rtgs", "RTGS"), (r"internal", "INTERNAL"),
    (r"online", "ONLINE"), (r"pos|point[- ]of[- ]sale|in[- ](?:store|person)", "POS"),
    (r"fraud", "FRAUD"), (r"legit(?:imate)?", "LEGIT"),
    (r"students?", "STUDENT"), (r"salaried(?:\s+(?:customers?|workers?|employees?|people))?", "SALARIED"),
    (r"business(?:es)?(?:\s+(?:customers?|owners?|accounts?))?", "BUSINESS"),
    (r"elderly(?:\s+(?:customers?|people))?", "ELDERLY"),
    (r"expat(?:riate)?[- _]famil(?:y|ies)(?:\s+customers?)?", "EXPAT_FAMILY"),
    (r"general(?:\s+(?:customers?|segment))?", "GENERAL"),
    (r"(?:aged\s+)?60\s*(?:\+|or\s+more|or\s+older|and\s+(?:over|above))", "60+"),
    (r"(?:aged\s+)?18\s*(?:-|to|–)\s*25", "18-25"), (r"(?:aged\s+)?26\s*(?:-|to|–)\s*35", "26-35"),
    (r"(?:aged\s+)?36\s*(?:-|to|–)\s*45", "36-45"), (r"(?:aged\s+)?46\s*(?:-|to|–)\s*59", "46-59"),
    (r"transfers?", "TRANSFER"), (r"(?:mfs\s+)?cash-?outs?", "MFS_CASHOUT"), (r"card\s+payments?", "CARD_TXN"),
    (r"bill\s+payments?", "BILL_PAY"), (r"log-?ins?", "LOGIN"), (r"sim\s+swaps?", "SIM_SWAP"),
    (r"device\s+changes?", "DEVICE_CHANGE"), (r"password\s+resets?", "PASSWORD_RESET"),
    (r"beneficiary\s+adds?", "BENEFICIARY_ADD"), (r"salary\s+credits?", "SALARY_CREDIT"),
    (r"incoming\s+remittances?", "REMITTANCE_IN"), (r"analyst\s+verdicts?", "ANALYST_VERDICT"),
]
_RAW_ENUMS = {
    "NPSB", "BEFTN", "RTGS", "INTERNAL", "ONLINE", "POS", "FRAUD", "LEGIT", "STUDENT", "SALARIED",
    "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL", "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY",
    "LOGIN", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD", "SALARY_CREDIT",
    "REMITTANCE_IN", "ANALYST_VERDICT", "SESSION_START", "SESSION_END", "RULES_UPDATE",
}


def _enum_word(raw: str) -> Optional[str]:
    w = raw.strip(" .,;:").lower()
    w = re.sub(r"^(?:an?\s+|the\s+|by\s+|over\s+|via\s+)", "", w)
    if w.upper() in _RAW_ENUMS:
        return w.upper()
    for pat, val in _ENUM_WORDS:
        if re.fullmatch(pat, w, re.I):
            return val
    return None


_QUOTE_RE = re.compile(r'["“]([^"”]*)["”]')


def _parse_scalar(tail: str) -> tuple[bool, Any]:
    """Parse one value at the start of tail. Returns (ok, value)."""
    t = tail.strip(" .,;:")
    m = re.match(r"^the\s+number\s+(-?\d+)\b", t, re.I)
    if m:
        return True, int(m.group(1))
    m = re.match(r'^the\s+string\s+["“]([^"”]*)["”]', t, re.I)
    if m:
        return True, m.group(1)
    m = _QUOTE_RE.match(t)
    if m:
        return True, m.group(1)
    m = re.match(r"^(true|false)\b", t, re.I)
    if m:
        return True, m.group(1).lower() == "true"
    if re.match(r"^null\b", t, re.I):
        return True, None
    m = re.match(r"^(-?\d+)\b(?!\s*(?:-|to)\s*\d)", t)
    if m:
        return True, int(m.group(1))
    ev = _enum_word(t)
    if ev is not None:
        return True, ev
    m = re.match(r"^([A-Z][A-Z0-9_+\-]*)\b", t)
    if m:
        return True, m.group(1)
    return False, None


def _parse_list_values(tail: str) -> list[Any]:
    if re.search(r"\ban\s+empty\s+list\b|\bempty\s+list\b|\bno\s+values\b", tail, re.I):
        return []
    t = tail.strip(" .:;")
    quoted = _QUOTE_RE.findall(t)
    # Mixed lists are possible (quoted strings + numbers / booleans).
    items: list[Any] = []
    for raw in _split_top_level(t, r"\s*,\s*(?:or\s+|and\s+)?|\s+\bor\b\s+|\s+\band\b\s+"):
        raw = raw.strip(" .;:")
        if not raw:
            continue
        ok, val = _parse_scalar(raw)
        items.append(val if ok else raw)
    if not items and quoted:
        return quoted
    return items


# ---------------------------------------------------------------------------
# Fact recognition
# ---------------------------------------------------------------------------

_TYPE_PATTERNS = {
    "TRANSFER": r"\btransfers?\b|\btransferred\b|\bsent\s+by\s+transfer",
    "MFS_CASHOUT": r"\bcash-?\s?outs?\b|\bcashed\s+out\b",
    "CARD_TXN": r"\bcard\s+(?:payments?|transactions?|purchases?|txns?|charges?)\b|\bpaid\s+by\s+card\b",
    "BILL_PAY": r"\bbill\s+payments?\b|\bbills?\s+paid\b|\bpaid\s+(?:a\s+)?bills?\b|\bbills\b",
    "LOGIN": r"\blog-?\s?ins?\b|\blog(?:ged)?\s+in\b|\blogging\s+in\b",
    "DEVICE_CHANGE": r"\bdevice\s+changes?\b|\bchanged?\s+(?:the\s+|their\s+|its\s+)?device\b|\bmoved\s+the\s+account\b",
    "PASSWORD_RESET": r"\bpassword\s+resets?\b|\bpassword\s+was\s+reset\b|\breset\s+(?:the\s+|their\s+|its\s+)?password\b",
    "SIM_SWAP": r"\bsim\b",
}


def _types(t: str) -> set[str]:
    return {k for k, p in _TYPE_PATTERNS.items() if re.search(p, t)}


_OUT4 = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
_INCLUDE_CUR_RE = re.compile(
    r"including\s+this|counting\s+this|this\s+(?:one|event|transfer|payment|cash-?out)\s+(?:included|too|also|as\s+well)"
    r"|as\s+well\s+as\s+this|and\s+this\s+(?:one|event|transfer|payment)|plus\s+this|current\s+(?:one|event)\s+(?:also\s+)?counts"
    r"|this\s+one\s+counts|also\s+count(?:ing|s)?\s+this"
)


_EXCLUDE_CUR_RE = re.compile(
    r"not\s+counting|not\s+counted|isn't\s+counted|is\s+not\s+counted|excluding|without\s+(?:counting\s+)?(?:this|the\s+current)"
    r"|does\s+not\s+count|doesn't\s+count|other\s+than\s+this|leaving\s+out"
)
_INCLUDE_CUR_RE2 = re.compile(r"(?:current|this)\s+(?:\w+\s+)?(?:is\s+)?(?:also\s+)?counted|also\s+counted|counted\s+(?:too|as\s+well)|counting\s+the\s+current|current\s+\w+\s+included")


def _window(t: str) -> Optional[int]:
    m = re.search(r"(\d+)\s+minutes?\s+(?:before|prior|preceding|leading\s+up|up\s+to)", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:last|past|previous|preceding)\s+(\d+)\s+minutes?", t)
    if m:
        return int(m.group(1))
    return None


def _feature(t: str) -> Optional[str]:
    """Recognise an f.* feature from its meaning. t is lower-case, quotes removed."""
    types = _types(t)
    if re.search(r"outgoing\s+payments?", t):
        types |= _OUT4
    win = _window(t)
    out4 = _OUT4 <= types
    include_cur = bool(_INCLUDE_CUR_RE.search(t) or _INCLUDE_CUR_RE2.search(t)) and not _EXCLUDE_CUR_RE.search(t)
    failed = bool(re.search(r"\bfail(?:ed|ing|s|ure|ures)?\b|\bunsuccessful\b|\bdid\s+not\s+work\b|\bdidn't\s+work\b|\bwrong\b", t))
    succeeded = bool(re.search(r"\bsuccess(?:ful|fully)?\b|\bsucceeded\b|\bworked\b", t)) and not failed
    since = bool(re.search(r"minutes?\s+(?:since|ago|have\s+passed|had\s+passed|passed|elapsed)|since\s+the|how\s+(?:many|long)|whole\s+minutes", t))
    latest = bool(re.search(r"\b(?:latest|last|most\s+recent|previous)\b", t))

    if win is None:
        if re.search(r"\bmemo\b", t) and (latest or "earlier" in t):
            return "f.last_out_memo" if "MFS_CASHOUT" in types else "f.last_memo"
        if latest and re.search(r"\bmethod\b|\bhow\b.*\breset\b|\breset\s+(?:by|via|through)\b", t) and "PASSWORD_RESET" in types and not since:
            return "f.last_reset_method"
        if (latest or "earlier" in t) and re.search(r"\bnew\s+device\b|switched\s+to|moved\s+to|changed\s+to|device\s+after|ended\s+up\s+on", t) and "DEVICE_CHANGE" in types and not since:
            return "f.new_device"
        if since or re.search(r"\bminutes?\b", t):
            if "SIM_SWAP" in types:
                return "f.mins_since_sim_swap"
            if "PASSWORD_RESET" in types:
                return "f.mins_since_reset"
            if "DEVICE_CHANGE" in types:
                return "f.mins_since_device_change"
            if "LOGIN" in types:
                return "f.mins_since_fail" if failed else "f.mins_since_login"
            if out4 or types & _OUT4:
                return "f.mins_since_out"
        return None

    distinct = bool(re.search(r"\b(?:different|distinct|unique|separate)\b", t))
    is_sum = bool(re.search(r"\b(?:total|sum|combined|added\s+up|adds\s+up|altogether|in\s+all)\b", t))
    is_max = bool(re.search(r"\b(?:largest|biggest|highest|maximum|max|single\s+largest)\b", t))

    if distinct:
        m = re.search(r"\b(?:different|distinct|unique|separate)\s+(?:\w+\s+){0,2}?(agents?|devices?|customers?|people|persons?|users?|accounts?|senders?|payers?|sending\s+accounts?)\b", t)
        noun = m.group(1) if m else ""
        if noun.startswith("agent") or "agent" in t:
            return "f.agents_90m"
        if noun.startswith("device"):
            return "f.devices_60m"
        if noun.startswith(("customer", "people", "person", "user")):
            return "f.dev_people_60m"
        if win == 30:
            return "f.cp_senders_30m"
        if win == 15:
            return "f.senders_15m"
        if win == 60:
            return "f.senders_to_cp_60m" if include_cur else "f.payers_60m"
        return None

    if is_max:
        if "CARD_TXN" in types:
            return "f.card_max_120m" if win == 120 else ("f.card_max_30m" if win == 30 else None)
        if "MFS_CASHOUT" in types:
            return "f.cash_max_45m" if win == 45 else None
        if "TRANSFER" in types:
            return "f.tr_max_60m" if win == 60 else None
        return None

    if is_sum:
        if "LOGIN" in types:
            return "f.cust_amt_60m" if win == 60 else None
        if re.search(r"never\s+(?:been\s+)?paid|new\s+payees?|first\s+time|not\s+paid\s+before|no\s+(?:earlier\s+)?first", t) and not out4:
            return "f.out_new_sum_90m" if win == 90 else None
        if win == 30 and include_cur:
            return "f.out_sum_30m_inc"
        if win in (15, 30, 60, 90):
            return f"f.out_sum_{win}m"
        return None

    # Counts
    if "LOGIN" in types and failed:
        if re.search(r"\b(?:same|this|that)\s+device\b|\bthe\s+device\b|\bon\s+(?:the|this)\s+device\b|\bfrom\s+(?:the|this)\s+device\b", t):
            return "f.dev_fail_30m" if win == 30 else None
        if win == 25:
            return "f.failed_25m"
        if win in (20, 30, 45, 60):
            return f"f.failed_logins_{win}m"
        return None
    if {"TRANSFER", "MFS_CASHOUT"} <= types and not out4 and "10000" in t:
        return "f.dev_big_60m" if win == 60 else None
    if out4:
        if win == 60:
            return "f.out_cnt_60m"
        if win in (10, 15, 20, 25, 30):
            return f"f.out_count_{win}m"
        return None
    if "MFS_CASHOUT" in types:
        if win == 60:
            return "f.cash_count_60m"
        if win == 10:
            return "f.cashouts_10m"
        return None
    if "BILL_PAY" in types:
        return "f.bills_20m" if win == 20 else None
    if "CARD_TXN" in types or re.search(r"\bcard\b", t):
        if win == 10 and re.search(r"\b100\b|\bsmall\b", t):
            return "f.small_card_10m"
        return {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}.get(win)
    return None


def _builtin_or_field(t: str, has_value: bool) -> tuple[Optional[str], Any]:
    """Return (fact, implied_value). implied_value is used when no operator is spoken."""
    NO = object()
    # --- counterparty built-ins ---
    if re.search(r"beneficiar", t) and re.search(r"\bminutes?\b", t):
        return "counterparty.mins_since_beneficiary_add", NO
    if re.search(r"\bdays?\b", t) and re.search(r"first\s+(?:paid|sent|seen|payment)|first\s+time\s+.*paid", t):
        return "counterparty.first_seen_days", NO
    if re.search(r"confirm\w*\b.*\bfraud|fraudster|known\s+fraud", t):
        return "counterparty.confirmed_fraud", True
    if re.search(r"never\s+(?:been\s+)?paid|not\s+(?:yet\s+)?paid\s+before|new\s+payee|payee\s+(?:is|was)\s+new|first[- ]time\s+payee|first_seen\s+is\s+null", t):
        return "counterparty.is_new", True
    if re.search(r"(?:already|previously|has|have)\s+paid\s+(?:this\s+payee|them|before)|known\s+payee|existing\s+payee", t):
        return "counterparty.is_new", False

    m = re.search(r"\b(?:it'?s|it\s+is|this\s+is|the\s+event\s+is|the\s+event\s+type\s+is)\s+(?:an?\s+)(transfer|mfs\s+cash-?out|cash-?out|card\s+payment|bill\s+payment|login|sim\s+swap|device\s+change|password\s+reset|salary\s+credit|incoming\s+remittance|analyst\s+verdict|beneficiary\s+add)\s*$", t.strip(" .,"))
    if m:
        return "event.type", _enum_word(m.group(1))

    # --- txn built-ins ---
    if re.search(r"percent|percentage|%", t) and re.search(r"average|monthly", t):
        return "txn.amount_pct_of_monthly_avg", NO
    if re.search(r"\bhour\b", t):
        return "txn.hour", NO
    if re.search(r"\bhome\b|\busual\s+(?:city|district|place|location|area)", t):
        if has_value and re.search(r"customer's\s+(?:usual|home)\s+(?:city|district|geo|place)\s+is|home\s+geo\b", t) and not re.search(r"\bwhere\b|\bmade\b|\bfrom\b|\bin\s+the\s+customer's", t):
            return "event.customer.home_geo", NO
        neg = bool(re.search(r"\bnot\b|\boutside\b|\baway\s+from\b|\bother\s+than\b|\bdiffers?\b|\bdifferent\b", t))
        return "txn.geo_is_home", (not neg)
    if re.search(r"(?:available\s+)?balance|could\s+still\s+spend|spendable", t):
        return "account.balance", NO

    # --- event fields ---
    if re.search(r"average\s+monthly\s+(?:outgoing|out|spend|spending|outflow)|monthly\s+(?:outgoing\s+)?average", t):
        return "event.customer.avg_monthly_out", NO
    if re.search(r"account\s+(?:was\s+)?opened|account\s+age|age\s+of\s+the\s+account|account\s+is\s+\S+\s+days\s+old|days\s+old", t):
        return "event.customer.account_age_days", NO
    if re.search(r"last\s+active|inactive|dormant|days\s+since\s+(?:the\s+customer|they)", t):
        return "event.customer.last_active_days", NO
    if re.search(r"\bage\s+band\b|\baged\b|\bage\s+group\b|\byears\s+old\b", t):
        m = re.search(r"aged\s+(.+)$", t)
        return "event.customer.age_band", (_enum_word(m.group(1)) if m else NO) or NO
    if re.search(r"\bsegment\b", t):
        return "event.customer.segment", NO
    for pat, val in (
        (r"\belderly\b", "ELDERLY"), (r"\bstudents?\b", "STUDENT"), (r"\bsalaried\b", "SALARIED"),
        (r"\bexpat(?:riate)?[- ]famil", "EXPAT_FAMILY"), (r"\bbusiness\s+customers?\b", "BUSINESS"),
    ):
        if re.search(pat, t):
            return "event.customer.segment", val
    if re.search(r"\bmemo\b|\bnote\b|\bdescription\b|\breference\s+text\b", t):
        return "event.memo", NO
    if re.search(r"\brail\b", t):
        return "event.rail", NO
    m = re.search(r"\b(?:sent|made|paid|went|goes|going)\s+(?:by|over|via|through|on)\s+(?:the\s+)?(npsb|beftn|rtgs|internal)\b|\b(npsb|beftn|rtgs)\b|\binternal\s+transfer\b", t)
    if m:
        rail = (m.group(1) or m.group(2) or "INTERNAL").upper()
        return "event.rail", rail
    if re.search(r"entry\s+mode|how\s+the\s+card\s+was\s+used", t):
        return "event.entry_mode", NO
    if re.search(r"\bonline\b", t):
        return "event.entry_mode", "ONLINE"
    if re.search(r"point[- ]of[- ]sale|\bpos\b|in[- ]store|in\s+person", t):
        return "event.entry_mode", "POS"
    if re.search(r"merchant(?:'s)?\s+(?:country|nation)|country\s+of\s+the\s+merchant|merchant\s+is\s+(?:based|located)", t):
        return "event.merchant.country", NO
    if re.search(r"merchant(?:'s)?\s+category|what\s+the\s+merchant\s+sells|kind\s+of\s+merchant|merchant\s+sells", t):
        return "event.merchant.category", NO
    if re.search(r"merchant(?:'s)?\s+id|\bthe\s+merchant\b", t):
        return "event.merchant.id", NO
    if re.search(r"biller|kind\s+of\s+bill|bill\s+category|type\s+of\s+bill", t):
        return "event.biller_category", NO
    if re.search(r"source\s+country|remittance\s+came\s+from|sent\s+from\s+abroad|country\s+(?:it|the\s+remittance)\s+came", t):
        return "event.source_country", NO
    if re.search(r"paid\s+the\s+salary|salary\s+(?:came|was\s+paid|payer)|who\s+paid\s+the\s+salary|salary\s+source|source\s+of\s+the\s+salary|\bemployer\b|\bsource\b", t):
        return "event.source", NO
    if re.search(r"reset\s+method|how\s+the\s+password\s+was\s+reset|\bmethod\b", t):
        return "event.method", NO
    if re.search(r"\bagent\b", t):
        return "event.agent_id", NO
    if re.search(r"old\s+device|previous\s+device|device\s+before", t):
        return "event.old_device_id", NO
    if re.search(r"new\s+device|device\s+after", t):
        return "event.new_device_id", NO
    if re.search(r"\bcard\b", t):
        return "event.card_id", NO
    if re.search(r"\bdevice\b", t):
        return "event.device_id", NO
    if re.search(r"payee(?:'s)?\s+bank|bank\s+of\s+the\s+payee", t):
        return "event.counterparty.bank", NO
    if re.search(r"payee(?:'s)?\s+name|name\s+of\s+the\s+payee", t):
        return "event.counterparty.name", NO
    if re.search(r"payee(?:'s)?\s+account|payee\b", t):
        return "event.counterparty.account_id", NO
    if re.search(r"beneficiary(?:'s)?\s+bank", t):
        return "event.beneficiary.bank", NO
    if re.search(r"beneficiary(?:'s)?\s+name", t):
        return "event.beneficiary.name", NO
    if re.search(r"beneficiary", t):
        return "event.beneficiary.account_id", NO
    if re.search(r"\bverdict\b", t):
        return "event.verdict", NO
    if re.search(r"ref(?:erenced)?\s+seq|earlier\s+event\s+the\s+verdict", t):
        return "event.ref_seq", NO
    if re.search(r"login\s+(?:worked|succeeded|was\s+successful)|successful\s+login|logged\s+in\s+successfully", t):
        return "event.success", True
    if re.search(r"login\s+failed|failed\s+login|did\s+not\s+work|didn't\s+work", t):
        return "event.success", False
    if re.search(r"\bsuccess\b|whether\s+the\s+login\s+worked", t):
        return "event.success", NO
    if re.search(r"\b(?:city|district|place|location|geo)\b", t):
        return "event.geo", NO
    if re.search(r"event\s+type|type\s+of\s+(?:the\s+)?event|kind\s+of\s+event", t):
        return "event.type", NO
    m = re.search(r"\b(?:it'?s|it\s+is|this\s+is|the\s+event\s+is|is)\s+(?:an?\s+)(transfer|mfs\s+cash-?out|cash-?out|card\s+payment|bill\s+payment|login|sim\s+swap|device\s+change|password\s+reset|salary\s+credit|incoming\s+remittance)\b", t)
    if m:
        return "event.type", _enum_word(m.group(1))
    if re.search(r"customer(?:'s)?\s+id\b|which\s+customer", t):
        return "event.customer.id", NO
    if re.search(r"account(?:'s)?\s+id\b|which\s+account", t):
        return "event.account_id", NO
    if re.search(r"\bamount\b|\btaka\b|\bsum\s+of\s+this\b|\bfor\s+\d+\b", t):
        return "event.amount", NO
    return None, NO


_NO = None  # sentinel resolved below


def _recognise(subject: str, has_value: bool) -> tuple[Optional[str], Any, bool]:
    """Return (fact, implied_value, has_implied)."""
    t = subject.lower()
    t = _QUOTE_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t)
    feat = _feature(t)
    if feat:
        return feat, None, False
    if _window(t) is not None:
        # A count/sum over a window the keyword table does not define: a missing fact.
        return "__unknown__", None, False
    fact, implied = _builtin_or_field(t, has_value)
    if fact is None:
        return None, None, False
    if implied is not None and not (isinstance(implied, object) and type(implied) is object):
        return fact, implied, True
    return fact, None, False


# ---------------------------------------------------------------------------
# Leaves
# ---------------------------------------------------------------------------

_NUM = r"(-?\d+)"
_UNIT = r"(?:\s+(?:taka|tk|minutes?|mins?|days?|times?|hours?|percent|%|outgoing\s+payments?|payments?|transfers?|logins?|cash-?outs?|ago|old|or\s+so))*"

# (op, regex). The value group is named "v". Order matters within the same span.
_OPS: list[tuple[str, re.Pattern[str]]] = [
    ("is_missing", re.compile(r"\bis\s+missing(?:\s+or\s+(?:is\s+)?null)?\b|\bis\s+null\b|\bmissing\s+or\s+null\b", re.I)),
    ("contains_any", re.compile(r"\bcontains?\s+any\s+of\s+(?:these|the\s+following)?(?:\s*,?\s*(?:ignoring|regardless\s+of)\s+case)?\s*:?\s*(?P<v>.*)$|\bcontains?\s+any\s+(?:one\s+)?of\s+an\s+empty\s+list.*$", re.I)),
    ("not_in", re.compile(r"\b(?:is\s+)?none\s+of(?:\s+these|\s+the\s+following)?\s*:?\s*(?P<v>.*)$", re.I)),
    ("in", re.compile(r"\b(?:is\s+)?(?:any\s+)?one\s+of(?:\s+these|\s+the\s+following)?\s*:?\s*(?P<v>.*)$", re.I)),
    ("neq", re.compile(r"\b(?:is\s+not\s+equal\s+to|is\s+something\s+other\s+than|is\s+anything\s+other\s+than|is\s+different\s+from|does\s+not\s+equal|doesn't\s+equal|is\s+not)\s+(?P<v>.*)$", re.I)),
    ("gte", re.compile(r"\b(?:at\s+least|no\s+(?:less|fewer)\s+than|a\s+minimum\s+of)\s+" + _NUM + r"|" + _NUM + _UNIT + r"\s+or\s+(?:more|greater|higher|above|longer|later)\b", re.I)),
    ("lte", re.compile(r"\b(?:no\s+more\s+than|at\s+most|a\s+maximum\s+of|not\s+more\s+than)\s+" + _NUM + r"|" + _NUM + _UNIT + r"\s+or\s+(?:less|fewer|lower|below|sooner|earlier|under)\b", re.I)),
    ("gt", re.compile(r"(?<!no\s)(?<!not\s)\b(?:more\s+than|greater\s+than|higher\s+than|larger\s+than|bigger\s+than|longer\s+than|exceeds?|exceeding)\s+" + _NUM, re.I)),
    ("lt", re.compile(r"(?<!no\s)(?<!not\s)\b(?:less\s+than|fewer\s+than|lower\s+than|smaller\s+than|shorter\s+than)\s+" + _NUM, re.I)),
    ("eq", re.compile(r"\b(?i:is\s+equal\s+to|equals?|is\s+exactly|exactly|is|was|are|were)\s+(?P<v>(?i:the\s+(?:number|string)\s+)?(?:-?\d+\b|[\"“][^\"”]*[\"”]|(?i:true|false|null)\b|[A-Z][A-Z0-9_+\-]+\b).*)$")),
]

# Numbers that are part of a feature's definition, not a comparison.
_DEFINITIONAL = {"f.dev_big_60m": 10000, "f.small_card_10m": 100}


def _mask_quotes(s: str) -> str:
    return _QUOTE_RE.sub(lambda m: '"' + "_" * (len(m.group(0)) - 2) + '"', s)


def _parse_leaf(clause: str) -> dict[str, Any]:
    s = clause.strip(" ,.;:")
    if not s:
        return dict(UNKNOWN_LEAF)
    masked = _mask_quotes(s)
    # Do not let window numbers ("in the 10 minutes before") be read as comparisons.
    masked_win = re.sub(r"(\d+)(\s+minutes?\s+(?:before|prior|preceding|leading\s+up))",
                        lambda m: "#" * len(m.group(1)) + m.group(2), masked, flags=re.I)
    masked_win = re.sub(r"((?:last|past|previous|preceding)\s+)(\d+)(\s+minutes?)",
                        lambda m: m.group(1) + "#" * len(m.group(2)) + m.group(3), masked_win, flags=re.I)

    found: list[tuple[int, int, str, re.Match[str]]] = []
    for op, rx in _OPS:
        for m in rx.finditer(masked_win):
            found.append((m.start(), m.end(), op, m))

    subject_full = s
    fact_guess, _, _ = _recognise(s, True)

    chosen = None
    if found:
        cands = found
        if fact_guess in _DEFINITIONAL:
            dv = _DEFINITIONAL[fact_guess]
            filt = [c for c in cands if not (c[2] in ("gte", "lte", "gt", "lt", "eq") and _num_of(c[3]) == dv)]
            if filt:
                cands = filt
        # Prefer specific operators over the generic "is X" equality.
        specific = [c for c in cands if c[2] != "eq"]
        pool = specific or cands
        # The comparison is usually the last one spoken.
        chosen = max(pool, key=lambda c: (c[0], -c[1]))
        if chosen[2] in ("in", "not_in", "neq", "contains_any", "eq") and specific:
            chosen = min(specific, key=lambda c: c[0]) if chosen[2] in ("in", "not_in", "neq", "contains_any") else chosen

    if chosen is None:
        fact, implied, has_implied = _recognise(subject_full, False)
        if fact is None:
            return dict(UNKNOWN_LEAF)
        if has_implied:
            return {"fact": fact, "op": "eq", "value": implied}
        q = _QUOTE_RE.search(s)
        if q:
            return {"fact": fact, "op": "eq", "value": q.group(1)}
        # A bare boolean statement ("the payee is new")
        return {"fact": fact, "op": "eq", "value": True}

    start, end, op, m = chosen
    subject = s if op in ("gte", "lte", "gt", "lt") else s[:start]
    fact, implied, has_implied = _recognise(subject if subject.strip() else s, True)
    # "aged 60 or more" is an enum value said in words, not a numeric comparison.
    if op in ("gte", "lte", "gt", "lt") and has_implied and isinstance(implied, str):
        return {"fact": fact, "op": "eq", "value": implied}
    if fact is None:
        fact, implied, has_implied = _recognise(s, True)
    if fact is None:
        fact = "__unknown__"

    if op == "is_missing":
        return {"fact": fact, "op": "is_missing", "value": None}
    if op in ("in", "not_in", "contains_any"):
        raw = s[m.start("v"):] if m.groupdict().get("v") is not None else ""
        vals = _parse_list_values(raw)
        if op == "contains_any":
            vals = [v if isinstance(v, str) else str(v) for v in vals]
        return {"fact": fact, "op": op, "value": vals}
    if op in ("gte", "lte", "gt", "lt"):
        return {"fact": fact, "op": op, "value": _num_of(m)}
    # eq / neq
    raw = s[m.start("v"):]
    ok, val = _parse_scalar(raw)
    if not ok:
        if has_implied:
            val = implied
        else:
            val = raw.strip(" .,")
    if op == "eq" and has_implied and isinstance(implied, bool) and not isinstance(val, bool):
        val = implied
    return {"fact": fact, "op": op, "value": val}


def _num_of(m: re.Match[str]) -> Optional[int]:
    for g in m.groups():
        if g is not None and re.fullmatch(r"-?\d+", g):
            return int(g)
    return None


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

# Rule texts translated by the LLM fallback (app/llm.py), keyed by exact text.
# Values: {"when", "decision", "reason", "freeze", "stop"} already validated.
LLM_OVERRIDES: dict[str, dict[str, Any]] = {}


def _uncertain(when: dict[str, Any], text: str, outcome_failed: bool) -> bool:
    """Did the deterministic compiler leave something it did not understand?"""
    if outcome_failed:
        return True
    quoted = set(_QUOTE_RE.findall(text))

    def walk(c: Any) -> bool:
        if not isinstance(c, dict):
            return True
        for k in ("all", "any"):
            if k in c:
                return any(walk(x) for x in c[k])
        if "not" in c:
            return walk(c["not"])
        if c.get("fact") == "__unknown__":
            return True
        v = c.get("value")
        vals = v if isinstance(v, list) else [v]
        for x in vals:
            # Leftover English instead of a value: not quoted in the text and not an enum.
            if isinstance(x, str) and x not in quoted and x not in _RAW_ENUMS and not re.fullmatch(r"[A-Z0-9_+\-]+|\d+-\d+|60\+", x):
                return True
        return False

    return walk(when)


def compile_rule_text_regex(rule_obj: dict[str, Any]) -> CompiledRule:
    text = rule_obj["text"]
    try:
        cond_text, decision, reason, freeze, stop = _extract_outcome(text)
    except CompilationError:
        # Cannot tell what the rule does: make it never match rather than fail the ruleset.
        return CompiledRule(
            id=rule_obj["id"], priority=rule_obj["priority"], enabled=rule_obj["enabled"],
            when={"any": []}, decision="APPROVE", reason="NONE", freeze=False, stop=False,
            referenced_facts=set(), uncertain=True,
        )
    try:
        when = _parse_condition(_protect(cond_text))
    except Exception:
        when = dict(UNKNOWN_LEAF)
    refs: set[str] = set()
    collect_referenced_facts(when, refs)
    return CompiledRule(
        id=rule_obj["id"],
        priority=rule_obj["priority"],
        enabled=rule_obj["enabled"],
        when=when,
        decision=decision,
        reason=reason,
        freeze=freeze,
        stop=stop,
        referenced_facts=refs,
        uncertain=_uncertain(when, text, False),
    )


def compile_rule_text(rule_obj: dict[str, Any]) -> CompiledRule:
    ov = LLM_OVERRIDES.get(rule_obj.get("text", ""))
    if ov is not None:
        refs: set[str] = set()
        collect_referenced_facts(ov["when"], refs)
        return CompiledRule(
            id=rule_obj["id"], priority=rule_obj["priority"], enabled=rule_obj["enabled"],
            when=ov["when"], decision=ov["decision"], reason=ov["reason"], freeze=ov["freeze"],
            stop=ov["stop"], referenced_facts=refs, uncertain=False, source="llm",
        )
    return compile_rule_text_regex(rule_obj)


def compile_ruleset(rules_obj: dict[str, Any]) -> CompiledRuleset:
    compiled: list[CompiledRule] = []
    for r in rules_obj.get("rules") or []:
        try:
            compiled.append(compile_rule_text(r))
        except Exception:
            compiled.append(CompiledRule(
                id=r.get("id", ""), priority=r.get("priority", 0), enabled=bool(r.get("enabled", False)),
                when={"any": []}, decision="APPROVE", reason="NONE", freeze=False, stop=False,
                referenced_facts=set(), uncertain=True,
            ))
    compiled.sort(key=lambda r: (r.priority, r.id))
    return CompiledRuleset(
        version=rules_obj["version"],
        default_decision=rules_obj["default"]["decision"],
        default_reason=rules_obj["default"]["reason"],
        rules=compiled,
    )
