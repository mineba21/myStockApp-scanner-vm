"""S01 우선권 설계 비교용 이산 시간 모의 (테스트 전용, 제품 코드 아님). 실제 키움 호출 없음.

모델: account1 App Key 하나를 S01(30초 tick마다 연속 조회, 응답을 받으면 바로 다음 요청)과 SHADOW(30초 tick,
자체 1초 간격)가 함께 쓴다. 키움 한도는 '최근 1초 안 전송 수 ≤ limit' 로 근사한다 (실제 산정 방식은 미검증).

정책:
- none : 지금 구조. 각자 준비되면 보낸다 (SHADOW 는 자체 1/s 만 지킨다).
- A    : SHADOW 가 S01 tick 진행 중(busy)이면 보내지 않는다. S01 은 바뀌지 않는다. busy 는 SHADOW 가 보내기 직전에만
         확인하므로, 이미 보낸 SHADOW 요청 직후 S01 tick 이 시작되면 같은 1초 창에 겹친다.
- B    : App Key 단위 공통 승인기. 모든 전송이 승인기를 거친다 (S01 포함 = S01 변경 필요). 창 용량 capacity,
         우선순위 S01 > SHADOW, SHADOW 는 S01 대기 요청이 없고 창에 reserve 만큼 여유가 있을 때만.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Result:
    sends: list = field(default_factory=list)          # (t, client)
    s01_delay_by_shadow: float = 0.0                   # SHADOW 때문에 S01 이 늦어진 최대 초

    def max_window(self, clients=None, width=1.0) -> int:
        ts = sorted(t for t, c in self.sends if clients is None or c in clients)
        best, j = 0, 0
        for i, t in enumerate(ts):
            while ts[j] <= t - width:
                j += 1
            best = max(best, i - j + 1)
        return best

    def s01_exposed(self, limit: int, width=1.0) -> int:
        """한도를 넘는 1초 창 안에서 보낸 S01 요청 수 (429 위험 노출)."""
        ts = sorted(self.sends)
        n = 0
        for t, c in ts:
            if c != "S01":
                continue
            cnt = sum(1 for u, _ in ts if t - width < u <= t)
            if cnt > limit:
                n += 1
        return n


def simulate(policy: str, *, duration=120.0, tick=30.0, s01_calls=8, s01_latency=0.22, shadow_calls=20,
             shadow_gap=1.0, shadow_offset=-0.05, capacity=4, reserve=1, step=0.01) -> Result:
    res = Result()
    s01_queue: list[float] = []       # 준비 시각
    s01_next_tick, shadow_next_tick = 0.0, shadow_offset % tick
    s01_left = 0
    s01_ready_at = None
    shadow_left, shadow_ready_at = 0, None
    t = 0.0
    window: list[float] = []

    def admit(now):
        while window and window[0] <= now - 1.0:
            window.pop(0)
        return len(window)

    while t < duration:
        if t >= s01_next_tick - 1e-9:
            s01_left, s01_ready_at = s01_calls, t
            s01_next_tick += tick
        if t >= shadow_next_tick - 1e-9:
            shadow_left, shadow_ready_at = shadow_calls, t
            shadow_next_tick += tick
        s01_busy = s01_left > 0
        # S01
        if s01_left and t >= s01_ready_at - 1e-9:
            ok = True
            if policy == "B":
                ok = admit(t) < capacity
            if ok:
                res.sends.append((round(t, 4), "S01"))
                window.append(t)
                s01_left -= 1
                s01_ready_at = t + s01_latency
        # SHADOW
        if shadow_left and t >= shadow_ready_at - 1e-9:
            ok = True
            if policy == "A":
                ok = not s01_busy
            elif policy == "B":
                s01_waiting = s01_left > 0 and t >= s01_ready_at - 1e-9
                ok = not s01_waiting and admit(t) < capacity - reserve
            if ok:
                res.sends.append((round(t, 4), "SHADOW"))
                window.append(t)
                shadow_left -= 1
                shadow_ready_at = t + shadow_gap
        t = round(t + step, 6)
    return res
