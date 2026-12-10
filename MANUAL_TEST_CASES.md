# Manual Test Cases (Thunder Client / `curl`)

Use `POST https://night-watch-rule-engine.onrender.com/decide` with `Content-Type: application/json`.

---

## Part A: Validation & Error Cases

### 1. Empty Body / Broken JSON → `400 MALFORMED_JSON`
Send empty body `""` or `{garbage`.
- **Why**: Verifies unreadable requests are rejected cleanly without crashing.

### 2. Empty Object → `400 MISSING_FIELD`
```json
{}
```
- **Why**: Ensures incomplete events are rejected and do not consume a `seq` number.

### 3. Unknown Event Type → `400 UNKNOWN_TYPE`
```json
{
  "session_id": "S-1",
  "seq": 1,
  "type": "GARBAGE",
  "ts": "2026-12-10T22:00:00+06:00",
  "received_at": "2026-12-10T22:00:00+06:00"
}
```
- **Why**: Rejects unrecognized event types before touching session state.

### 4. Invalid Field (`seq: 0`) → `400 INVALID_FIELD`
```json
{
  "session_id": "S-DEMO",
  "seq": 0,
  "type": "SESSION_END",
  "ts": "2026-12-10T22:00:00+06:00",
  "received_at": "2026-12-10T22:00:00+06:00"
}
```
- **Why**: Catches out-of-range or wrong-type fields (`seq` must be `>= 1`).

### 5. Unknown Session → `400 UNKNOWN_SESSION`
```json
{
  "session_id": "S-DOES-NOT-EXIST",
  "seq": 2,
  "type": "SESSION_END",
  "ts": "2026-12-10T22:00:00+06:00",
  "received_at": "2026-12-10T22:00:00+06:00"
}
```
- **Why**: Ensures every night must be initialized with `SESSION_START` first.

---

## Part B: Idempotency & Payload Mismatch (`session_id: "S-HAND-1"`)

### Step 1: `SESSION_START` (`seq: 1`) → `200 ACK`
```json
{
  "session_id": "S-HAND-1",
  "seq": 1,
  "type": "SESSION_START",
  "ts": "2026-12-10T22:30:00+06:00",
  "received_at": "2026-12-10T22:30:00+06:00",
  "config": {
    "night_start": "2026-12-10T22:30:00+06:00",
    "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 2,
    "gap_timeout_ms": 1500,
    "accounts": [
      { "account_id": "A-1", "customer_id": "C-1", "balance": 50000 }
    ],
    "rules": {
      "version": "R-1",
      "default": { "decision": "APPROVE", "reason": "NONE" },
      "rules": [
        {
          "id": "R-1",
          "priority": 10,
          "enabled": true,
          "text": "If the amount is 10000 Taka or more, then hold it for the analysts as an account takeover, and don't check any further rules."
        }
      ]
    }
  }
}
```

### Step 2: `TRANSFER` (`seq: 2`, amount `15000`) → `200 HOLD`, `balance_after: 35000`
```json
{
  "session_id": "S-HAND-1",
  "seq": 2,
  "type": "TRANSFER",
  "ts": "2026-12-10T22:35:00+06:00",
  "received_at": "2026-12-10T22:35:00+06:00",
  "customer": {
    "id": "C-1",
    "segment": "SALARIED",
    "age_band": "26-35",
    "account_age_days": 500,
    "last_active_days": 1,
    "avg_monthly_out": 20000,
    "home_geo": "Dhaka"
  },
  "account_id": "A-1",
  "amount": 15000,
  "rail": "NPSB",
  "device_id": "D-1",
  "geo": "Dhaka",
  "counterparty": {
    "account_id": "X-1",
    "bank": "BRAC",
    "name": "Test",
    "first_seen": null
  }
}
```

### Step 3: Re-send Step 2 identically → `200 HOLD` (`balance_after: 35000`)
- **Why**: Verifies idempotency—network retries return the exact first response without double-charging.

### Step 4: Same `seq: 2` with different amount (`16000`) → `409 PAYLOAD_MISMATCH`
Change `"amount": 15000` to `"amount": 16000` in Step 2 and send again.
- **Why**: Protects the ledger from conflicting payloads reusing an existing `seq`.

---

## Part C: Full Bank Mechanics, Hold Capacity, OOO/Stale & Freeze (`session_id: "S-TC-1"`)

### 1. Start Session (`seq: 1`) → `200 ACK`
```json
{
  "session_id": "S-TC-1",
  "seq": 1,
  "type": "SESSION_START",
  "ts": "2026-12-10T22:00:00+06:00",
  "received_at": "2026-12-10T22:00:00+06:00",
  "config": {
    "night_start": "2026-12-10T22:00:00+06:00",
    "night_end": "2026-12-11T04:00:00+06:00",
    "hold_capacity_per_hour": 1,
    "gap_timeout_ms": 1500,
    "accounts": [{ "account_id": "A-1", "customer_id": "C-1", "balance": 1000 }],
    "rules": {
      "version": "R-1",
      "default": { "decision": "APPROVE", "reason": "NONE" },
      "rules": [
        {
          "id": "R-FREEZE",
          "priority": 10,
          "enabled": true,
          "text": "If the amount is 800 Taka or more, then decline it as card testing, freeze the account, and don't check any further rules."
        },
        {
          "id": "R-HOLD",
          "priority": 20,
          "enabled": true,
          "text": "If the amount is 300 Taka or more, then hold it for the analysts as mule activity, and don't check any further rules."
        }
      ]
    }
  }
}
```

### 2. Hold (`seq: 2`, 400 Taka) → `200 HOLD`, `balance_after: 600`
```json
{
  "session_id": "S-TC-1",
  "seq": 2,
  "type": "BILL_PAY",
  "ts": "2026-12-10T22:05:00+06:00",
  "received_at": "2026-12-10T22:05:00+06:00",
  "customer": { "id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka" },
  "account_id": "A-1",
  "amount": 400,
  "biller_category": "ELECTRICITY"
}
```

### 3. Hold Capacity Exceeded (`seq: 3`, 350 Taka) → `200 APPROVE` (`HOLD_CAPACITY_EXCEEDED`), `balance_after: 250`
```json
{
  "session_id": "S-TC-1",
  "seq": 3,
  "type": "BILL_PAY",
  "ts": "2026-12-10T22:10:00+06:00",
  "received_at": "2026-12-10T22:10:00+06:00",
  "customer": { "id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka" },
  "account_id": "A-1",
  "amount": 350,
  "biller_category": "GAS"
}
```

### 4. Insufficient Funds (`seq: 4`, 500 Taka when balance is 250) → `200 DECLINE` (`INSUFFICIENT_FUNDS`), `balance_after: 250`
```json
{
  "session_id": "S-TC-1",
  "seq": 4,
  "type": "BILL_PAY",
  "ts": "2026-12-10T22:12:00+06:00",
  "received_at": "2026-12-10T22:12:00+06:00",
  "customer": { "id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka" },
  "account_id": "A-1",
  "amount": 500,
  "biller_category": "WATER"
}
```

### 5. Analyst Verdict `FRAUD` (`seq: 5`, `ref_seq: 2`) → `200 ACK` (releases 400 Taka: `250 → 650`)
```json
{
  "session_id": "S-TC-1",
  "seq": 5,
  "type": "ANALYST_VERDICT",
  "ts": "2026-12-10T22:15:00+06:00",
  "received_at": "2026-12-10T22:15:00+06:00",
  "ref_seq": 2,
  "verdict": "FRAUD"
}
```

### 6. Gap Timeout (`seq: 7`, skipping `seq: 6`) → waits 1.5s then `200 APPROVE`, `balance_after: 1650`
```json
{
  "session_id": "S-TC-1",
  "seq": 7,
  "type": "SALARY_CREDIT",
  "ts": "2026-12-10T22:20:00+06:00",
  "received_at": "2026-12-10T22:20:00+06:00",
  "customer": { "id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka" },
  "account_id": "A-1",
  "amount": 1000,
  "source": "ACME"
}
```

### 7. Late Arrival (`seq: 6`) → `409 STALE_SEQ`
```json
{
  "session_id": "S-TC-1",
  "seq": 6,
  "type": "SIM_SWAP",
  "ts": "2026-12-10T22:18:00+06:00",
  "received_at": "2026-12-10T22:18:00+06:00",
  "customer": { "id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka" }
}
```

### 8. Freeze (`seq: 8`, 900 Taka) → `200 DECLINE` + `FREEZE`, `balance_after: 1650`
```json
{
  "session_id": "S-TC-1",
  "seq": 8,
  "type": "BILL_PAY",
  "ts": "2026-12-10T22:25:00+06:00",
  "received_at": "2026-12-10T22:25:00+06:00",
  "customer": { "id": "C-1", "segment": "GENERAL", "age_band": "26-35", "account_age_days": 100, "last_active_days": 1, "avg_monthly_out": 1000, "home_geo": "Dhaka" },
  "account_id": "A-1",
  "amount": 900,
  "biller_category": "INTERNET"
}
```
