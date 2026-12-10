from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, date, timezone, timedelta
import unicodedata
from typing import Any, Optional

from app.models import MONEY_OUT_TYPES

DHAKA_TZ = timezone(timedelta(hours=6))

BUILTIN_FACTS = {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

ALL_FEATURES = {
    "f.agents_90m",
    "f.bills_20m",
    "f.card_30m",
    "f.card_cnt_5m",
    "f.card_count_10m",
    "f.card_max_120m",
    "f.card_max_30m",
    "f.card_txn_15m",
    "f.cash_count_60m",
    "f.cash_max_45m",
    "f.cashouts_10m",
    "f.cp_senders_30m",
    "f.cust_amt_60m",
    "f.dev_big_60m",
    "f.dev_fail_30m",
    "f.dev_people_60m",
    "f.devices_60m",
    "f.failed_25m",
    "f.failed_logins_20m",
    "f.failed_logins_30m",
    "f.failed_logins_45m",
    "f.failed_logins_60m",
    "f.last_memo",
    "f.last_out_memo",
    "f.last_reset_method",
    "f.mins_since_device_change",
    "f.mins_since_fail",
    "f.mins_since_login",
    "f.mins_since_out",
    "f.mins_since_reset",
    "f.mins_since_sim_swap",
    "f.new_device",
    "f.out_cnt_60m",
    "f.out_count_10m",
    "f.out_count_15m",
    "f.out_count_20m",
    "f.out_count_25m",
    "f.out_count_30m",
    "f.out_new_sum_90m",
    "f.out_sum_30m_inc",
    "f.out_sum_15m",
    "f.out_sum_30m",
    "f.out_sum_60m",
    "f.out_sum_90m",
    "f.payers_60m",
    "f.senders_15m",
    "f.senders_to_cp_60m",
    "f.small_card_10m",
    "f.tr_max_60m",
}


@dataclass
class CompiledRule:
    id: str
    priority: int
    enabled: bool
    when: dict[str, Any]
    decision: str
    reason: str
    freeze: bool
    stop: bool
    referenced_facts: set[str] = field(default_factory=set)
    # True when the deterministic compiler could not understand part of the text.
    uncertain: bool = False
    source: str = "regex"


@dataclass
class CompiledRuleset:
    version: str
    default_decision: str
    default_reason: str
    rules: list[CompiledRule]  # already sorted by (priority, id)

    @property
    def live_facts(self) -> set[str]:
        facts: set[str] = set()
        for r in self.rules:
            if r.enabled:
                for f in r.referenced_facts:
                    if f in BUILTIN_FACTS or f in ALL_FEATURES:
                        facts.add(f)
        return facts


def collect_referenced_facts(cond: dict[str, Any], out: set[str]) -> None:
    if "fact" in cond:
        out.add(cond["fact"])
    elif "all" in cond:
        for c in cond["all"]:
            collect_referenced_facts(c, out)
    elif "any" in cond:
        for c in cond["any"]:
            collect_referenced_facts(c, out)
    elif "not" in cond:
        collect_referenced_facts(cond["not"], out)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _same_type_eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, int) or isinstance(b, int):
        return isinstance(a, int) and isinstance(b, int) and a == b
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a == b
    return type(a) is type(b) and a == b


def _norm_str(s: str) -> str:
    return unicodedata.normalize("NFC", s).lower()


def eval_condition(cond: dict[str, Any], facts_lookup: Any) -> bool:
    if "all" in cond:
        return all(eval_condition(c, facts_lookup) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, facts_lookup) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], facts_lookup)

    fact_name = cond["fact"]
    op = cond["op"]
    target = cond.get("value")
    val = facts_lookup(fact_name)

    if op == "is_missing":
        return val is None

    if val is None:
        return False

    if op == "eq":
        return _same_type_eq(val, target)
    if op == "neq":
        return type(val) is type(target) and not _same_type_eq(val, target)
    if op in ("gt", "gte", "lt", "lte"):
        if not _is_int(val) or not _is_int(target):
            return False
        if op == "gt":
            return val > target
        if op == "gte":
            return val >= target
        if op == "lt":
            return val < target
        return val <= target
    if op == "in":
        if not isinstance(target, list):
            return False
        return any(_same_type_eq(val, item) for item in target)
    if op == "not_in":
        if not isinstance(target, list):
            return False
        return not any(_same_type_eq(val, item) for item in target)
    if op == "contains_any":
        if not isinstance(val, str) or not isinstance(target, list):
            return False
        norm_val = _norm_str(val)
        return any(isinstance(item, str) and _norm_str(item) in norm_val for item in target)
    return False


def get_event_field(event: dict[str, Any], path: str) -> Any:
    if not path.startswith("event."):
        return None
    parts = path.split(".")[1:]
    cur: Any = event
    for p in parts:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def _whole_mins(later: datetime, earlier: datetime) -> int:
    return int((later - earlier).total_seconds() // 60)


def compute_fact(
    fact_name: str,
    event: dict[str, Any],
    event_ts: datetime,
    history: list[tuple[datetime, dict[str, Any]]],
    account_balance: int,
    confirmed_fraud_payees: set[str],
    beneficiary_adds: dict[tuple[str, str], datetime],
) -> Any:
    if fact_name.startswith("event."):
        return get_event_field(event, fact_name)

    etype = event["type"]

    # Built-in facts
    if fact_name == "account.balance":
        return account_balance if etype in MONEY_OUT_TYPES else None

    if fact_name == "txn.hour":
        if etype not in MONEY_OUT_TYPES:
            return None
        return event_ts.astimezone(DHAKA_TZ).hour

    if fact_name == "txn.geo_is_home":
        if etype not in MONEY_OUT_TYPES or "geo" not in event or event["geo"] is None:
            return None
        return event["geo"] == event["customer"]["home_geo"]

    if fact_name == "txn.amount_pct_of_monthly_avg":
        if etype not in MONEY_OUT_TYPES:
            return None
        avg = max(1, event["customer"]["avg_monthly_out"])
        return (event["amount"] * 100) // avg

    if fact_name == "counterparty.is_new":
        if etype != "TRANSFER":
            return None
        return event["counterparty"]["first_seen"] is None

    if fact_name == "counterparty.first_seen_days":
        if etype != "TRANSFER":
            return None
        fs = event["counterparty"]["first_seen"]
        if fs is None:
            return None
        fs_date = date.fromisoformat(fs)
        ev_date = event_ts.astimezone(DHAKA_TZ).date()
        return (ev_date - fs_date).days

    if fact_name == "counterparty.confirmed_fraud":
        if etype != "TRANSFER":
            return None
        return event["counterparty"]["account_id"] in confirmed_fraud_payees

    if fact_name == "counterparty.mins_since_beneficiary_add":
        if etype != "TRANSFER":
            return None
        cid = event["customer"]["id"]
        cp_acc = event["counterparty"]["account_id"]
        ts_add = beneficiary_adds.get((cid, cp_acc))
        if ts_add is None:
            return None
        return _whole_mins(event_ts, ts_add)

    if fact_name not in ALL_FEATURES:
        return None

    # Features
    def in_window(ts: datetime, mins: int) -> bool:
        return (event_ts - timedelta(minutes=mins)) <= ts <= event_ts

    def get_key(ev: dict[str, Any], key_kind: str) -> Any:
        if key_kind == "account":
            return ev.get("account_id")
        if key_kind == "customer":
            cust = ev.get("customer")
            return cust.get("id") if isinstance(cust, dict) else None
        if key_kind == "card":
            return ev.get("card_id")
        if key_kind == "device":
            return ev.get("device_id")
        if key_kind == "cp_account":
            cp = ev.get("counterparty")
            return cp.get("account_id") if isinstance(cp, dict) else None
        return None

    def iter_matching(key_kind: str, allowed_types: set[str], mins: Optional[int] = None, include_current: bool = False):
        cur_key = get_key(event, key_kind)
        if cur_key is None:
            return None
        items = []
        for ts, ev in history:
            if ev["type"] not in allowed_types:
                continue
            if mins is not None and not in_window(ts, mins):
                continue
            past_key = get_key(ev, key_kind)
            if past_key is None or not _same_type_eq(past_key, cur_key):
                continue
            items.append((ts, ev))
        if include_current and etype in allowed_types:
            items.append((event_ts, event))
        return items

    def distinct_count(items: Optional[list[tuple[datetime, dict[str, Any]]]], field_fn: Any) -> Any:
        if items is None:
            return None
        seen: list[Any] = []
        for _, ev in items:
            v = field_fn(ev)
            if v is None:
                continue
            if not any(_same_type_eq(v, s) for s in seen):
                seen.append(v)
        return len(seen)

    # Distinct counts
    if fact_name == "f.agents_90m":
        items = iter_matching("account", {"MFS_CASHOUT"}, 90, include_current=True)
        return distinct_count(items, lambda ev: ev.get("agent_id"))

    if fact_name == "f.cp_senders_30m":
        items = iter_matching("cp_account", {"TRANSFER"}, 30, include_current=True)
        return distinct_count(items, lambda ev: ev.get("account_id"))

    if fact_name == "f.payers_60m":
        items = iter_matching("cp_account", {"TRANSFER"}, 60, include_current=False)
        return distinct_count(items, lambda ev: ev.get("account_id"))

    if fact_name == "f.senders_15m":
        items = iter_matching("cp_account", {"TRANSFER"}, 15, include_current=True)
        return distinct_count(items, lambda ev: ev.get("account_id"))

    if fact_name == "f.senders_to_cp_60m":
        items = iter_matching("cp_account", {"TRANSFER"}, 60, include_current=True)
        return distinct_count(items, lambda ev: ev.get("account_id"))

    if fact_name == "f.dev_people_60m":
        items = iter_matching("device", {"LOGIN", "TRANSFER"}, 60, include_current=False)
        return distinct_count(items, lambda ev: ev["customer"]["id"] if isinstance(ev.get("customer"), dict) else None)

    if fact_name == "f.devices_60m":
        items = iter_matching("customer", {"LOGIN"}, 60, include_current=False)
        return distinct_count(items, lambda ev: ev.get("device_id"))

    # Counts
    if fact_name == "f.bills_20m":
        items = iter_matching("account", {"BILL_PAY"}, 20)
        return None if items is None else len(items)

    if fact_name in ("f.card_30m", "f.card_cnt_5m", "f.card_count_10m", "f.card_txn_15m"):
        w = {"f.card_30m": 30, "f.card_cnt_5m": 5, "f.card_count_10m": 10, "f.card_txn_15m": 15}[fact_name]
        items = iter_matching("card", {"CARD_TXN"}, w)
        return None if items is None else len(items)

    if fact_name == "f.small_card_10m":
        items = iter_matching("card", {"CARD_TXN"}, 10)
        if items is None:
            return None
        return sum(1 for _, ev in items if _is_int(ev.get("amount")) and ev["amount"] <= 100)

    if fact_name == "f.cash_count_60m":
        items = iter_matching("customer", {"MFS_CASHOUT"}, 60)
        return None if items is None else len(items)

    if fact_name == "f.cashouts_10m":
        items = iter_matching("account", {"MFS_CASHOUT"}, 10)
        return None if items is None else len(items)

    if fact_name == "f.dev_big_60m":
        items = iter_matching("device", {"TRANSFER", "MFS_CASHOUT"}, 60)
        if items is None:
            return None
        return sum(1 for _, ev in items if _is_int(ev.get("amount")) and ev["amount"] >= 10000)

    if fact_name == "f.dev_fail_30m":
        items = iter_matching("device", {"LOGIN"}, 30)
        if items is None:
            return None
        return sum(1 for _, ev in items if ev.get("success") is False)

    if fact_name in ("f.failed_25m", "f.failed_logins_20m", "f.failed_logins_30m", "f.failed_logins_45m", "f.failed_logins_60m"):
        w = {
            "f.failed_25m": 25,
            "f.failed_logins_20m": 20,
            "f.failed_logins_30m": 30,
            "f.failed_logins_45m": 45,
            "f.failed_logins_60m": 60,
        }[fact_name]
        items = iter_matching("customer", {"LOGIN"}, w)
        if items is None:
            return None
        return sum(1 for _, ev in items if ev.get("success") is False)

    if fact_name in ("f.out_cnt_60m", "f.out_count_10m", "f.out_count_15m", "f.out_count_20m", "f.out_count_25m", "f.out_count_30m"):
        w = {
            "f.out_cnt_60m": 60,
            "f.out_count_10m": 10,
            "f.out_count_15m": 15,
            "f.out_count_20m": 20,
            "f.out_count_25m": 25,
            "f.out_count_30m": 30,
        }[fact_name]
        items = iter_matching("account", MONEY_OUT_TYPES, w)
        return None if items is None else len(items)

    # Sums
    if fact_name == "f.cust_amt_60m":
        items = iter_matching("customer", {"TRANSFER", "LOGIN"}, 60)
        if items is None:
            return None
        return sum(ev["amount"] for _, ev in items if _is_int(ev.get("amount")))

    if fact_name == "f.out_new_sum_90m":
        items = iter_matching("account", {"TRANSFER"}, 90)
        if items is None:
            return None
        return sum(
            ev["amount"]
            for _, ev in items
            if _is_int(ev.get("amount"))
            and isinstance(ev.get("counterparty"), dict)
            and ev["counterparty"].get("first_seen") is None
        )

    if fact_name == "f.out_sum_30m_inc":
        items = iter_matching("account", MONEY_OUT_TYPES, 30, include_current=True)
        if items is None:
            return None
        return sum(ev["amount"] for _, ev in items if _is_int(ev.get("amount")))

    if fact_name in ("f.out_sum_15m", "f.out_sum_30m", "f.out_sum_60m", "f.out_sum_90m"):
        w = {"f.out_sum_15m": 15, "f.out_sum_30m": 30, "f.out_sum_60m": 60, "f.out_sum_90m": 90}[fact_name]
        items = iter_matching("account", MONEY_OUT_TYPES, w)
        if items is None:
            return None
        return sum(ev["amount"] for _, ev in items if _is_int(ev.get("amount")))

    # Maxes (Missing if none)
    if fact_name == "f.card_max_120m":
        items = iter_matching("card", {"CARD_TXN"}, 120, include_current=True)
        if items is None:
            return None
        amts = [ev["amount"] for _, ev in items if _is_int(ev.get("amount"))]
        return max(amts) if amts else None

    if fact_name == "f.card_max_30m":
        items = iter_matching("card", {"CARD_TXN"}, 30)
        if items is None:
            return None
        amts = [ev["amount"] for _, ev in items if _is_int(ev.get("amount"))]
        return max(amts) if amts else None

    if fact_name == "f.cash_max_45m":
        items = iter_matching("account", {"MFS_CASHOUT"}, 45)
        if items is None:
            return None
        amts = [ev["amount"] for _, ev in items if _is_int(ev.get("amount"))]
        return max(amts) if amts else None

    if fact_name == "f.tr_max_60m":
        items = iter_matching("account", {"TRANSFER"}, 60)
        if items is None:
            return None
        amts = [ev["amount"] for _, ev in items if _is_int(ev.get("amount"))]
        return max(amts) if amts else None

    # Latest values
    if fact_name == "f.last_memo":
        items = iter_matching("account", {"TRANSFER"})
        if not items:
            return None
        return items[-1][1].get("memo")

    if fact_name == "f.last_out_memo":
        items = iter_matching("account", {"TRANSFER", "MFS_CASHOUT"})
        if not items:
            return None
        return items[-1][1].get("memo")

    if fact_name == "f.last_reset_method":
        items = iter_matching("customer", {"PASSWORD_RESET"})
        if not items:
            return None
        return items[-1][1].get("method")

    if fact_name == "f.new_device":
        items = iter_matching("customer", {"DEVICE_CHANGE"})
        if not items:
            return None
        return items[-1][1].get("new_device_id")

    # Mins since
    if fact_name == "f.mins_since_device_change":
        items = iter_matching("customer", {"DEVICE_CHANGE"})
        return _whole_mins(event_ts, items[-1][0]) if items else None

    if fact_name == "f.mins_since_fail":
        items = iter_matching("customer", {"LOGIN"})
        if not items:
            return None
        fails = [ts for ts, ev in items if ev.get("success") is False]
        return _whole_mins(event_ts, fails[-1]) if fails else None

    if fact_name == "f.mins_since_login":
        items = iter_matching("customer", {"LOGIN"})
        if not items:
            return None
        succs = [ts for ts, ev in items if ev.get("success") is True]
        return _whole_mins(event_ts, succs[-1]) if succs else None

    if fact_name == "f.mins_since_out":
        items = iter_matching("account", MONEY_OUT_TYPES)
        return _whole_mins(event_ts, items[-1][0]) if items else None

    if fact_name == "f.mins_since_reset":
        items = iter_matching("customer", {"PASSWORD_RESET"})
        return _whole_mins(event_ts, items[-1][0]) if items else None

    if fact_name == "f.mins_since_sim_swap":
        items = iter_matching("customer", {"SIM_SWAP"})
        return _whole_mins(event_ts, items[-1][0]) if items else None

    return None
