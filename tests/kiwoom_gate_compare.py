"""세 실행 환경 비교 (테스트 전용 도구). 실제 키움 호출 없음.

    python -m tests.kiwoom_gate_compare --seeds 60 --envs s01_only gate_off gate_shadow --out result.json

    ... --seconds 1800            30분 모의 (기본 12분은 대부분이 손절 처리 중이라 SHADOW 가 거의 보내지 않는다)
    ... --faults                  세 환경에 같은 장애 (토큰 만료, 주문·조회 응답 유실, 429+Retry-After, SHADOW 정체)
    ... --screen 20 300           추가 스트레스: 화면 조회 간격을 바꾼다 (기준 모델은 40~80초)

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
from concurrent.futures import ThreadPoolExecutor

STAGES = ("first_sell", "cancel_request", "cancel_confirm", "replace")
GAP_LIMIT, MAX_ADDED, P95_ADDED, TICK = 90.0, 0.3, 0.1, 30        # C1·C2·C3


def _one(job):
    import tests.conftest  # noqa: F401  운영 .env·DB 격리 (먼저 import)
    import logging
    logging.disable(logging.CRITICAL)
    from tests.kiwoom_gate_sim import Sim
    env, seed, fixed, screen, faults, seconds = job
    d = tempfile.mkdtemp(prefix="gate-cmp-")
    try:
        return env, seed, Sim(env, seed, d, fixed_screen=fixed, screen=tuple(screen), faults=faults).run(seconds).result()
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
                       ("s01_429", "p2_429", "exposed_429", "shadow_429", "oversold", "early_replace", "shadow_orders",
                        "lost_orders", "shadow_ticks")},
                    "shadow_at_once": max(r["shadow_at_once"] for r in runs.values()),
                    "p2_wait": {**dist([w for r in runs.values() for w in r["p2_waits"]]),
                                "waited": sum(w > 0.001 for r in runs.values() for w in r["p2_waits"])},
                    "calls": {w: sum(r["calls"][w] for r in runs.values()) for w in ("S01", "P2", "SHADOW")},
                    "token": {w: sum(r["token"][w] for r in runs.values()) for w in ("S01", "P2", "SHADOW")},
                    "trouble": {k: sum(r["trouble"][k] for r in runs.values()) for k in ("read_budget", "lease_lost",
                                                                                         "quote_stale")},
                    "tick_status": sorted({x for r in runs.values() for x in r["tick_status"]}),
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
        # 참고 값: 실제 시각이 늦어졌는지. 위의 단계별 지연은 앞 단계가 빨라지면 시각이 같아도 늘어난 것으로 계산된다
        for k in set(r["at"]) & set(b["at"]):
            out["clock_time"].append(r["at"][k] - b["at"][k])
        for who in ("s01_429", "p2_429"):
            if r[who] > b[who]:
                out[f"more_{who}"].append((seed, b[who], r[who]))
    res = {k: (v if k == "missing" or k.startswith("more_") else dist(v)) for k, v in out.items()}
    res["over_limit"] = {k: sum(x > MAX_ADDED for x in out[k]) for k in (*STAGES, "clock_time")}
    res["clock_time_earlier"] = sum(x < -MAX_ADDED for x in out["clock_time"])
    return res


def verdict(summary, add, base, env):
    """사전에 정한 기준 중 이 모의로 잴 수 있는 것. (C6·C7 은 tests/kiwoom_gate_bench.py)"""
    a, b, e = add, summary[base], summary[env]
    return {"C1": "missing" not in a and all(a[s]["max"] <= MAX_ADDED and a[s]["p95"] <= P95_ADDED for s in STAGES),
            "C2": "missing" not in a and all(a[s]["max"] < TICK - 1 for s in STAGES),
            "C3": e["watch_gap_over_90"] <= b["watch_gap_over_90"] and a["max_watch_gap"]["max"] <= MAX_ADDED,
            # 합계만 보면 한 seed 의 증가가 다른 seed 의 감소에 가려진다: seed 마다도 늘지 않아야 한다
            "C4": e["s01_429"] <= b["s01_429"] and e["p2_429"] <= b["p2_429"] and e["exposed_429"] == 0
            and "more_s01_429" not in a and "more_p2_429" not in a,
            "C5": e["token"]["SHADOW"] == 0 and e["token_wait_on_shadow"] == 0,
            "C8": all(e["trouble"][k] <= b["trouble"][k] for k in e["trouble"]) and e["tick_status"] == b["tick_status"],
            "C9": e["oversold"] == e["early_replace"] == e["shadow_orders"] == 0,
            "C10": (e["p2_wait"]["max"] or 0) <= 1.0 + 1e-6,
            "SHADOW 동시 1건": e["shadow_at_once"] <= 1}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=60)
    ap.add_argument("--fixed-screen", action="store_true", help="화면 조회 시작 시각을 고정한다")
    ap.add_argument("--seconds", type=int, default=720)
    ap.add_argument("--screen", type=float, nargs=2, default=(40, 80))
    ap.add_argument("--faults", action="store_true")
    ap.add_argument("--start", type=int, default=0, help="첫 seed")
    ap.add_argument("--envs", nargs="+", default=["s01_only", "gate_off", "gate_shadow"])
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--out")
    ap.add_argument("--shard", type=int, help="내부용: 이 조각만 돌려 한 줄 JSON 으로 낸다")
    a = ap.parse_args(argv)
    if a.shard is not None:
        for seed in range(a.start + a.shard, a.start + a.seeds, a.jobs):
            for env in a.envs:
                print(json.dumps(_one((env, seed, a.fixed_screen, a.screen, a.faults, a.seconds))), flush=True)
        return
    rows = defaultdict(dict)
    base = [sys.executable, "-m", "tests.kiwoom_gate_compare", "--seeds", str(a.seeds), "--start", str(a.start), "--jobs",
            str(a.jobs), *(["--fixed-screen"] if a.fixed_screen else []), *(["--faults"] if a.faults else []),
            "--seconds", str(a.seconds), "--screen", *map(str, a.screen), "--envs", *a.envs, "--shard"]
    procs = [subprocess.Popen([*base, str(i)], stdout=subprocess.PIPE, text=True) for i in range(a.jobs)]
    with ThreadPoolExecutor(len(procs)) as pool:            # 함께 읽는다: 차례로 읽으면 파이프가 찬 조각이 멈춰 기다린다
        outs = list(pool.map(lambda p: p.communicate()[0], procs))
    for text in outs:
        for line in text.splitlines():
            env, seed, r = json.loads(line)
            rows[env][seed] = r
    if any(p.returncode for p in procs):
        raise SystemExit("일부 조각이 실패했습니다")
    res = {"seeds": [a.start, a.seeds], "seconds": a.seconds, "screen": list(a.screen), "faults": a.faults,
           "summary": summarize(rows)}
    pairs = [(a.envs[0], e) for e in a.envs[1:]] + ([("gate_off", "gate_shadow")] if {"gate_off", "gate_shadow"} <=
                                                    set(a.envs[1:]) else [])
    res["verdict"] = {f"{e} vs {b}": verdict(res["summary"], added(rows, b, e), b, e) for b, e in pairs}
    res["added"] = {f"{e} vs {b}": added(rows, b, e) for b, e in pairs}
    if a.out:
        with open(a.out, "w") as f:
            json.dump({**res, "raw": {e: {s: r["stages"] for s, r in v.items()} for e, v in rows.items()}}, f)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
