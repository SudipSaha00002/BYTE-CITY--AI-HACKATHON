from __future__ import annotations

import re
from typing import Any, Optional

from app.engine import CompiledRule, CompiledRuleset, collect_referenced_facts


class CompilationError(Exception):
    pass


REASON_MAP = [
    ("account takeover", "ACCOUNT_TAKEOVER"),
    ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
    ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"),
    ("no fraud reason", "NONE"),
]

OUTCOME_RE = re.compile(
    r"(?:^|\.\s*|,\s*then\s+|\s+then\s+)"
    r"(?P<outcome>(?:approve|hold|decline)\s+it\b.*?"
    r"(?:don't check any further rules|do not check any further rules|keep checking the rest)\.?)",
    re.IGNORECASE | re.DOTALL,
)


def _extract_outcome(text: str) -> tuple[str, str, str, bool, bool]:
    """Return (condition_text, decision, reason, freeze, stop)."""
    low = text.strip()

    # Check if outcome is at the start: "Decline it ... when <cond>. Once that matches, don't check any further rules."
    # Or at the end: "If <cond>, then decline it ..., and don't check any further rules."
    stop_true = bool(re.search(r"don't check any further rules|do not check any further rules", low, re.I))
    stop_false = bool(re.search(r"keep checking the rest", low, re.I))
    if not (stop_true or stop_false):
        raise CompilationError("Missing stop/continue clause")
    stop = stop_true

    # Remove trailing "Once that matches, ..." or ", and don't check..."
    # Find decision word
    dec_m = re.search(r"\b(approve|hold|decline)\s+it\b", low, re.I)
    if not dec_m:
        raise CompilationError("Missing decision")
    decision = dec_m.group(1).upper()

    reason = None
    for phrase, code in REASON_MAP:
        if re.search(r"\b(?:as(?:\s+an?)?|with)\s+" + re.escape(phrase) + r"\b", low, re.I):
            reason = code
            break
    if reason is None:
        raise CompilationError("Missing reason")

    freeze = bool(re.search(r"\bfreeze the account\b", low, re.I)) and decision == "DECLINE"

    # Separate condition text from outcome text
    # Pattern A: "If <cond>, then <outcome>" or "If <cond>, <outcome>"
    if re.match(r"^\s*(?:if|when)\b", low, re.I):
        # Find where outcome starts
        m_then = re.search(r",?\s*\bthen\s+(?:approve|hold|decline)\s+it\b", low, re.I)
        if m_then:
            cond_text = low[: m_then.start()]
        else:
            cond_text = low[: dec_m.start()]
        cond_text = re.sub(r"^\s*(?:if|when)\s+", "", cond_text, flags=re.I).strip(" ,.")
    else:
        # Pattern B: "<outcome_head> when/if <cond>. Once that matches, <stop>"
        m_when = re.search(r"\b(?:when|if)\b", low[dec_m.end():], re.I)
        if not m_when:
            raise CompilationError("Cannot locate condition in rule")
        start_idx = dec_m.end() + m_when.end()
        rest = low[start_idx:]
        # Strip trailing stop sentence
        rest = re.sub(
            r"[.,]?\s*(?:once that matches,?\s*)?(?:and\s+)?(?:don't check any further rules|do not check any further rules|keep checking the rest)\.?\s*$",
            "",
            rest,
            flags=re.I,
        )
        cond_text = rest.strip(" ,.")

    return cond_text, decision, reason, freeze, stop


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
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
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
                if m:
                    parts.append(text[last:i].strip(" ,"))
                    i = m.end()
                    last = i
                    continue
        i += 1
    parts.append(text[last:].strip(" ,"))
    return [p for p in parts if p]


def _extract_quoted(text: str) -> list[str]:
    return re.findall(r'"([^"]*)"', text)


def _extract_value_after_op(clause: str, op_match_end: int) -> tuple[Any, str]:
    """Extract typed value from the remainder of a clause."""
    tail = clause[op_match_end:].strip(" .,")
    # Explicit type prefixes per §1.7: "the number 1", "the string \"7000\""
    m_num = re.match(r"^the\s+number\s+(-?\d+)\b", tail, re.I)
    if m_num:
        return int(m_num.group(1)), tail
    m_str = re.match(r'^the\s+string\s+"([^"]*)"', tail, re.I)
    if m_str:
        return m_str.group(1), tail
    m_q = re.match(r'^"([^"]*)"', tail)
    if m_q:
        return m_q.group(1), tail
    m_bool = re.match(r"^(true|false)\b", tail, re.I)
    if m_bool:
        return m_bool.group(1).lower() == "true", tail
    if re.match(r"^null\b", tail, re.I):
        return None, tail
    m_int = re.match(r"^(-?\d+)\b", tail)
    if m_int:
        return int(m_int.group(1)), tail
    return tail, tail


def _parse_list_values(tail: str) -> list[Any]:
    if re.search(r"empty list", tail, re.I):
        return []
    # Check for quoted items first
    quoted = _extract_quoted(tail)
    if quoted:
        return quoted
    # Otherwise split by comma / "or" / "and"
    items: list[Any] = []
    for raw in re.split(r"\s*,\s*|\s+\bor\b\s+|\s+\band\b\s+", tail.strip(" .:")):
        raw = raw.strip(" .")
        if not raw:
            continue
        if re.fullmatch(r"-?\d+", raw):
            items.append(int(raw))
        elif raw.lower() == "true":
            items.append(True)
        elif raw.lower() == "false":
            items.append(False)
        else:
            # Check known enums
            up = raw.upper()
            if up in {
                "NPSB", "BEFTN", "RTGS", "INTERNAL",
                "ONLINE", "POS", "FRAUD", "LEGIT",
                "STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL",
                "TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "LOGIN",
                "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET", "BENEFICIARY_ADD",
            }:
                items.append(up)
            else:
                items.append(raw)
    return items


def _match_fact_and_implicit(clause: str) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """Match a leaf clause to a fact keyword, or return an implicit full condition."""
    low = clause.lower()

    # Special compound/implicit phrases from Night 0 and §1.7:
    # "it's a transfer to a payee they have never paid before" -> all(event.type == TRANSFER, counterparty.is_new == true)
    if re.search(r"transfer to a payee (?:they|this customer|the customer) ha(?:s|ve) never paid before", low):
        return None, {"fact": "counterparty.is_new", "op": "eq", "value": True}

    if re.search(r"\bpayee (?:is new|they have never paid before|this customer has never paid before)\b", low):
        return "counterparty.is_new", None

    if re.search(r"confirmed(?:\s+as)?\s+fraud|confirmed fraudster", low):
        return "counterparty.confirmed_fraud", None

    if re.search(r"first\s+paid\s+this\s+payee.*days|days\s+ago.*first\s+paid", low):
        return "counterparty.first_seen_days", None

    if re.search(r"minutes.*since.*added.*beneficiary|mins_since_beneficiary_add", low):
        return "counterparty.mins_since_beneficiary_add", None

    # Features with windows
    m = re.search(r"sim\s+(?:was\s+swapped|swap\s+was)\s+(-?\d+)\s+minutes?\s+ago\s+or\s+less", low)
    if m:
        return None, {"fact": "f.mins_since_sim_swap", "op": "lte", "value": int(m.group(1))}

    if re.search(r"sim\s+(?:was\s+swapped|swap)", low):
        return "f.mins_since_sim_swap", None

    m = re.search(r"failed\s+to\s+log\s+in\s+(-?\d+)\s+or\s+more\s+times\s+in\s+the\s+(\d+)\s+minutes\s+before", low)
    if m:
        cnt, w = int(m.group(1)), int(m.group(2))
        if w == 25:
            return None, {"fact": "f.failed_25m", "op": "gte", "value": cnt}
        if w in (20, 30, 45, 60):
            return None, {"fact": f"f.failed_logins_{w}m", "op": "gte", "value": cnt}

    m = re.search(r"failed\s+logins?.*in\s+the\s+(\d+)\s+minutes\s+before", low)
    if m:
        w = int(m.group(1))
        if w == 25:
            return "f.failed_25m", None
        if w in (20, 30, 45, 60):
            return f"f.failed_logins_{w}m", None

    if re.search(r"outgoing\s+payments?.*transfers?,\s*mfs\s+cash-?outs?,\s*card\s+payments?\s+or\s+bill\s+payments?", low):
        m_w = re.search(r"in\s+the\s+(\d+)\s+minutes\s+before", low)
        if m_w:
            w = int(m_w.group(1))
            if re.search(r"total\s+amount|sum\s+of", low):
                if re.search(r"including\s+this\s+one|including\s+the\s+current", low) and w == 30:
                    return "f.out_sum_30m_inc", None
                if w in (15, 30, 60, 90):
                    return f"f.out_sum_{w}m", None
            else:
                if w == 60:
                    return "f.out_cnt_60m", None
                if w in (10, 15, 20, 25, 30):
                    return f"f.out_count_{w}m", None
        return "f.mins_since_out", None

    if re.search(r"different\s+mfs\s+agents?|different\s+agents?.*90\s+minutes", low):
        return "f.agents_90m", None
    if re.search(r"bill\s+payments?.*20\s+minutes", low):
        return "f.bills_20m", None
    if re.search(r"small\s+card\s+payments?.*10\s+minutes|card\s+payments?.*at\s+most\s+100.*10\s+minutes", low):
        return "f.small_card_10m", None
    if re.search(r"largest\s+card\s+payment.*120\s+minutes", low):
        return "f.card_max_120m", None
    if re.search(r"largest\s+card\s+payment.*30\s+minutes", low):
        return "f.card_max_30m", None
    if re.search(r"card\s+payments?.*(\d+)\s+minutes", low):
        w = int(re.search(r"card\s+payments?.*(\d+)\s+minutes", low).group(1))
        m_map = {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}
        if w in m_map:
            return m_map[w], None
    if re.search(r"largest\s+mfs\s+cash-?out.*45\s+minutes", low):
        return "f.cash_max_45m", None
    if re.search(r"mfs\s+cash-?outs?.*60\s+minutes", low):
        return "f.cash_count_60m", None
    if re.search(r"mfs\s+cash-?outs?.*10\s+minutes", low):
        return "f.cashouts_10m", None
    if re.search(r"largest\s+transfer.*60\s+minutes", low):
        return "f.tr_max_60m", None
    if re.search(r"different\s+(?:senders|accounts|payers).*30\s+minutes", low):
        return "f.cp_senders_30m", None
    if re.search(r"different\s+(?:senders|accounts|payers).*15\s+minutes", low):
        return "f.senders_15m", None
    if re.search(r"different\s+payers.*60\s+minutes", low):
        return "f.payers_60m", None
    if re.search(r"different\s+senders.*60\s+minutes", low):
        return "f.senders_to_cp_60m", None
    if re.search(r"different\s+customers?.*device.*60\s+minutes", low):
        return "f.dev_people_60m", None
    if re.search(r"different\s+devices?.*60\s+minutes", low):
        return "f.devices_60m", None
    if re.search(r"device\s+change.*minutes|minutes.*device\s+change", low):
        return "f.mins_since_device_change", None
    if re.search(r"password\s+reset.*minutes|minutes.*password\s+reset", low):
        return "f.mins_since_reset", None
    if re.search(r"last\s+password\s+reset\s+method|latest\s+password\s+reset\s+method", low):
        return "f.last_reset_method", None
    if re.search(r"new\s+device\s+from\s+the\s+latest\s+device\s+change|latest\s+new\s+device", low):
        return "f.new_device", None
    if re.search(r"last\s+transfer\s+memo|latest\s+transfer.*memo", low):
        return "f.last_memo", None
    if re.search(r"last\s+outgoing\s+memo|latest.*memo", low):
        return "f.last_out_memo", None

    # Built-in facts
    if re.search(r"available\s+balance|account\s+balance", low):
        return "account.balance", None
    if re.search(r"\bhour\b.*dhaka|\bdhaka\b.*\bhour\b|\bhour\s+of\s+(?:the\s+)?day\b", low):
        return "txn.hour", None
    if re.search(r"home\s+(?:city|district|geo)|same\s+as\s+(?:the\s+)?customer's\s+usual", low):
        return "txn.geo_is_home", None
    if re.search(r"percent(?:age)?\s+of\s+(?:their\s+)?average\s+monthly|monthly\s+average", low):
        return "txn.amount_pct_of_monthly_avg", None

    # Event fields
    if re.search(r"\bthe\s+amount\b|\btransaction\s+amount\b", low):
        return "event.amount", None
    if re.search(r"\bmemo\b", low):
        return "event.memo", None
    if re.search(r"\brail\b|\bsent\s+by\b", low):
        return "event.rail", None
    if re.search(r"customer's\s+segment|\bsegment\b", low):
        return "event.customer.segment", None
    if re.search(r"\bage\s+band\b|\baged\b", low):
        return "event.customer.age_band", None
    if re.search(r"account\s+age\s+in\s+days|days\s+since\s+(?:the\s+)?account\s+was\s+opened", low):
        return "event.customer.account_age_days", None
    if re.search(r"last\s+active\s+days|days\s+since\s+(?:the\s+)?customer\s+was\s+last\s+active", low):
        return "event.customer.last_active_days", None
    if re.search(r"average\s+monthly\s+outgoing", low):
        return "event.customer.avg_monthly_out", None
    if re.search(r"merchant(?:'s)?\s+country", low):
        return "event.merchant.country", None
    if re.search(r"merchant(?:'s)?\s+category", low):
        return "event.merchant.category", None
    if re.search(r"entry\s+mode", low):
        return "event.entry_mode", None
    if re.search(r"biller\s+category", low):
        return "event.biller_category", None
    if re.search(r"event\s+type|type\s+of\s+event", low):
        return "event.type", None

    # Enum shortcuts
    if re.search(r"\belderly\s+customers?\b", low):
        return None, {"fact": "event.customer.segment", "op": "eq", "value": "ELDERLY"}
    if re.search(r"\bsent\s+by\s+(npsb|beftn|rtgs|internal)\b", low):
        rail = re.search(r"\bsent\s+by\s+(npsb|beftn|rtgs|internal)\b", low).group(1).upper()
        return None, {"fact": "event.rail", "op": "eq", "value": rail}
    if re.search(r"\baged\s+60\s+or\s+more\b", low):
        return None, {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}
    if re.search(r"\bit's\s+a\s+transfer\b|\bis\s+a\s+transfer\b", low):
        return None, {"fact": "event.type", "op": "eq", "value": "TRANSFER"}
    if re.search(r"\bit's\s+a\s+card\s+payment\b|\bis\s+a\s+card\s+payment\b", low):
        return None, {"fact": "event.type", "op": "eq", "value": "CARD_TXN"}
    if re.search(r"\bit's\s+an?\s+mfs\s+cash-?out\b|\bis\s+an?\s+mfs\s+cash-?out\b", low):
        return None, {"fact": "event.type", "op": "eq", "value": "MFS_CASHOUT"}
    if re.search(r"\bit's\s+a\s+bill\s+payment\b|\bis\s+a\s+bill\s+payment\b", low):
        return None, {"fact": "event.type", "op": "eq", "value": "BILL_PAY"}

    return None, None


def _parse_leaf(clause: str) -> dict[str, Any]:
    fact, implicit = _match_fact_and_implicit(clause)
    if implicit is not None:
        return implicit

    if fact is None:
        # Unknown/undefined fact in keyword table -> counts as missing (§1.6 item 5)
        fact = "__unknown__"

    low = clause.lower()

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
    s = text.strip(" ,.")
    if not s:
        raise CompilationError("Empty condition")

    # Empty list conditions (§1.7)
    if re.search(r"all\s+of\s+an\s+empty\s+list\s+of\s+conditions\s+are\s+met", s, re.I):
        return {"all": []}
    if re.search(r"any\s+one\s+of\s+an\s+empty\s+list\s+of\s+conditions", s, re.I):
        return {"any": []}

    # Check top-level "and on top of both of those" / ", and " first
    and_parts = _split_top_level(
        s,
        r",?\s+\band\s+on\s+top\s+of\s+(?:both|all)\s+of\s+those\s+|,\s+\band\b\s+",
    )
    if len(and_parts) > 1:
        return {"all": [_parse_condition(p) for p in and_parts]}

    # Negation: "it is not the case that ..."
    m_not = re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+(.+)$", s, re.I)
    if m_not:
        return {"not": _parse_condition(m_not.group(1))}

    # Spoken list: "three things come together: ..." or "all of these: ..."
    m_all_colon = re.match(
        r"^(?:all\s+of\s+these|(?:\w+\s+things(?:\s+come\s+together)?))\s*:\s*(.+)$",
        s,
        re.I,
    )
    if m_all_colon:
        parts = _split_top_level(m_all_colon.group(1), r",?\s+\band\b\s+|,\s+")
        return {"all": [_parse_condition(p) for p in parts]}

    m_any_colon = re.match(r"^(?:any\s+one\s+of\s+these)\s*:\s*(.+)$", s, re.I)
    if m_any_colon:
        parts = _split_top_level(m_any_colon.group(1), r",?\s+\bor\b\s+(?!more\b|less\b|null\b|bill\s+payments?\b)|,\s+")
        return {"any": [_parse_condition(p) for p in parts]}

    # Check "either ... or ..."
    m_either = re.match(r"^either\s+(.+)$", s, re.I)
    if m_either:
        or_parts = _split_top_level(m_either.group(1), r",?\s+\bor\b\s+(?!more\b|less\b|null\b|bill\s+payments?\b)")
        if len(or_parts) > 1:
            return {"any": [_parse_condition(p) for p in or_parts]}

    # Check "both ... and ..."
    m_both = re.match(r"^both\s+(.+)$", s, re.I)
    if m_both:
        b_parts = _split_top_level(m_both.group(1), r",?\s+\band\b\s+")
        if len(b_parts) > 1:
            return {"all": [_parse_condition(p) for p in b_parts]}

    # Plain top-level " and " (only if no " or " at top level, or split carefully)
    plain_and = _split_top_level(s, r"\s+\band\b\s+")
    if len(plain_and) > 1 and not _split_top_level(s, r"\s+\bor\b\s+") or False:
        pass
    # Actually check: only split on bare " and " if there is no bare " or " outside quotes,
    # except inside "X or more" / "X or less" / "missing or null" / "transfers, MFS cash-outs, card payments or bill payments"
    # Note: we protect "or more", "or less", "or null", "or bill payments", "or mfs" from being treated as boolean OR.
    if len(plain_and) > 1:
        # Check if any part has a boolean " or " (not "or more/less/null/bill payments")
        has_bool_or = bool(
            re.search(r"\s+or\s+(?!more\b|less\b|null\b|bill\s+payments?\b)", s, re.I)
        )
        if not has_bool_or:
            return {"all": [_parse_condition(p) for p in plain_and]}

    plain_or = _split_top_level(
        s, r",?\s+\bor\b\s+(?!more\b|less\b|null\b|bill\s+payments?\b)"
    )
    if len(plain_or) > 1:
        return {"any": [_parse_condition(p) for p in plain_or]}

    return _parse_leaf(s)


def compile_rule_text(rule_obj: dict[str, Any]) -> CompiledRule:
    cond_text, decision, reason, freeze, stop = _extract_outcome(rule_obj["text"])
    when = _parse_condition(cond_text)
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
    )


def compile_ruleset(rules_obj: dict[str, Any]) -> CompiledRuleset:
    compiled: list[CompiledRule] = []
    for r in rules_obj["rules"]:
        compiled.append(compile_rule_text(r))
    compiled.sort(key=lambda r: (r.priority, r.id))
    return CompiledRuleset(
        version=rules_obj["version"],
        default_decision=rules_obj["default"]["decision"],
        default_reason=rules_obj["default"]["reason"],
        rules=compiled,
    )
