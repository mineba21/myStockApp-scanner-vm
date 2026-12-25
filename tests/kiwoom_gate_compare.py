"""세 실행 환경 비교 (테스트 전용 도구). 실제 키움 호출 없음.

    python -m tests.kiwoom_gate_compare --seeds 60 --envs s01_only gate_off gate_shadow --out result.json

같은 seed 는 같은 시나리오·같은 응답 지연 순서다. 기준은 docs/superpowers/specs/2026-12-25-kiwoom-call-gate-design.md 2장.
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict

STAGES = ("first_sell", "cancel_request", "cancel_confirm", "replace")
GAP_LIMIT, MAX_ADDED, P95_ADDED = 90.0, 0.3, 0.1        # C1·C3


def _one(job):
    import tests.conftest  # noqa: F401  운영 .env·DB 격리 (먼저 import)
    import logging
    logging.disable(logging.CRITICAL)
    from tests.kiwoom_gate_sim import Sim
    env, seed = job
    d = tempfile.mkdtemp(prefix="gate-cmp-")
    try:
        return env, seed, Sim(env, seed, d).run().result()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def pct(values, q):
    v = sorted(values)
    return v[min(len(v) - 1, max(0, math.ceil(q * len(v)) - 1))] if v else None


def dist(values):
    return {"n": len(values), "p50": pct(values, .5), "p95": pct(values, .95), "p99": pct(values, .99),
            "max": max(values, default=None)}


def summarize(rows):
    out = {}
    for env, runs in rows.items():
        stages = defaultdict(list)
        for r in runs.values():
            for k, v in r["stages"].items():
                stages[k.split(":")[1]].append(v)
        gaps = [g for r in runs.values() for gs in r["gaps"].values() for g in gs]
        out[env] = {**{s: dist(stages[s]) for s in STAGES}, "watch_gap": dist(gaps),
                    "watch_gap_over_90": sum(g > GAP_LIMIT + 1 for g in gaps),
                    "tick_sec": dist([t for r in runs.values() for t in r["tick_sec"]]),
                    **{k: sum(r[k] for r in runs.values()) for k in
                       ("s01_429", "p2_429", "shadow_429", "oversold", "early_replace", "shadow_orders")},
                    "calls": {w: sum(r["calls"][w] for r in runs.values()) for w in ("S01", "P2", "SHADOW")},
                    "token": {w: sum(r["token"][w] for r in runs.values()) for w in ("S01", "P2", "SHADOW")},
                    "token_wait": dist([w[2] for r in runs.values() for w in r["token_wait"]]),
                    "token_wait_on_shadow": sum(w[1] == "SHADOW" for r in runs.values() for w in r["token_wait"])}
    return out


def added(rows, base, env):
    """같은 seed·같은 종목의 단계별 지연 차이."""
    out = defaultdict(list)
    for seed, r in rows[env].items():
        b = rows[base][seed]
        for k in sorted(set(r["stages"]) | set(b["stages"])):
            if k not in r["stages"] or k not in b["stages"]:
                out["missing"].append((seed, k))
            else:
                out[k.split(":")[1]].append(r["stages"][k] - b["stages"][k])
        gap = max((g for gs in r["gaps"].values() for g in gs), default=0)
        out["max_watch_gap"].append(gap - max((g for gs in b["gaps"].values() for g in gs), default=0))
    return {k: (v if k == "missing" else dist(v)) for k, v in out.items()}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=60)
    ap.add_argument("--envs", nargs="+", default=["s01_only", "gate_off", "gate_shadow"])
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--out")
    ap.add_argument("--shard", type=int, help="내부용: 이 조각만 돌려 한 줄 JSON 으로 낸다")
    a = ap.parse_args(argv)
    if a.shard is not None:
        for seed in range(a.shard, a.seeds, a.jobs):
            for env in a.envs:
                print(json.dumps(_one((env, seed))), flush=True)
        return
    rows = defaultdict(dict)
    procs = [subprocess.Popen([sys.executable, "-m", "tests.kiwoom_gate_compare", "--seeds", str(a.seeds), "--jobs",
                               str(a.jobs), "--shard", str(i), "--envs", *a.envs], stdout=subprocess.PIPE, text=True)
             for i in range(a.jobs)]
    for p in procs:
        for line in p.communicate()[0].splitlines():
            env, seed, r = json.loads(line)
            rows[env][seed] = r
    if any(p.returncode for p in procs):
        raise SystemExit("일부 조각이 실패했습니다")
    res = {"seeds": a.seeds, "summary": summarize(rows),
           "added": {e: added(rows, a.envs[0], e) for e in a.envs[1:]}}
    if a.out:
        with open(a.out, "w") as f:
            json.dump({**res, "raw": {e: {s: r["stages"] for s, r in v.items()} for e, v in rows.items()}}, f)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
