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
