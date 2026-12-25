# Codex 독립 리뷰 요청 프롬프트 (키움 공통 호출 승인기)

아래를 그대로 붙여 넣는다.

```text
저장소: myStockApp-scanner-vm, 브랜치 claude/kiwoom-call-gate, 범위 99ed404..HEAD (읽기 전용 리뷰).
코드 수정, 커밋, push, 실제 키움 호출, 운영 DB·VM 접근은 하지 마세요. .env 를 읽지 마세요.

먼저 읽을 것: AGENTS.md, docs/kiwoom_call_gate.md, docs/superpowers/specs/2026-12-25-kiwoom-call-gate-design.md, docs/auto_stop_sell.md 의
LIVE 2단계 절. 설명을 믿지 말고 코드로 확인하세요. 문서와 코드가 다르면 코드 기준으로 차이를 적어 주세요.

배경: S01 자동손절은 LIVE 2단계(300초 미체결 취소, 잔여 재주문)로 운영 중입니다. 승인기는 자동매수 SHADOW 가 S01 을 방해하지 못하게 하려는
것이며 기본 OFF 입니다.

반드시 답할 질문
1. S01 의 매도 가격·수량·취소 조건·재주문·UNKNOWN 정책·상태 머신이 바뀌었는가? (engine.py 는 데코레이터 3개, service.py 1개, runner.py 는
   tick 분리와 허가 기록만 의도했습니다.) runner 의 예외·반환값·잠금 해제가 모든 경로에서 이전과 같은가?
2. 승인기 코드(kiwoom_call_gate.py)의 예외·정체·디스크 오류가 S01 요청을 실패, 재전송, 0.05초 넘게 지연시킬 수 있는 경로가 있는가?
   KIWOOM_CALL_GATE=OFF 는 정말 기존 전송과 같은가?
3. SHADOW 가 허가 없이 나가거나, 동시에 2건 나가거나, 미확정 주문·열린 청산·EXITING·hold 중에 나갈 수 있는 순서가 있는가? tick 시작의 회수와
   전송 직전 승인 사이 경쟁, 스레드·프로세스·fork·SIGKILL·시계 역행을 포함해 주세요.
4. 상태 파일(4096바이트 pwrite+체크섬)과 flock 이 다중 프로세스에서 갱신 유실이나 거짓 정상을 만들 수 있는가? 폴더 삭제·교체, 권한 변경은?
5. 토큰: 감시 시간의 SHADOW 발급이 정말 0건인가? _issue_detached 가 S01 의 새 토큰을 덮거나, 세대·실패 기록을 어긋나게 할 수 있는가?
6. 429·Retry-After 처리에서 쿨다운이 짧아지거나 사라지는 경우가 있는가? 응답 본문으로만 오는 한도 초과(HTTP 200)는 놓치는가?
7. 승인기를 거치지 않는 키움 HTTP 경로가 남아 있는가? 문서의 통제 불가 경로 목록에 빠진 것은?
8. 시험이 결함을 놓칠 곳: tests/kiwoom_gate_sim.py 의 가짜 서버·가상 시간이 실제와 달라 통과가 의미 없는 부분, 사전 기준 C1~C10 의 판정
   방식(tests/kiwoom_gate_compare.py)이 유리하게 기운 부분. 특히 구현 후 추가한 --fixed-screen 과 exposed_429 가 타당한가?

실행해도 되는 명령: python -m pytest tests/test_kiwoom_call_gate.py tests/test_kiwoom_gate_s01.py tests/test_kiwoom_gate_faults.py
tests/test_kiwoom_gate_ops.py, python -m tests.kiwoom_gate_compare --seeds 30, python -m tests.kiwoom_gate_bench

출력: 심각도(P0 LIVE 차단 / P1 SHADOW 활성화 차단 / P2 / P3), 파일:줄, 재현 순서, 근거, 최소 수정안. 확인하지 못한 항목은 "미확인"으로 따로
적고 통과로 쓰지 마세요. 마지막에 "승인기 OFF 로 병합", "승인기 ON + 자동매수 OFF", "SHADOW 활성화" 세 단계를 각각 판정해 주세요.
```
