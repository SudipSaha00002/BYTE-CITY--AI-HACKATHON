# Night Watch — Complete Test Cases & Corner Cases Matrix

This document lists all testable behaviors and corner cases across the **9 scoring dimensions** (100 marks) + **Taka Saved** defined in `Night_Watch_Problem_Statement.pdf` and `Night_Watch_Rule_Language.pdf`.

---

## 1. Facts & Features (18 Marks)
- **Live-rule filtering**:
  - `facts` must include every built-in fact and `f.*` feature read by **enabled** rules in the active ruleset (`null` when missing).
  - `facts` must **not** include `event.*` fields, facts only used by `enabled: false` rules, unread features, or undefined/unknown keywords.
- **Built-in facts**:
  - `account.balance`: Available balance *just before* the current money-out event (after prior debits, holds, and credits); missing on non-money-out events.
  - `txn.hour`: Dhaka clock hour (`UTC+06:00`, `0..23`), money-out only. Boundary check at `23:59:59+06:00` → `23` and `00:00:00+06:00` → `0`.
  - `txn.geo_is_home`: Exact case-sensitive match (`geo == customer.home_geo`) on `TRANSFER` and `MFS_CASHOUT`; **missing (`null`)** on `CARD_TXN` and `BILL_PAY` (which have no `geo`).
  - `txn.amount_pct_of_monthly_avg`: `floor(amount * 100 / max(1, avg_monthly_out))`. Test `avg_monthly_out = 0` (must divide by `1`, not crash with ZeroDivisionError!).
  - `counterparty.is_new`: `true` iff `first_seen` is `null` on `TRANSFER`; missing on non-`TRANSFER`.
  - `counterparty.first_seen_days`: Calendar days in Dhaka between `first_seen` and `ts` date; missing if `first_seen` is `null`.
  - `counterparty.confirmed_fraud`: `false` initially; becomes `true` for all future `TRANSFER`s to that `counterparty.account_id` after any `ANALYST_VERDICT` with `verdict = "FRAUD"` on an earlier `TRANSFER` to that payee (even if that earlier transfer was `DECLINE`d or `APPROVE`d).
  - `counterparty.mins_since_beneficiary_add`: Whole minutes rounded down since latest `BENEFICIARY_ADD` by same `customer.id` for `beneficiary.account_id == counterparty.account_id`; missing if never added.
- **Features (`f.*`)**:
  - **Inclusive window `[t - W, t]`**: Events at exact boundary `t - W` must count.
  - **Current event inclusion**:
    - *Includes current event*: `f.agents_90m`, `f.card_max_120m`, `f.cp_senders_30m`, `f.out_sum_30m_inc`, `f.senders_15m`, `f.senders_to_cp_60m`.
    - *Excludes current event*: All other `f.*` features.
  - **Zero vs Missing when none**:
    - Count/sum/distinct features return `0` when no earlier events match (if the current event has the required key).
    - Max/latest/`mins_since_*` features (`f.card_max_30m`, `f.card_max_120m`, `f.cash_max_45m`, `f.tr_max_60m`, `f.last_memo`, `f.last_out_memo`, `f.last_reset_method`, `f.new_device`, `f.mins_since_*`) return **`null` (missing)** when none match.
  - **Missing key on current event**: If current event has no `card_id` (e.g., `TRANSFER`), `f.card_30m` is `null` (missing), **not** `0`.
  - **Cross-`RULES_UPDATE` history**: A feature introduced mid-night by `RULES_UPDATE` must see all valid earlier events from before the update.
  - **Whole minutes rounded down**: `59s` → `0`, `60s` → `1`, `119s` → `1`.

---

## 2. Rule Engine (14 Marks)
- **Evaluation order**: Enabled rules sorted by `priority` ascending; ties broken by `id` in ascending Unicode code-point order.
- **Disabled rules**: `enabled: false` rules are skipped completely (neither matched nor included in `facts`).
- **`stop` flag**: `stop: true` halts evaluation *only when the rule matches*; non-matching `stop` rules do not stop evaluation.
- **Strict typing & missingness (`Rule Language §1.4`)**:
  - `{"fact": "counterparty.is_new", "op": "eq", "value": 1}` → **`false`** (bool ≠ int).
  - `{"fact": "event.amount", "op": "eq", "value": "7000"}` → **`false`** (int ≠ str).
  - `neq` and `not_in` on missing/`null`/type-mismatched facts → **`false`** (not `true`!).
  - `not` wrapping a `false` missing-fact comparison → **`true`**.
  - `is_missing` on absent or `null` fact → **`true`**; on `""` (empty string) or `0` or `false` → **`false`**.
  - `contains_any`: Unicode NFC normalization + lower-casing on both sides; empty array `[]` → `false`; `""` in array matches any present string; non-string fact → `false`.
  - `in` / `not_in`: empty array `[]` → `in` is `false`, `not_in` is `true`.
  - Empty `all` (`{"all": []}`) → `true`; empty `any` (`{"any": []}`) → `false`.
  - 64-bit integers: amounts/thresholds exceeding 32-bit `int` (`> 2^31 - 1`).
  - Unknown/undefined fact in rule text → treated as missing (`null`), never invented.
- **`422 COMPILATION_FAILED`**:
  - Allowed only on `SESSION_START` or `RULES_UPDATE`.
  - Takes its `seq` turn (stored for idempotent replay).
  - Failed `SESSION_START` leaves session with accounts + default decision; failed `RULES_UPDATE` keeps previous ruleset active.

---

## 3. Concurrency (12 Marks)
- **Rush-hour burst (~30 concurrent requests)**:
  - Multiple money-out events for the **same `account_id`** arriving simultaneously must serialize cleanly in `seq` order so available balance is never over-spent.
  - Multiple requests for **different `session_id`s** must not block each other.
  - Multiple `HOLD` requests in the same Dhaka hour must respect `hold_capacity_per_hour` without race conditions.

---

## 4. Out-of-Order Handling (12 Marks)
- **Reordering within `gap_timeout_ms` (1500 ms)**:
  - Wave `[4, 3]` (stagger ≤ 100 ms): `seq 4` waits for `seq 3`, `seq 3` processes first, then `seq 4` sees `seq 3` in history and responds within 8s.
  - Larger OOO wave (e.g., `[5, 3, 4, 2]`): all process in exact `2, 3, 4, 5` order.
- **Dropped event (`gap_timeout_ms` expiry)**:
  - `seq 3` arrives when `seq 2` is permanently lost: `seq 3` waits ~1500 ms, gives up on `seq 2`, processes `seq 3` well under the 8s HTTP timeout.
  - Late copy of dropped `seq 2` arriving ≥ 4s later → returns `409 {"error":"STALE_SEQ"}` and does not enter history.

---

## 5. Consequences / Taka Saved (12 Marks)
- **Exact rule adherence**:
  - `Saved = Taka_fraud_held_or_declined - 1.5 * Taka_legit_held_or_declined`.
  - Even if a rule looks overly strict or misses fraud, enforcing the exact English rule text scores `1.0` against the reference service.
  - Never invent extra fraud checks outside the rule text.

---

## 6. Ledger (10 Marks)
- **Money-in (`SALARY_CREDIT`, `REMITTANCE_IN`)**: Credits `account_id` immediately, even if `account_id` is frozen.
- **Money-out (`APPROVE` / `HOLD` / `DECLINE`)**:
  - `APPROVE`: Debits sender; if `INTERNAL` `TRANSFER`, credits `counterparty.account_id` immediately.
  - `HOLD`: Reserves `amount` (reduces sender's available balance); `INTERNAL` receiver is **not** credited yet.
  - `DECLINE`: No balance change.
- **`ANALYST_VERDICT`**:
  - `FRAUD` on open `HOLD`: Releases reserved `amount` back to sender.
  - `LEGIT` on open `HOLD`: Finalizes debit; if `INTERNAL` `TRANSFER`, credits `counterparty.account_id`.
  - Verdict on non-`HOLD`, already-resolved `HOLD`, dropped `seq`, future `seq`, or non-money event: **no money effect** (still returns `ACK`).
- **Pipeline short-circuits**:
  - Frozen account (`ACCOUNT_FROZEN`) checked *before* insufficient funds (`INSUFFICIENT_FUNDS`) and *before* rule engine.
  - `HOLD_CAPACITY_EXCEEDED`: Turns `HOLD` into `APPROVE` (debiting funds!) while keeping `matched_rules` unchanged and not consuming capacity.
  - `FREEZE`: Only triggers when final decision is `DECLINE` and a matched `DECLINE` rule had `freeze: true`. Persists for the rest of the night.

---

## 7. Idempotency (9 Marks)
- **Exact replay**: Sending the same `seq` and identical payload multiple times (even after `RULES_UPDATE`, balance changes, or `SESSION_END`) returns the **exact** first HTTP status and JSON body (including `balance_after` and `facts` from the first call).
- **Payload mismatch**: Sending an already-processed `seq` with any modified field returns `409 {"error":"PAYLOAD_MISMATCH"}`.
- **Concurrent duplicate**: Two identical requests for the same `seq` arriving at the same instant both return the exact same response without double-debiting.

---

## 8. Validation (7 Marks)
- `400 MALFORMED_JSON`: Broken JSON syntax, empty body, or JSON array/number/string instead of object.
- `400 MISSING_FIELD`: Missing envelope fields (`session_id`, `seq`, `type`, `ts`, `received_at`), missing type-specific required fields, `null` in a required field, or missing `counterparty.first_seen` key.
- `400 INVALID_FIELD`: `amount <= 0`, float `amount`, `bool` in integer field (`true`/`false`), `seq <= 0`, malformed `ts`, unknown `rail`/`entry_mode`/`segment`/`age_band`/`verdict`.
- `400 UNKNOWN_TYPE`: Unrecognized `type` string.
- `400 UNKNOWN_SESSION`: Any non-`SESSION_START` event for an unknown `session_id`.
- `400 UNKNOWN_ACCOUNT`: Unknown `account_id` on money event, or unknown `counterparty.account_id` on `INTERNAL` `TRANSFER`.
- **Non-consumption**: After a `400` error on `seq = k`, sending a valid event for `seq = k` succeeds normally.

---

## 9. Isolation (6 Marks)
- **Cross-session isolation**:
  - Same `account_id` / `customer.id` / `counterparty.account_id` in Session A and Session B must never share balances, freezes, holds, `confirmed_fraud`, `beneficiary_adds`, history, or rulesets.
  - Interleaved concurrent requests across 5+ active sessions must never cross-contaminate.
