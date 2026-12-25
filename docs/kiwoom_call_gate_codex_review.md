# Codex 독립 재리뷰 요청 프롬프트 (키움 공통 호출 승인기, P1 수정 뒤)

아래를 그대로 붙여 넣는다.

```text
저장소: myStockApp-scanner-vm, 브랜치 claude/kiwoom-call-gate (읽기 전용 리뷰).
이번 수정 범위: cbf83f3..HEAD. 승인기 전체 범위: 99ed404..HEAD.
코드 수정, 커밋, push, 실제 키움 호출, 운영 DB·VM 접근은 하지 마세요. .env 를 읽지 마세요.

먼저 읽을 것: AGENTS.md, docs/kiwoom_call_gate.md, docs/superpowers/specs/2026-12-25-kiwoom-call-gate-design.md(2장 기준, 2.3 결과, 3장 구조),
docs/auto_stop_sell.md 의 LIVE 2단계 절. 설명을 믿지 말고 코드로 확인하세요. 문서와 코드가 다르면 코드 기준으로 차이를 적어 주세요.

배경: cbf83f3 리뷰에서 P1 3건(S01 의 동기 디스크 대기, 회수 실패 뒤 다른 프로세스의 허가 재사용, 잠금 파일 이동 시 SHADOW 동시 2건)과 C4 미충족
(seed 1024)이 나왔습니다. 파일·flock 공유를 버리고, S01 을 돌리는 앱 프로세스 하나가 루프백 UDP 포트를 점유해 승인 권한을 갖는 구조로 바꿨습니다.

반드시 답할 질문
1. P1-1: S01 tick 과 P0·P1 전송 경로에 디스크 접근, 잠금 대기, 다른 프로세스 응답 대기가 남아 있는가? (첫 호출의 gate_for, 스레드 시작,
   로그, 예외 경로 포함) 디스크 90ms 지연·정지에서 50ms 기준을 지키는가?
2. P1-2: 세대 번호(_S01.epoch), _decide 의 이중 확인, 뒤쪽 스레드의 grant_shadow 사이에 끝난 tick 의 허가가 살아나는 순서가 있는가?
   권한 프로세스의 SIGKILL·SIGSTOP·fork·재시작·포트 선점에서 SHADOW 가 막히는가? 앱이 두 개이고 S01 lease 가 오갈 때는?
3. P1-3: SHADOW 가 동시에 2건 나갈 수 있는 순서가 남아 있는가? 이전 요청의 종료를 모르는 재시작 직후를 START_HOLD_SEC 60초로 막는 것이
   충분한가? (SHADOW HTTP timeout 5초는 응답 전체 상한이 아닙니다.)
4. 알림(UDP) 유실·위조·폭주·순서 뒤바뀜이 SHADOW 를 푸는 쪽으로 작용할 수 있는가? Linux 의 수신 버퍼 크기에서 _RX_SUSPECT 64 가 충분한가?
5. C4: 화면 사용자 양보 규칙(_user_reason)이 원인을 고친 것인가, 모의의 40~80초 간격에 맞춘 것인가? 설계 2.3 의 추가 간격 모형 결과를 함께 봐
   주세요. 시뮬레이터(tests/kiwoom_gate_sim.py)의 화면 모델·서버 모형 기본값이 cbf83f3 과 같은지도 확인해 주세요.
6. 시험 이전의 타당성: 파일 내부에 묶였던 시험을 옮기면서 의도가 약해진 것이 있는가? (설계 2.4 의 대응표) 시작 시각을 늦추고 모의 시간을 늘린
   시험이 원래 확인하던 것을 여전히 확인하는가?
7. 토큰: 개장 60초 전 발급 금지와 경계를 넘긴 응답 폐기에서 세대·시도 번호·실패 기록이 어긋나는 경우가 있는가?
8. 쿨다운: 벽시계 변경, 저장 전 강제 종료, 긴 Retry-After, 파일 교체에서 짧아지는 경우가 있는가? HTTP 200 본문 표지(미검증)가 오탐일 때 S01·화면에
   영향이 있는가?
9. runner.py: 잠금 획득 뒤 모든 예외에서 잠금이 풀리고 반환값이 이전과 같은가? S01 의 가격·수량·취소·재주문·UNKNOWN 정책이 바뀌었는가?
10. KIWOOM_CALL_GATE=OFF 는 정말 승인기 이전 전송과 같은가?

실행해도 되는 명령 (소켓·자식 프로세스가 필요합니다)
python -m pytest tests/test_kiwoom_gate_p1.py tests/test_kiwoom_gate_authority.py tests/test_kiwoom_call_gate.py tests/test_kiwoom_gate_s01.py
  tests/test_kiwoom_gate_faults.py tests/test_kiwoom_gate_ops.py
python -m tests.kiwoom_gate_compare --seeds 30 --start 1000
python -m tests.kiwoom_gate_compare --seeds 30 --start 1000 --seconds 1800 [--faults]
python -m tests.kiwoom_gate_bench
cbf83f3 을 따로 꺼내 tests/test_kiwoom_gate_p1.py 만 복사해 넣으면 수정 전 실패를 볼 수 있습니다.

출력: 심각도(P0 LIVE 차단 / P1 SHADOW 활성화 차단 / P2 / P3), 파일:줄, 재현 순서, 근거, 최소 수정안. 확인하지 못한 항목은 "미확인"으로 따로
적고 통과로 쓰지 마세요. 마지막에 "승인기 OFF 로 병합", "승인기 ON + 자동매수 OFF", "SHADOW 활성화" 세 단계를 각각 판정해 주세요.
```
