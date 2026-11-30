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
    assert "`carry_over_count`를 올리지 않으므로" in text
    assert "LIVE_ORDERABLE_CASH_UNKNOWN" in text and "`fc_ord_alowa`" in text
    for kind in ("SIGNAL_DAY_MISSED", "NO_SIGNAL_SCAN", "READ_BLOCKED", "보고 누락"):
        assert kind in text, kind


def test_doc_s01_compat_and_activation_prerequisites():
    text = DOC.read_text(encoding="utf-8")
    assert "### 최신 S01(PR #15, main 71a14a3) 호환과 API 경합" in text
    for needle in ("_budget_cause", "auto_buy_us_tick", "stale_gen", "not_sent", "AuthRecovery",
                   "SHADOW 단독 호출 제한 준수 ≠ 전체 시스템 API 안정성", "SHADOW 활성화 선행 조건",
                   "공통 호출 관리 없음", "발급 잠금 경합", "S01 우선권 미보장"):
        assert needle in text, needle


def test_doc_codex_157ffad_fixes():
    text = DOC.read_text(encoding="utf-8")
    for needle in ("### Lease fencing (Codex P1-1", "fencing token", "CLOSE_FAILED", "CLOSE_HOLD", "STALE_SELL_ORDER",
                   "max(쓰기 시각, 시세 수신 시각)", "api_budget", "08:59:59", "require_state", "리다이렉트",
                   "`sent`", "AuthFailed", "AUTH_RECOVERED", "foreign_key_check", "O_NOFOLLOW", "최소 한 번 전송",
                   "2026-11-30-kiwoom-api-priority-design.md"):
        assert needle in text, needle
