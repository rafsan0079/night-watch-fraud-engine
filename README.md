# Night Watch — real-time fraud rule engine

[![tests](https://github.com/rafsan0079/night-watch-fraud-engine/actions/workflows/tests.yml/badge.svg)](https://github.com/rafsan0079/night-watch-fraud-engine/actions/workflows/tests.yml)

A real-time bank fraud rule engine for the Byte City AI Hackathon (RUET CSE Fest 2K27), Mission 01.
One HTTP service, `GET /health` and `POST /decide`, that keeps every night's ledger right while
events arrive late, twice or out of order, and runs fraud rules that the risk desk writes in **plain English**.

**Live:** https://night-watch-production-703d2670.up.railway.app
([health](https://night-watch-production-703d2670.up.railway.app/health) ·
[API docs](https://night-watch-production-703d2670.up.railway.app/docs))

## Results

| Check | Result |
|---|---|
| Automated tests (`pytest`) | 77 passing, no API key needed |
| Night 0 replay (official practice night) | 7/7 responses exact, locally and on the live service |
| Night 0 with the offline parser only | 7/7: every rule compiled with no AI call |
| 5 nights replayed at once on the live service | 5 × 7/7 |

## Architecture

```mermaid
flowchart LR
    G[Grader] -->|POST /decide| V[Validation<br/>400 errors]
    V --> S[Session<br/>per night]
    S --> O[Reorder by seq<br/>gap timeout · duplicates]
    O --> P{Event type}
    P -->|money in| C[Credit · APPROVE]
    P -->|money out| F[Frozen? → Funds? → Rules → Hold capacity → Freeze]
    P -->|rules| R[Hybrid compiler]
    R --> K[(Cache)]
    R --> X[Offline parser]
    R --> L[Claude fallback]
    F --> A[Apply · store · respond]
```

### Rules in plain English → exact rules

The desk speaks a rule; the offline parser turns it into the rule language with no AI call:

> If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM
> was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest.

```json
{ "when": { "all": [
    { "fact": "f.failed_logins_45m",   "op": "gte", "value": 2 },
    { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 } ] },
  "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": false, "stop": false }
```

If the parser can't account for every word, it refuses rather than guess, and the text goes to Claude.

## Layout

| File | What it does |
|---|---|
| `app/main.py` | HTTP layer: JSON parsing, validation order, session routing |
| `app/validation.py` | Every 400 error of Problem Statement §8.4 |
| `app/session.py` | One night: seq ordering, gap timeout, duplicates, ledger, holds, freezes, verdicts, the decision pipeline (§10.2) |
| `app/keywords.py` | The whole keyword table: event fields, built-in facts, every feature |
| `app/engine.py` | Condition evaluation (strict types, missing facts) and ruleset execution |
| `app/parser.py` | Offline parser: English rule text → compiled rule with no AI call; gives up when unsure |
| `app/compiler.py` | Hybrid compiler: cache → offline parser → Claude, with validation, majority vote and a cache |
| `app/seed_cache.json` | Compiled forms of the Night 0 texts (taken from the Rule Language PDF) |

## How it works

- **Ordering.** Each night has one drain task that processes events strictly in `seq` order.
  - An early event waits in a buffer.
  - A missing seq is given up after `gap_timeout_ms`, and a late copy of it gets `409 STALE_SEQ`.
  - Duplicates get the stored response; a different payload gets `409 PAYLOAD_MISMATCH`. `received_at` is ignored when comparing.
- **Concurrency.** Everything runs in one asyncio loop, and a night is processed one event at a time, so a rush of requests on one account can never overdraw it. Run **one worker**: all state is in memory.
- **Rules.** `SESSION_START` and `RULES_UPDATE` are ACKed at once (the expected answer is always the ACK, Rule Language §1.8), and compiling starts in the background.
  - The next money-out event waits for the compile, but **never more than 5 s** (`NW_COMPILE_BUDGET`). Compiling counts toward the 8 s limit of the requests waiting on it.
  - Rules that are late or fail are left out, and the rest of the new ruleset goes live. A late rule is added as soon as it finishes compiling.
  - If no rule compiles at all, the previous ruleset stays in force (or the default, after `SESSION_START`), as §1.8 says.
  - Disabled rules are never compiled.
- **Compiler.** Each enabled rule text tries, in order: the cache, then the offline parser, then Claude.
  - **Offline parser** (`app/parser.py`). A deterministic parser for the desk's conventions (§1.7): outcome words, grouping words (`both … and`, `either … or`, `any one of these:`, `three things come together:`, `it is not the case that`), boundary phrases, quoted values, named types, empty lists, enum words, and phrase → keyword matching for every event field, built-in fact and feature. It needs no API key and runs in about a millisecond.
  - It **fails closed**: if any word is unaccounted for, a phrase matches zero or several keywords, or the sentence can be grouped more than one way, it returns nothing and the text goes to Claude. So unknown concepts (`UNDEFINED:…`) are always left to Claude.
  - **Claude** handles everything else (`claude-opus-5-5`, effort `low`). Two samples run in parallel, and a third breaks a disagreement.
  - The output is validated strictly: known keywords, operators and value types.
  - Results are cached by text in memory and in `data/compiled_cache.json`, so a repeated text always compiles the same way and costs nothing.
  - Things the keyword table doesn't define compile to `UNDEFINED:…` facts, which read as missing.

### Checked against the spec

- Duplicates: same `seq` and payload; `received_at` is network timing (§7.2), so it is ignored when comparing.
- A lost seq is given up `gap_timeout_ms` after a later event is waiting (§6.2); its late copy gets `409 STALE_SEQ`.
- A failed ruleset never answers 422: the ACK is always the expected answer (§1.8).

### Assumption to check

When several matched rules disagree, the final decision is the most severe one (DECLINE > HOLD > APPROVE). `reason_codes` is then the list of matched reasons in evaluation order, without duplicates and without `NONE`, or `["NONE"]` if no reason remains. The spec does not define this combination outright.

## Run locally

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
ant auth login   # or set ANTHROPIC_API_KEY; only needed for texts the offline parser can't read
.venv/bin/uvicorn app.main:app --port 8000
```

Test:

```bash
.venv/bin/python -m pytest -q
.venv/bin/python tests/replay.py ../Night_Watch_Night_0.json http://127.0.0.1:8000
```

GitHub Actions runs the tests on every push. The replay needs the contest's Night 0 file, which is not in this repo.

Settings (environment variables):

| Variable | Default | What it sets |
|---|---|---|
| `NW_MODEL` | `claude-opus-5-5` | Model used to compile rule texts |
| `NW_EFFORT` | `low` | Effort level for compiling |
| `NW_SAMPLES` | `2` | Compile samples drawn per new rule text |
| `NW_CACHE` | `data/compiled_cache.json` | Where compiled rules are cached on disk |
| `NW_COMPILE_BUDGET` | `5.0` | Max seconds a ruleset compiles before money events go ahead |
| `NW_PARSER` | `1` | `0` turns the offline parser off (Claude only) |
| `NW_SEED` | `1` | `0` skips the seeded Night 0 answers (useful to test the parser alone) |

## Deploy

Use any host that runs a Docker container with **one always-on instance**. A host that sleeps when idle loses the in-memory nights and may miss the 8-second limit after waking. Set `ANTHROPIC_API_KEY` as a secret on the host to turn on the Claude fallback.

- **Railway** (live deployment): `railway.json` builds the `Dockerfile`, checks `/health`, runs one replica and never sleeps.
- **Render**: `render.yaml` sets up an always-on service.
