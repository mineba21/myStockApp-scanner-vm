"""승인기의 실제 시간 비용 (C6·C7). 실제 키움 호출 없음, 임시 폴더만 쓴다.

    python -m tests.kiwoom_gate_bench

운영 VM 이 아닌 이 컴퓨터에서 잰 값이다. 디스크·CPU 가 다른 VM 에서는 다시 재야 한다.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time

CHILD = """
import json, sys, threading, time
from trading import kiwoom_call_gate as G
class C: app_key, mode = 'bench', 'real'
g, level, end, rows = G.gate_for(C), int(sys.argv[1]), time.time() + float(sys.argv[2]), []
def work():
    while time.time() < end:
        t = time.perf_counter(); g.before_send(level, 'usa20101'); rows.append(time.perf_counter() - t); time.sleep(float(sys.argv[4]))
ths = [threading.Thread(target=work) for _ in range(int(sys.argv[3]))]
[t.start() for t in ths]; [t.join() for t in ths]
print(json.dumps([rows, g.degraded()]))
"""


def pct(v, q):
    v = sorted(v)
    return round(v[min(len(v) - 1, int(q * len(v)))] * 1000, 3)


def run(jobs, sec, env, gap):
    ps = [subprocess.Popen([sys.executable, "-c", CHILD, str(level), str(sec), str(threads), str(gap)], env=env,
                           stdout=subprocess.PIPE, text=True) for level, threads in jobs]
    out = [json.loads(p.communicate()[0]) for p in ps]
    s01 = [x for (level, _), (rows, _) in zip(jobs, out) if level == 0 for x in rows]
    return {"calls": len(s01), "p50_ms": pct(s01, .5), "p99_ms": pct(s01, .99), "max_ms": round(max(s01) * 1000, 3),
            "degraded": any(d for _, d in out)}


def main():
    from trading import kiwoom_call_gate as G
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "KIWOOM_CALL_GATE": "ON", "KIWOOM_CALL_GATE_DIR": d}
        # 정상: 전달받은 조회 한도(5/s)의 네 배인 초당 20건. 극단: 초당 약 450건
        res = {"normal": run([(0, 1), (2, 1), (2, 1), (2, 1)], 15, env, 0.2),
               "extreme": run([(0, 1), (2, 3), (2, 3), (2, 3)], 8, env, 0.02)}
        os.environ.update(env)
        gate = G.gate_for(type("C", (), {"app_key": "stuck", "mode": "real"}))
        gate.revoke_shadow()
        fd = os.open(gate._lock_path, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        ticks, calls = [], []
        for _ in range(5):                       # 잠금이 멎은 채로 S01 tick(조회 20건)이 다섯 번
            gate._degraded_until = 0             # 30초가 지난 것으로 친다
            t = time.perf_counter()
            for _ in range(20):
                c = time.perf_counter()
                gate.after_send(gate.before_send(G.P0, "usa20101"), 200)
                calls.append(time.perf_counter() - c)
            ticks.append(time.perf_counter() - t)
        os.close(fd)
        res["stuck lock"] = {"tick_max_ms": round(max(ticks) * 1000, 2), "call_max_ms": round(max(calls) * 1000, 2)}
    res["C6"] = res["normal"]["p99_ms"] <= 10 and max(res["normal"]["max_ms"], res["extreme"]["max_ms"],
                                                      max(calls) * 1000) <= 50
    res["C7"] = max(ticks) <= 0.1
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
