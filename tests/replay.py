"""Replay a Night file (Night_Watch_Night_0.json format) against a running service.

    python tests/replay.py ../Night_Watch_Night_0.json http://127.0.0.1:8000

Deliveries of a "seq" wave are sent one by one; consecutive deliveries of any
other wave (e.g. "ooo") with the same block are sent concurrently, staggered
by 50 ms in file order. Every graded field is compared (explanation is not).
"""
import asyncio
import json
import sys
import uuid

import httpx

GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after", "facts", "error")


def compare(expected_status, expected, status, got):
    problems = []
    if status != expected_status:
        problems.append(f"status {status} != {expected_status}")
    for k in GRADED:
        if k not in expected:
            continue
        if k == "facts":
            for name, v in expected["facts"].items():
                gv = (got.get("facts") or {}).get(name)
                if gv != v or type(gv) is not type(v):
                    problems.append(f"facts.{name}: {gv!r} != {v!r}")
        elif got.get(k) != expected[k]:
            problems.append(f"{k}: {got.get(k)!r} != {expected[k]!r}")
    return problems


async def run(path, base, fresh_session=True):
    night = json.load(open(path))
    deliveries = night["deliveries"]
    sid = f"{deliveries[0]['event']['session_id']}-{uuid.uuid4().hex[:6]}" if fresh_session else None
    groups, cur = [], []
    for d in deliveries:
        key = (d["wave"], d.get("block"))
        if d["wave"] != "seq" and cur and (cur[0]["wave"], cur[0].get("block")) == key:
            cur.append(d)
        else:
            if cur:
                groups.append(cur)
            cur = [d]
    groups.append(cur)

    failures = 0
    async with httpx.AsyncClient(base_url=base, timeout=10) as client:
        async def send(d, delay):
            await asyncio.sleep(delay)
            ev = dict(d["event"])
            if sid:
                ev["session_id"] = sid
            r = await client.post("/decide", json=ev)
            return d, r.status_code, r.json()

        for g in groups:
            results = await asyncio.gather(*(send(d, i * 0.05) for i, d in enumerate(g)))
            for d, status, body in results:
                probs = compare(d["status"], d["body"], status, body)
                tag = "ok  " if not probs else "FAIL"
                failures += bool(probs)
                print(f"{tag} seq {d['event']['seq']:>3} {d['event']['type']:<16} -> {status} {body.get('decision', body.get('error'))}")
                for p in probs:
                    print("       ", p)
    print(f"\n{len(deliveries) - failures}/{len(deliveries)} deliveries match")
    return failures


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000")) else 0)
