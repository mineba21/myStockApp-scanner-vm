"""승인기의 실제 시간 비용 (C6·C7·C10). 실제 키움 호출 없음, 임시 폴더만 쓴다.

    python -m tests.kiwoom_gate_bench

운영 VM 이 아닌 이 컴퓨터에서 잰 값이다. 디스크·CPU 가 다른 VM 에서는 다시 재야 한다.
S01 은 승인 권한을 가진 앱 안에서 도는 경우와, 권한이 없는 다른 프로세스에서 도는 경우(알림만 보낸다)를 모두 잰다.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time

CHILD = """
import json, os, sys, threading, time
from trading import kiwoom_call_gate as G
spec = json.loads(sys.argv[1])
G._port = lambda key: spec["port"]
class C: app_key, mode = 'bench', 'real'
g, rows, ticks, stop = G.gate_for(C), {0: [], 2: []}, [], threading.Event()
if spec["disk"]:                                   # 모든 파일 호출이 느리거나 멎은 디스크
    for name in ("open", "pread", "pwrite", "fstat", "replace"):
        real = getattr(os, name)
        setattr(os, name, lambda *a, _r=real, **k: (time.sleep(spec["disk"]) if threading.current_thread().name.startswith("kiwoom-gate") else None, _r(*a, **k))[1])
if spec["app"]:
    g.claim()
print("ready", flush=True); sys.stdin.readline()
end = time.time() + spec["sec"]
def calls(level, gap):
    while time.time() < end:
        t = time.perf_counter(); g.after_send(g.before_send(level, 'usa20101'), 200); rows[level].append(time.perf_counter() - t)
        time.sleep(gap)
def s01():                                         # tick 1회 = 시작 표시 + 조회 20건 + 뒤쪽 작업 맡기기 + 끝 표시
    while time.time() < end:
        t = time.perf_counter(); epoch = G.s01_started()
        for i in range(20):
            c = time.perf_counter(); g.after_send(g.before_send(0, 'usa20101'), 429 if i == 7 else 200); rows[0].append(time.perf_counter() - c)
        G.in_background(lambda e=epoch: g.grant_shadow(time.time() + 20, e)); G.s01_finished()
        ticks.append(time.perf_counter() - t)
        time.sleep(spec["tick_gap"])
ths = ([threading.Thread(target=s01)] if spec["s01"] else []) + [threading.Thread(target=calls, args=(2, spec["gap"])) for _ in range(spec["p2"])]
[t.start() for t in ths]; [t.join() for t in ths]
print(json.dumps([rows[0], rows[2], ticks]), flush=True)
os._exit(0)
"""


def pct(v, q):
    v = sorted(v)
    return round(v[min(len(v) - 1, int(q * len(v)))] * 1000, 3) if v else None


def run(env, port, procs, *, sec=8, disk=0.0, gap=0.2, tick_gap=0.5, freeze=False):
    import signal
    specs = [{"port": port, "sec": sec, "disk": disk, "gap": gap, "tick_gap": tick_gap, **p} for p in procs]
    ps = []
    for s in specs:                                # 앱이 먼저 떠서 승인 권한을 얻는다
        p = subprocess.Popen([sys.executable, "-c", CHILD, json.dumps(s)], env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
        assert p.stdout.readline().strip() == "ready"
        ps.append(p)
    for p in ps[1 if freeze else 0:]:
        p.stdin.write("go\n")
        p.stdin.flush()
    if freeze:
        ps[0].send_signal(signal.SIGSTOP)
    out = [json.loads(p.stdout.readline()) for p in ps[1 if freeze else 0:]]
    for p in ps:
        p.kill()
        p.wait()
    s01, p2, ticks = ([x for o in out for x in o[i]] for i in range(3))
    return {"s01_calls": len(s01), "s01_p50_ms": pct(s01, .5), "s01_p99_ms": pct(s01, .99), "s01_max_ms": pct(s01, 1),
            "tick_max_ms": pct(ticks, 1), "p2_calls": len(p2), "p2_max_ms": pct(p2, 1)}


def main():
    APP = {"app": True, "s01": True, "p2": 2}
    OTHER = {"app": False, "s01": False, "p2": 3}
    FOREIGN = {"app": False, "s01": True, "p2": 0}
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "KIWOOM_CALL_GATE": "ON", "KIWOOM_CALL_GATE_DIR": d}
        base = 31000 + os.getpid() % 500
        cases = {"정상": dict(procs=[APP, OTHER]),
                 "극단 (P2 초당 수백 건, 프로세스 4개)": dict(procs=[APP, OTHER, OTHER, FOREIGN], gap=0.01, tick_gap=0.05),
                 "디스크 90ms 지연": dict(procs=[APP, OTHER, FOREIGN], disk=0.09),
                 "디스크 정지 (호출마다 30초)": dict(procs=[APP, OTHER, FOREIGN], disk=30.0),
                 "승인 권한 프로세스 멎음 (SIGSTOP)": dict(procs=[{**APP, "s01": False, "p2": 0}, OTHER, FOREIGN], freeze=True)}
        res = {name: run(env, base + i, **kw) for i, (name, kw) in enumerate(cases.items())}
    rows = list(res.values())
    res["C6"] = rows[0]["s01_p99_ms"] <= 10 and all(r["s01_max_ms"] <= 50 for r in rows)
    res["C7"] = all(r["tick_max_ms"] <= 100 for r in rows)
    res["C10"] = all(r["p2_max_ms"] <= 1000 for r in rows)
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
