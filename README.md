# Night Watch — Real-Time Fraud Rule Engine

**RUET CSE Fest 2K27 · BYTE CITY AI Hackathon · Mission 01 (Night Watch)**

Night Watch is a real-time HTTP rule engine and banking ledger service for **Byte City Bank**. It processes streams of synthetic banking events across isolated simulated nights (`session_id`), compiles natural-English fraud rules into exact ASTs on the fly, handles out-of-order and duplicate network deliveries, enforces account balances/holds/freezes under concurrency, and returns synchronous decisions within the 8-second per-request SLA.

---

## Live Deployment & Repository

- **Base URL**: `https://night-watch-rule-engine.onrender.com`
- **Health Check**: `GET https://night-watch-rule-engine.onrender.com/health` → `200 {"status":"ok"}`
- **Decision Endpoint**: `POST https://night-watch-rule-engine.onrender.com/decide`
- **GitHub Repository**: `https://github.com/SudipSaha00002/BYTE-CITY--AI-HACKATHON`

---

## Architecture & Project Structure

```text
.
├── app/
│   ├── __init__.py
│   ├── main.py          # FastAPI app exposing GET /health and POST /decide
│   ├── models.py        # Strict request schema & 400 validation rules
│   ├── compiler.py      # Deterministic English-to-AST rule compiler (§1.7 & §2)
│   ├── engine.py        # Condition evaluator, 8 built-in facts, and 49 f.* features
│   └── session.py       # Per-session isolation, OOO seq coordinator, idempotency, bank ledger
├── tests/
│   ├── test_night0.py   # Replay of Night_Watch_Night_0.json + OOO, concurrency, validation, reason codes, duplicates
│   └── test_llm.py      # LLM fallback: model pool, rate limits, concurrency, validation
├── BYTECITY_AIHackathon_RUET_CSEFEST_2K27/
│   └── problem_set/     # Problem Statement PDF, Rule Language PDF, Night_Watch_Night_0.json
├── Dockerfile           # Container image for Render / cloud hosting
├── render.yaml          # Render Blueprint configuration
└── requirements.txt     # Python dependencies (FastAPI, Uvicorn, HTTPX, Pytest)
```

---

## How It Works (Detailed Walkthrough)

### 1. API Contract (`app/main.py`)
- **`GET /health`**: Returns HTTP `200` with `{"status":"ok"}` for readiness checks (must respond within 90 seconds of the grader's first call).
- **`POST /decide`**: Accepts one event JSON, validates it, coordinates ordering for its `session_id`, runs the bank pipeline and rule engine, and returns the decision JSON synchronously within 8 seconds.

### 2. Request Validation (`app/models.py`)
Every incoming request is validated before acquiring a session turn. Any `400` error **changes no state, is not stored, and does not consume its `seq` turn**:
- `400 MALFORMED_JSON`: Invalid JSON or non-object JSON body.
- `400 MISSING_FIELD`: A required envelope or type-specific field is absent or `null` (note: `counterparty.first_seen` key is required on `TRANSFER`, though its value may be `null`; `memo` is optional).
- `400 INVALID_FIELD`: Wrong type or invalid value (e.g., `bool` passed as `int`, non-positive `amount`, `seq < 1`, invalid `ts`/`received_at` format, unknown `rail`/`entry_mode`/`segment`/`age_band`/`verdict`).
- `400 UNKNOWN_TYPE`: `type` is not one of the 15 supported event types.
- `400 UNKNOWN_SESSION`: `session_id` has not had a `SESSION_START`.
- `400 UNKNOWN_ACCOUNT`: A money event's `account_id`, or `counterparty.account_id` on an `INTERNAL` `TRANSFER`, is not in `config.accounts`.

### 3. Session Isolation, Out-of-Order Handling & Idempotency (`app/session.py`)
- **Strict Isolation**: Each `session_id` has its own `SessionState` (balances, freezes, holds, confirmed fraud payees, history, ruleset, and `asyncio.Condition`).
- **Idempotency & Payload Mismatch**:
  - Every processed `seq` stores `(status, body, canonical_payload_json)`. The stored payload leaves out `received_at`, which is only the network arrival time.
  - A duplicate (same `session_id`, `seq` and payload; `received_at` may differ) returns the **exact** first response, even if `RULES_UPDATE` happened later, and changes no state.
  - Same `seq` with a different payload returns `409 PAYLOAD_MISMATCH`.
- **Out-of-Order (OOO) Sequencing**:
  - Events must be processed in `seq = 1, 2, ..., N` order (`ts` is strictly increasing with `seq`).
  - If `seq > next_seq`, the request waits on `session.cond` up to `config.gap_timeout_ms` (1500 ms).
  - If the missing earlier `seq` arrives in time, all waiting requests wake up and execute in exact `seq` order.
  - If `gap_timeout_ms` expires, missing `seq`s are marked in `given_up_seqs`, `next_seq` advances, and waiting requests proceed.
  - Any dropped `seq` arriving later receives `409 STALE_SEQ`.
- **Compilation Failure (`422`)**:
  - If `SESSION_START` or `RULES_UPDATE` cannot be compiled, it returns `422 COMPILATION_FAILED` and **does** take its `seq` turn (stored for idempotency). On failed `SESSION_START`, the night falls back to the ruleset's `default`; on failed `RULES_UPDATE`, the previous ruleset remains active.

### 4. Bank Mechanics & 7-Step Decision Pipeline (`app/session.py`)
- **Non-money events** (`SESSION_START`, `SESSION_END`, `RULES_UPDATE`, `LOGIN`, `DEVICE_CHANGE`, `SIM_SWAP`, `PASSWORD_RESET`, `BENEFICIARY_ADD`, `ANALYST_VERDICT`) return:
  `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`.
- **Money-in events** (`SALARY_CREDIT`, `REMITTANCE_IN`): Always credited (even to frozen accounts), returning `APPROVE` with `reason_codes: ["NONE"]`.
- **Money-out events** (`TRANSFER`, `MFS_CASHOUT`, `CARD_TXN`, `BILL_PAY`) execute the 7-step pipeline:
  1. **Money-in check** (skipped for money-out).
  2. **Frozen account**: If `account_id` is frozen → `DECLINE`, `["ACCOUNT_FROZEN"]`, `matched_rules: []`, `actions: []`.
  3. **Insufficient funds**: If available balance `< amount` → `DECLINE`, `["INSUFFICIENT_FUNDS"]`, `matched_rules: []`, `actions: []`.
  4. **Rule engine**: Evaluate enabled rules sorted by `(priority, id)`; a matching stop rule ends evaluation. When several rules match, `DECLINE` > `HOLD` > `APPROVE`. `matched_rules` lists every matched rule in evaluation order; `reason_codes` comes only from matched rules whose decision is the winning one, in evaluation order, without repeats, and leaves out `NONE` unless no winning rule has another reason (then `["NONE"]`). No match: the ruleset's default.
  5. **Hold capacity**: If decision is `HOLD` and `hold_capacity_per_hour` for that Dhaka hour (`UTC+06:00`) is full → becomes `APPROVE` with `reason_codes: ["HOLD_CAPACITY_EXCEEDED"]` (`matched_rules` preserved).
  6. **Freeze**: If final decision is `DECLINE` and any matched `DECLINE` rule has `"freeze": true` → `actions: [{"type":"FREEZE","account_id":...}]` and account is frozen for the rest of the night.
  7. **Apply & store**:
     - `APPROVE`: Deducts `amount` from sender; if `INTERNAL` `TRANSFER`, immediately credits `counterparty.account_id`.
     - `HOLD`: Reserves `amount` (deducts from available balance) and records an open hold; `INTERNAL` receiver is credited only upon `ANALYST_VERDICT` = `LEGIT`.
     - `DECLINE`: Balance unchanged.
- **`ANALYST_VERDICT`**:
  - On an open `HOLD`: `FRAUD` releases reserved funds back to sender; `LEGIT` finalizes the debit (and credits `INTERNAL` receiver).
  - On any `TRANSFER` with `verdict == "FRAUD"`, `counterparty.account_id` is marked as `confirmed_fraud = true` for all subsequent transfers.

### 5. Natural-English Rule Compiler (`app/compiler.py`)
Translates spoken English rules (`Rule Language §1.7`) deterministically in sub-millisecond time without external API calls:
- Extracts outcome (`approve it`, `hold it`, `decline it`), reason (`as an account takeover`, `as mule activity`, `as a social engineering scam`, `as card testing`, `as a dormant reactivation`, `with no fraud reason`), `freeze the account`, and stop flag (`don't check any further rules` vs `keep checking the rest`).
- Parses nested boolean groupings (`both ... and ...`, `either ... or ...`, `all of these: ...`, `any one of these: ...`, `N things come together: ...`, `it is not the case that ...`, empty condition lists).
- Maps every phrase to its exact keyword in `Rule Language §2` and handles all operators (`eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `contains_any` with NFC + lowercase, `is_missing`) and explicit type overrides (`"the number 1"`, `"the string \"7000\""`).

### 6. Facts & Features (`app/engine.py`)
- Computes all 8 built-in facts (`account.balance`, `txn.hour`, `txn.geo_is_home`, `txn.amount_pct_of_monthly_avg`, `counterparty.is_new`, `counterparty.first_seen_days`, `counterparty.confirmed_fraud`, `counterparty.mins_since_beneficiary_add`) and all `f.*` history features using `ts` windows `[t - W, t]`.
- Strict typing: missing, `null`, or type-mismatched facts evaluate to `false` for all operators except `is_missing` (including `neq` and `not_in`).
- Response `facts` includes **only** the built-in facts and `f.*` features read by enabled rules in the live ruleset (`null` if missing).

---

## LLM Fallback (optional)

Rules the deterministic compiler is unsure about (an unrecognised phrase, or leftover English where a value should be) are sent to an LLM through any OpenAI-compatible chat API. The reply is validated against the keyword table before use; anything invalid, slow or failing falls back to the deterministic result. Translations are cached by exact rule text and run before the event waits for its turn.

Requests go to a **pool of models**, each with its own rate limit. A rule goes to the least recently used model that is not cooling down; a `429` cools that model for the time the API asks and the rule moves on to another model, so rate limits never count as failures. An unusable reply is retried on every other model before the rule is given up on. At most `LLM_CONCURRENCY` requests are in flight. Translations that finish after the budget are cached for the next time the same text is compiled.

| Env var | Default | Meaning |
|---|---|---|
| `LLM_API_KEY` or `HF_TOKEN` | — | Enables the fallback. Without it no LLM is called. |
| `LLM_BASE_URL` | `https://router.huggingface.co/v1` | OpenAI-compatible endpoint. |
| `LLM_MODELS` (or `LLM_MODEL`) | `Qwen/Qwen2.5-72B-Instruct` | Comma-separated model pool on that endpoint. |
| `LLM2_API_KEY`, `LLM2_BASE_URL`, `LLM2_MODELS` | — | Another provider's models for the pool (also `LLM3_*` … `LLM9_*`). |
| `LLM_MODE` | `fallback` | `fallback` (uncertain rules only), `always`, or `off`. Keep `fallback`: `always` lets models replace rules the compiler already got right. |
| `LLM_BUDGET_S` | `5.0` | Max seconds a ruleset waits for translations (request limit is 8 s). |
| `LLM_CONCURRENCY` | `2` | Max requests in flight at once. |
| `LLM_MAX_TOKENS` | `500` | `max_tokens` for models without reasoning. |
| `LLM_REASONING_EFFORT` | `medium` | Reasoning effort for `gpt-oss` and Gemini models. |
| `LLM_REASONING_MAX_TOKENS` | `1500` | Their `max_tokens`, which includes the reasoning. |

Example pool (Groq free tier plus Gemini), as tested:

```text
LLM_API_KEY=<groq key>
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODELS=openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b
LLM2_API_KEY=<gemini key>
LLM2_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
LLM2_MODELS=gemini-3.5-flash-lite
```

`GET /llm/status?token=<LOG_TOKEN>` shows the configuration, each model in the pool (cooling down or dropped) and every cached translation. LLM calls are logged to stdout with the prefix `LLM `.
Compare the two translators on the phrasing set: `HF_TOKEN=... python tools/compare_llm.py`.

## Traffic Log

Every `POST /decide` call is logged as one JSON line: arrival time, latency (`ms`), `session_id`, `seq`, `type`, the full request, the HTTP status and the response body (unparseable bodies are kept as `raw`).

- **stdout**: lines prefixed `TRAFFIC ` — visible in the Render dashboard log stream.
- **file**: `TRAFFIC_LOG_PATH` (default `/tmp/nightwatch_traffic.jsonl`). It lives on the instance disk and is reset on redeploy/restart.
- **Endpoints** (disabled unless the `LOG_TOKEN` env var is set; pass `?token=<LOG_TOKEN>` or header `X-Log-Token`):
  - `GET /logs?token=…&session_id=S-014&limit=500&offset=0` — entries (newest last) plus a per-session count.
  - `GET /logs/download?token=…` — the whole log as JSON lines.

## Running Locally & Testing

```bash
# Create virtual environment and install dependencies
python3 -m venv .venv
.venv/bin/python3 -m pip install -r requirements.txt

# Run the test suite
.venv/bin/python3 -m pytest -v

# Start the server locally
.venv/bin/python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

See [TEST_CASES_AND_CORNER_CASES.md](./TEST_CASES_AND_CORNER_CASES.md) for the complete matrix of test cases and corner cases across all 9 scoring dimensions.
