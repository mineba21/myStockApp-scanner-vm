"""알림 전송: 채널(Slack·Telegram)마다 결과·재시도를 따로 관리하고, 전송이 느려도 tick 을 붙잡지 않는다.

- 채널마다 스레드 하나가 한 번에 한 묶음만 보낸다. tick 은 전체 `NOTIFY_WAIT_SEC` 까지만 기다리고, 늦은 결과는 다음 tick 이
  거둔다. 스레드는 저널에 접근하지 않는다 (쓰기는 엔진 tick 만 한다).
- 한 묶음은 최대 `NOTIFY_BATCH` 건이고 첫 실패에서 멈춘다. 실패한 채널은 0·60·120…최대 600초 쉰다. 아직 시도하지 않은
  URGENT 는 쉬는 중에도 보낸다.
- 순서: URGENT(시도가 적은 것 먼저, 채널 장애 중이면 최신 것 먼저) → 나머지(오래된 순) → `DEMOTE_AFTER`번 이상 거절된 것.
- 한 건이 `STUCK_SEC` 넘게 돌아오지 않으면 실패로 보고 나머지를 새 스레드로 잇는다 (채널당 `MAX_STUCK` 개까지). 멈춘 항목은
  돌아올 때까지 다시 보내지 않는다. 서로 다른 `MAX_STUCK`+1건이 모두 돌아오지 않으면 채널은 하나가 끝날 때까지 멈춘다.
- 시도 횟수와 쉬는 시각은 메모리에만 둔다. 어느 채널에 이미 보냈는지는 엔진이 저널(`notify_partial`)에 남긴다.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from typing import Callable, NamedTuple

log = logging.getLogger(__name__)

NOTIFY_WAIT_SEC = 3.0
NOTIFY_BATCH = 20
BACKOFF_STEP_SEC, BACKOFF_MAX_SEC = 60, 600
DEMOTE_AFTER = 3
STUCK_SEC = 60                   # 한 건이 이보다 오래 돌아오지 않으면 실패로 보고 채널을 새 스레드로 잇는다
MAX_STUCK = 3                    # 채널마다 돌아오지 않은 스레드의 최대 수 (넘으면 하나가 끝날 때까지 기다린다)
DIRECT_MAX = 50


class Item(NamedTuple):
    key: object                      # 이벤트 id(int) 또는 ("direct", 이름)
    level: str
    text: str


def channels_of(notifier) -> dict[str, Callable[[str, str], bool]]:
    """notifier.channels() 가 있으면 설정된 채널별 전송 함수, 없으면 notifier 자체를 채널 하나로 본다."""
    if notifier is None:
        return {}
    channels = getattr(notifier, "channels", None)
    return dict(channels()) if callable(channels) else {"default": notifier}


class _Job:
    def __init__(self, name, send, items, deadline):
        self.name, self.send, self.items, self.deadline = name, send, items, deadline
        self.results: list[tuple[object, bool]] = []
        self.taken = 0                                   # tick 이 거둔 결과 수
        self.last = time.monotonic()                     # 마지막으로 한 건이 끝난 시각
        self.thread = threading.Thread(target=self._run, name=f"auto-buy-notify-{name}", daemon=True)

    def _run(self):
        for i, item in enumerate(self.items):
            if i and time.monotonic() >= self.deadline:
                return                                   # 나머지는 다음 tick 에
            try:
                ok = bool(self.send(item.level, item.text))
            except Exception:
                log.warning("[자동매수 SHADOW] %s 알림 전송 실패", self.name, exc_info=True)
                ok = False
            self.results.append((item.key, ok))
            self.last = time.monotonic()
            if not ok:
                return


class Dispatcher:
    def __init__(self):
        self._jobs: dict[str, _Job] = {}
        self._stuck: dict[str, list[_Job]] = {}          # 돌아오지 않은 작업. 그 항목은 돌아올 때까지 다시 보내지 않는다
        self._tries: Counter = Counter()                 # (채널, 항목) → 실패 횟수
        self._fails: Counter = Counter()                 # 채널 → 연속 실패
        self._next: dict[str, float] = {}
        self._direct: dict[tuple[str, object], Item] = {}    # 저널을 거치지 않는 알림 (채널별 대기)

    def busy(self, name: str) -> bool:
        return name in self._jobs and self._jobs[name].thread.is_alive()

    def queue_direct(self, name: str, item: Item) -> None:
        """저널에 쓸 수 없을 때의 알림. 같은 항목은 한 건만 기다리고, 넘치면 오래된 것부터 버린다."""
        self._direct.setdefault((name, item.key), item)
        while len(self._direct) > DIRECT_MAX:
            self._direct.pop(next(iter(self._direct)))

    def _pick(self, name: str, items: list[Item], now: float) -> list[Item]:
        waiting = {j.items[j.taken].key for j in self._stuck.get(name, [])}
        items = [i for i in [i for (ch, _), i in self._direct.items() if ch == name] + items if i.key not in waiting]
        tries = {i.key: self._tries[(name, i.key)] for i in items}
        if now < self._next.get(name, 0):
            items = [i for i in items if i.level == "URGENT" and not tries[i.key]]

        def order(pair):
            n, urgent = tries[pair[1].key], pair[1].level == "URGENT"
            if n >= DEMOTE_AFTER:                        # 계속 거절되는 알림은 등급과 관계없이 뒤로 (다른 알림을 막지 않는다)
                return (2, n, pair[0])
            # 채널이 실패하고 있으면 새 긴급 알림부터: 오래된 실패가 새 알림을 막지 않는다. 정상이면 생긴 순서대로
            return (0, n, -pair[0] if self._fails[name] else pair[0]) if urgent else (1, 0, pair[0])
        return [i for _, i in sorted(enumerate(items), key=order)][:NOTIFY_BATCH]

    def send(self, channels: dict, pending: dict[str, list[Item]], now: float) -> list[tuple[str, object, bool]]:
        """쉬고 있는 채널에 일을 주고 잠시 기다린 뒤, 지금까지 끝난 결과 [(채널, 항목 key, 성공)] 를 돌려준다.

        호출 전에 `collect()` 로 지난 결과를 먼저 반영해야 이미 보낸 항목을 다시 고르지 않는다.
        """
        deadline = time.monotonic() + NOTIFY_WAIT_SEC
        for name, fn in channels.items():
            if name in self._jobs:
                continue
            items = self._pick(name, pending.get(name, []), now)
            if items:
                job = self._jobs[name] = _Job(name, fn, items, deadline)
                job.thread.start()
        for job in list(self._jobs.values()):
            job.thread.join(max(0.0, deadline - time.monotonic()))
        return self.collect(now)

    def collect(self, now: float) -> list[tuple[str, object, bool]]:
        out = []
        for name, job in list(self._jobs.items()):
            alive = self.busy(name)                      # 결과를 읽기 전에 확인한다 (끝난 작업은 결과가 더 늘지 않는다)
            results = job.results[job.taken:]
            job.taken += len(results)
            if not alive:
                del self._jobs[name]
            elif time.monotonic() - job.last >= STUCK_SEC:
                stuck = self._stuck.setdefault(name, [])
                if len(stuck) < MAX_STUCK:
                    log.warning("[자동매수 SHADOW] %s 알림 전송이 %d초 넘게 끝나지 않아 새로 시도합니다", name, STUCK_SEC)
                    stuck.append(self._jobs.pop(name))
                    results.append((job.items[job.taken].key, False))
            self._settle(name, results, now, out)
        for name, jobs in self._stuck.items():
            for job in [j for j in jobs if not j.thread.is_alive()]:      # 늦게라도 돌아왔다: 성공이면 다시 보내지 않는다
                jobs.remove(job)
                for key, ok in job.results[job.taken:]:
                    if ok:                               # 그 알림만 끝낸다. 채널 대기는 더 최근 결과의 것이라 건드리지 않는다
                        out.append((name, key, True))
                        self._delivered(name, key)
        return out

    def _delivered(self, name: str, key) -> None:
        self._tries.pop((name, key), None)
        self._direct.pop((name, key), None)

    def _settle(self, name: str, results: list, now: float, out: list) -> None:
        for key, ok in results:
            out.append((name, key, ok))
            if ok:
                self._fails[name], self._next[name] = 0, 0.0
                self._delivered(name, key)
            else:
                self._tries[(name, key)] += 1
                self._next[name] = now + min(self._fails[name] * BACKOFF_STEP_SEC, BACKOFF_MAX_SEC)
                self._fails[name] += 1

    def forget(self, keep: set) -> None:
        """더 기다리지 않는 이벤트의 시도 횟수를 지운다 (직접 알림은 대기 목록이 관리한다)."""
        for name, key in [k for k in self._tries if isinstance(k[1], int) and k[1] not in keep]:
            del self._tries[(name, key)]


_DISPATCHERS: dict[str, Dispatcher] = {}


def dispatcher(key: str) -> Dispatcher:
    """저널 경로별 하나 (프로세스 메모리): 엔진은 tick 마다 새로 만들어지므로 진행 중인 전송을 여기서 잇는다."""
    return _DISPATCHERS.setdefault(key, Dispatcher())
