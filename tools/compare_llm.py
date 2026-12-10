"""Compare the deterministic compiler with the LLM on the spec-style phrasing set.

Usage (key from the environment, or from a local .env file that is not committed):
    HF_TOKEN=hf_xxx python tools/compare_llm.py [--model Qwen/Qwen2.5-72B-Instruct] [--cases tests/data/rule_phrasings.json]

Prints, per case, whether each translator gets it right, the LLM latency, and totals.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def norm(c):
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        kids = []
        for x in c[k]:
            n = norm(x)
            kids += n[k] if k in n else [n]
        if len(kids) == 1:
            return kids[0]
        return {k: sorted(kids, key=lambda z: json.dumps(z, sort_keys=True))}
    if "not" in c:
        return {"not": norm(c["not"])}
    return {"fact": c["fact"], "op": c["op"], "value": None if c["op"] == "is_missing" else c.get("value")}


def key(rule):
    return (norm(rule["when"]), rule["decision"], rule["reason"], bool(rule.get("freeze", False)), rule["stop"])


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model")
    ap.add_argument("--cases", default=str(ROOT / "tests/data/rule_phrasings.json"))
    ap.add_argument("--concurrency", type=int, default=4)
    args = ap.parse_args()
    if args.model:
        os.environ["LLM_MODEL"] = args.model
    os.environ.setdefault("LLM_BUDGET_S", "30")

    from app import llm
    from app.compiler import compile_rule_text_regex

    if not llm.API_KEY:
        sys.exit("Set HF_TOKEN or LLM_API_KEY (environment or .env).")
    cases = json.loads(Path(args.cases).read_text(encoding="utf-8"))
    sem = asyncio.Semaphore(args.concurrency)

    async def run(i, case):
        async with sem:
            t0 = time.perf_counter()
            got = await llm.translate(case["text"])
            return i, got, time.perf_counter() - t0

    results = await asyncio.gather(*(run(i, c) for i, c in enumerate(cases)))
    rx_ok = llm_ok = 0
    lat = []
    for i, got, dt in sorted(results):
        case = cases[i]
        exp = key(case["expected"])
        r = compile_rule_text_regex({"id": "X", "priority": 1, "enabled": True, "text": case["text"]})
        rx = (norm(r.when), r.decision, r.reason, r.freeze, r.stop) == exp
        lm = got is not None and key(got) == exp
        rx_ok += rx
        llm_ok += lm
        lat.append(dt)
        if not (rx and lm):
            print(f"#{i:<3} regex={'OK ' if rx else 'BAD'} llm={'OK ' if lm else ('ERR' if got is None else 'BAD')} {dt:5.1f}s  {case['text'][:110]}")
            if got is not None and not lm:
                print("      llm:", json.dumps(got["when"])[:300])
    lat.sort()
    print(f"\nmodel {llm.MODEL}")
    print(f"regex {rx_ok}/{len(cases)}   llm {llm_ok}/{len(cases)}")
    print(f"llm latency: median {lat[len(lat)//2]:.1f}s  max {lat[-1]:.1f}s  (limit per request is 8s, budget LLM_BUDGET_S)")
    await llm._get_client().aclose()


asyncio.run(main())
