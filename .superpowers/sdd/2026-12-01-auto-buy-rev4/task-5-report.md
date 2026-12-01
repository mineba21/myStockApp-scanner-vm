# Task 5 보고

## 구현
- engine `_catch_up_reports`: 직전 마감 세션 하나만 생성(last_report_day >= L이면 무작업), 다음 세션 개장 뒤면 late. 누락일 루프 삭제.
- report: `누락 거래일: a, b (N일)` 표시(누락일 daily_perf 행 없음), `trades`에서 열린 BUY(PLANNED/WORKING/CANCEL_REQUESTED/UNKNOWN) 사이클은 closed=False(현금·실현손익·MDD 불변),
  `stop_watch_gaps(db, day, strategy=None)` 추가, 보고서 `손절 감시 공백: N건 [종목]`, 공백 전략은 `일 평가` 줄에 `데이터 부족: 성과 확정 불가`, close_day 상태 INCOMPLETE.
- I1: `장전 검사 한계` 절에 `프리마켓 고점 미확인(1회 관측)` 상시, `정규장 고가 미검증`(HIGH_SCOPE 토큰 없을 때; `high_verified` 인자 또는 Settings.from_env). 사이클 요약에 `장전 7% 종료`·`장전 미확인` 추가, `7% 종료`는 CHASE_7PCT+CHASE_7PCT_PREOPEN. PREOPEN 행은 시세 통계·감시 공백·_window_gap에서 제외.
- M2: `_note_error` WARN 수준은 log.warning(예외 스택 없음). M3: `ledger.start_buy(..., high=)`로 검증 고가를 전이 evidence에 기록. M1: `test_429_skips_rest_of_tick` 시각 필터 복원.

## 테스트 변경 (사유/대체)
- 삭제 `test_reports_regenerated_for_missed_days_without_duplicates` -> `test_missed_days_listed_not_regenerated`, `test_late_single_report_when_next_session_open`, report의 `test_missed_days_listed_in_report`.
- 변경 `test_report_failure_does_not_block_and_retries`(복원 전제 제거: 수요일 보고 실패/재시도, 화요일 복원 없음).
- 변경 `test_needs_review_positions_are_priced_but_never_acted_on` 마지막 단언: 그날 시세 1건뿐이라 새 규칙상 감시 공백 -> INCOMPLETE(미평가 0 유지 확인).
- 변경 `보고 누락` 문자열 -> `누락 거래일` (test_auto_buy_us_report, test_auto_buy_us_docs, docs/auto_buy_us_shadow.md).
- 신규 report: open_buy_cycle_not_counted_closed, stop_watch_gap_reported, ..._closed_lot_interval_ends_at_close, no_gap_no_flag, preopen_quote_does_not_fill_gap_or_stats, preopen_limitation_lines, cycle_summary_counts_preopen_chase_and_unverified. preopen: high evidence(M3), caplog(M2).

## 검증
RED(8 report + 3 engine 실패 확인) -> GREEN. `pytest tests/ -k auto_buy_us`: 503 passed.
