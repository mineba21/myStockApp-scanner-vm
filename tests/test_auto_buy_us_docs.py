"""운영 문서가 최종 리뷰 수정 동작과 맞는지 (상태 머신·NEEDS_REVIEW 절차·LIVE 선행 조건)."""
from pathlib import Path

DOC = Path(__file__).resolve().parent.parent / "docs" / "auto_buy_us_shadow.md"


def test_doc_state_machine_matches_blocked_reasons():
    text = DOC.read_text(encoding="utf-8")
    for reason in ("BLOCKED(ERROR_HOLD)", "BLOCKED(KILLED)", "BLOCKED(INSUFFICIENT_CASH)",
                   "NOT_STARTED(NO_VALID_QUOTE_30M)", "AFTER_CLOSE"):
        assert reason in text, reason
    assert "체결 시 가상 현금이 모자라면" not in text          # 옛 설명 제거


def test_doc_needs_review_procedure_and_live_prerequisites():
    text = DOC.read_text(encoding="utf-8")
    assert "### NEEDS_REVIEW 운영 절차" in text
    assert "자동 해소는 없다" in text and "자동으로 청산하지 않는다" in text
    assert "트랜잭션 **안에서**" in text and "LIVE Executor를 만들기 전에" in text
    assert "LIVE_ORDERABLE_CASH_UNKNOWN" in text and "`fc_ord_alowa`" in text
    for kind in ("SIGNAL_DAY_MISSED", "NO_SIGNAL_SCAN", "READ_BLOCKED", "누락 거래일"):
        assert kind in text, kind


def test_doc_s01_compat_and_activation_prerequisites():
    text = DOC.read_text(encoding="utf-8")
    assert "### 최신 S01(PR #15, main 71a14a3) 호환과 API 경합" in text
    for needle in ("_budget_cause", "auto_buy_us_tick", "stale_gen", "not_sent", "AuthRecovery",
                   "SHADOW 단독 호출 제한 준수 ≠ 전체 시스템 API 안정성", "SHADOW 활성화 선행 조건",
                   "공통 호출 관리 없음", "발급 잠금 경합", "S01 우선권 미보장"):
        assert needle in text, needle


def test_doc_simplified_structure():
    text = DOC.read_text(encoding="utf-8")
    for needle in ("CANCEL_REQUESTED", "UNKNOWN", "CHASE_7PCT", "WINDOW_END", "STOP_EXIT", "STOP_LATE_FILL",
                   "106.99", "10:30", "flock", "recovery_hold", "api_cooldown_until", "api_phase", "60초",
                   "abu0002", "OPEN_SELL_ORDERS", "INCOMPATIBLE_POSITION_EXITING", "OPEN_BUY_WORKING",
                   "CLOSE_INCOMPLETE", "지연 생성", "최소 한 번 전송", "S01 우선권 미보장",
                   "2026-11-30-kiwoom-api-priority-design.md", "foreign_key_check", "O_NOFOLLOW",
                   "max(쓰기 시각, 시세 수신 시각)", "08:59:59", "리다이렉트", "`sent`", "AuthFailed", "AUTH_RECOVERED"):
        assert needle in text, needle
    for gone in ("Lease fencing", "fencing token", "CLOSE_HOLD", "STALE_SELL_ORDER", "api_budget", "notify_inflight"):
        assert gone not in text, gone
    # recovery_hold 해제 절차와 두 보류의 구분
    assert "DELETE FROM abu_runtime WHERE key='recovery_hold'" in text
    assert "OPEN_PRIOR_BUY" in text and "RECOVERY_HOLD" in text and "LOCK_REFUSED" in text
    from trading.auto_buy_us.report import STOP_ASSUMPTION
    assert STOP_ASSUMPTION in text


def test_doc_rev4_preopen_no_reprice_and_report_policy():
    """rev4: 장전 검사·검증 토큰·재주문 0회·누락일/손절 감시 공백 표시가 문서에 있다."""
    text = DOC.read_text(encoding="utf-8")
    for needle in ("CHASE_7PCT_PREOPEN", "PREOPEN_UNVERIFIED", "AUTO_BUY_US_RT_VERIFIED_CONTRACTS",
                   "USA20101_PREOPEN", "USA20101_HIGH_SCOPE", "09:25", "max_replaces_per_session",
                   "손절 감시 공백", "누락 거래일", "REPLACE_LIMIT", "프리마켓 고점 미확인",
                   "SHADOW 활성화 조건"):
        assert needle in text, needle
    # 재주문 기본 3회·누락일 복원 설명은 제거됐다
    assert "REPLACE`, 최대 3회" not in text
    assert "빠진 날을 원장에서 차례로 만든다" not in text
