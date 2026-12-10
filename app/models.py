from __future__ import annotations

from datetime import datetime, date
import re
from typing import Any, Optional

EVENT_TYPES = {
    "ANALYST_VERDICT",
    "BENEFICIARY_ADD",
    "BILL_PAY",
    "CARD_TXN",
    "DEVICE_CHANGE",
    "LOGIN",
    "MFS_CASHOUT",
    "PASSWORD_RESET",
    "REMITTANCE_IN",
    "RULES_UPDATE",
    "SALARY_CREDIT",
    "SESSION_END",
    "SESSION_START",
    "SIM_SWAP",
    "TRANSFER",
}

MONEY_IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_TYPES = MONEY_IN_TYPES | MONEY_OUT_TYPES

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {
    "ACCOUNT_TAKEOVER",
    "MULE_ACTIVITY",
    "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING",
    "DORMANT_REACTIVATION",
    "NONE",
}

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(code)


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_str(val: Any) -> bool:
    return isinstance(val, str)


def parse_ts(val: Any) -> datetime:
    if not _is_str(val) or not TS_RE.match(val):
        raise ValidationError(400, "INVALID_FIELD")
    try:
        return datetime.fromisoformat(val)
    except ValueError as exc:
        raise ValidationError(400, "INVALID_FIELD") from exc


def parse_date(val: Any) -> date:
    if not _is_str(val) or not DATE_RE.match(val):
        raise ValidationError(400, "INVALID_FIELD")
    try:
        return date.fromisoformat(val)
    except ValueError as exc:
        raise ValidationError(400, "INVALID_FIELD") from exc


def _require_fields(obj: dict[str, Any], fields: list[str]) -> None:
    for f in fields:
        if f not in obj or obj[f] is None:
            raise ValidationError(400, "MISSING_FIELD")


def _validate_customer(cust: Any) -> None:
    if not isinstance(cust, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_fields(
        cust,
        [
            "id",
            "segment",
            "age_band",
            "account_age_days",
            "last_active_days",
            "avg_monthly_out",
            "home_geo",
        ],
    )
    if not _is_str(cust["id"]) or not _is_str(cust["home_geo"]):
        raise ValidationError(400, "INVALID_FIELD")
    if cust["segment"] not in SEGMENTS:
        raise ValidationError(400, "INVALID_FIELD")
    if cust["age_band"] not in AGE_BANDS:
        raise ValidationError(400, "INVALID_FIELD")
    for k in ("account_age_days", "last_active_days", "avg_monthly_out"):
        if not _is_int(cust[k]) or cust[k] < 0:
            raise ValidationError(400, "INVALID_FIELD")


def _validate_rules_obj(rules: Any) -> None:
    if not isinstance(rules, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_fields(rules, ["version", "default", "rules"])
    if not _is_str(rules["version"]):
        raise ValidationError(400, "INVALID_FIELD")
    default = rules["default"]
    if not isinstance(default, dict):
        raise ValidationError(400, "INVALID_FIELD")
    _require_fields(default, ["decision", "reason"])
    if default["decision"] not in DECISIONS or default["reason"] not in REASONS:
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(rules["rules"], list):
        raise ValidationError(400, "INVALID_FIELD")
    for r in rules["rules"]:
        if not isinstance(r, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_fields(r, ["id", "priority", "enabled", "text"])
        if (
            not _is_str(r["id"])
            or not _is_int(r["priority"])
            or not isinstance(r["enabled"], bool)
            or not _is_str(r["text"])
        ):
            raise ValidationError(400, "INVALID_FIELD")


def validate_event(event: Any) -> None:
    if not isinstance(event, dict):
        raise ValidationError(400, "MALFORMED_JSON")

    _require_fields(event, ["session_id", "seq", "type", "ts", "received_at"])

    if not _is_str(event["session_id"]):
        raise ValidationError(400, "INVALID_FIELD")
    if not _is_int(event["seq"]) or event["seq"] < 1:
        raise ValidationError(400, "INVALID_FIELD")
    if not _is_str(event["type"]):
        raise ValidationError(400, "INVALID_FIELD")

    etype = event["type"]
    if etype not in EVENT_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE")

    parse_ts(event["ts"])
    parse_ts(event["received_at"])

    if etype == "SESSION_START":
        _require_fields(event, ["config"])
        cfg = event["config"]
        if not isinstance(cfg, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_fields(
            cfg,
            [
                "night_start",
                "night_end",
                "hold_capacity_per_hour",
                "gap_timeout_ms",
                "accounts",
                "rules",
            ],
        )
        parse_ts(cfg["night_start"])
        parse_ts(cfg["night_end"])
        if not _is_int(cfg["hold_capacity_per_hour"]) or cfg["hold_capacity_per_hour"] < 0:
            raise ValidationError(400, "INVALID_FIELD")
        if not _is_int(cfg["gap_timeout_ms"]) or cfg["gap_timeout_ms"] < 0:
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(cfg["accounts"], list):
            raise ValidationError(400, "INVALID_FIELD")
        for acc in cfg["accounts"]:
            if not isinstance(acc, dict):
                raise ValidationError(400, "INVALID_FIELD")
            _require_fields(acc, ["account_id", "customer_id", "balance"])
            if (
                not _is_str(acc["account_id"])
                or not _is_str(acc["customer_id"])
                or not _is_int(acc["balance"])
                or acc["balance"] < 0
            ):
                raise ValidationError(400, "INVALID_FIELD")
        _validate_rules_obj(cfg["rules"])
        return

    if etype == "SESSION_END":
        return

    if etype == "RULES_UPDATE":
        _require_fields(event, ["rules"])
        _validate_rules_obj(event["rules"])
        return

    if etype == "ANALYST_VERDICT":
        _require_fields(event, ["ref_seq", "verdict"])
        if not _is_int(event["ref_seq"]) or event["ref_seq"] < 1:
            raise ValidationError(400, "INVALID_FIELD")
        if event["verdict"] not in VERDICTS:
            raise ValidationError(400, "INVALID_FIELD")
        return

    # All other events require customer
    _require_fields(event, ["customer"])
    _validate_customer(event["customer"])

    if etype == "SIM_SWAP":
        return

    if etype == "LOGIN":
        _require_fields(event, ["device_id", "geo", "success"])
        if not _is_str(event["device_id"]) or not _is_str(event["geo"]) or not isinstance(event["success"], bool):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "DEVICE_CHANGE":
        _require_fields(event, ["old_device_id", "new_device_id"])
        if not _is_str(event["old_device_id"]) or not _is_str(event["new_device_id"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "PASSWORD_RESET":
        _require_fields(event, ["device_id", "method"])
        if not _is_str(event["device_id"]) or not _is_str(event["method"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "BENEFICIARY_ADD":
        _require_fields(event, ["beneficiary"])
        ben = event["beneficiary"]
        if not isinstance(ben, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_fields(ben, ["account_id", "bank", "name"])
        if not _is_str(ben["account_id"]) or not _is_str(ben["bank"]) or not _is_str(ben["name"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    # Money events
    _require_fields(event, ["account_id", "amount"])
    if not _is_str(event["account_id"]) or not _is_int(event["amount"]) or event["amount"] <= 0:
        raise ValidationError(400, "INVALID_FIELD")

    if etype == "SALARY_CREDIT":
        _require_fields(event, ["source"])
        if not _is_str(event["source"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "REMITTANCE_IN":
        _require_fields(event, ["source_country"])
        if not _is_str(event["source_country"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "BILL_PAY":
        _require_fields(event, ["biller_category"])
        if not _is_str(event["biller_category"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "CARD_TXN":
        _require_fields(event, ["card_id", "merchant", "entry_mode"])
        if not _is_str(event["card_id"]) or event["entry_mode"] not in ENTRY_MODES:
            raise ValidationError(400, "INVALID_FIELD")
        m = event["merchant"]
        if not isinstance(m, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_fields(m, ["id", "category", "country"])
        if not _is_str(m["id"]) or not _is_str(m["category"]) or not _is_str(m["country"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "MFS_CASHOUT":
        _require_fields(event, ["agent_id", "geo"])
        if not _is_str(event["agent_id"]) or not _is_str(event["geo"]):
            raise ValidationError(400, "INVALID_FIELD")
        if "memo" in event and event["memo"] is not None and not _is_str(event["memo"]):
            raise ValidationError(400, "INVALID_FIELD")
        return

    if etype == "TRANSFER":
        _require_fields(event, ["rail", "device_id", "geo", "counterparty"])
        if event["rail"] not in RAILS or not _is_str(event["device_id"]) or not _is_str(event["geo"]):
            raise ValidationError(400, "INVALID_FIELD")
        if "memo" in event and event["memo"] is not None and not _is_str(event["memo"]):
            raise ValidationError(400, "INVALID_FIELD")
        cp = event["counterparty"]
        if not isinstance(cp, dict):
            raise ValidationError(400, "INVALID_FIELD")
        _require_fields(cp, ["account_id", "bank", "name"])
        if not _is_str(cp["account_id"]) or not _is_str(cp["bank"]) or not _is_str(cp["name"]):
            raise ValidationError(400, "INVALID_FIELD")
        if "first_seen" not in cp:
            raise ValidationError(400, "MISSING_FIELD")
        if cp["first_seen"] is not None:
            parse_date(cp["first_seen"])
        return
