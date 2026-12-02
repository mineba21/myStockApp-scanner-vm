"""S01 API 우선권 설계 비교 모의 검증 (docs/superpowers/specs/2026-11-30-kiwoom-api-priority-design.md).

실제 키움 호출 없음. 숫자는 모의 매개변수일 뿐 키움 실측이 아니다. 목적은 '구조적으로 보장 가능한가'의 판정이다.
"""
from tests.api_priority_sim import simulate

LIMIT = 5      # 사용자 제공 키움 미국 조회 한도(초당 5회) — App Key 단위 산정 방식은 미검증


def test_current_structure_can_expose_s01_to_rate_limit():
    """지금 구조: SHADOW 가 자체 1/s 를 지켜도 S01 연속 조회와 겹치면 1초 창 6건 → S01 429 노출."""
    res = simulate("none")
    assert res.max_window(clients={"SHADOW"}) <= 1           # SHADOW 단독 제한은 지켜진다
    assert res.max_window() > LIMIT                           # 그래도 App Key 전체는 넘는다
    assert res.s01_exposed(LIMIT) > 0


def test_option_a_reduces_but_cannot_prove_priority():
    """A(SHADOW 가 S01 진행 중 보류): 겹침은 줄지만, SHADOW 를 보낸 직후 S01 tick 이 시작되는 경계에서 여전히 넘는다."""
    none, a = simulate("none"), simulate("A")
    assert a.s01_exposed(LIMIT) < none.s01_exposed(LIMIT)
    assert a.max_window() > LIMIT                             # 경계 경쟁: 입증 불가
    assert a.s01_exposed(LIMIT) > 0


def test_option_a_without_boundary_race_is_clean_only_by_luck():
    """경계가 겹치지 않는 위상에서는 깨끗하다 — 위상(운)에 기대는 것이지 보장이 아니다."""
    lucky = simulate("A", shadow_offset=5.0)
    assert lucky.max_window() <= LIMIT


def test_option_b_bounds_total_and_gives_s01_priority():
    """B(공통 승인기, S01 포함): 모든 창이 용량 이하, S01 대기 중에는 SHADOW 전송 0."""
    res = simulate("B", capacity=4, reserve=1)
    assert res.max_window() <= 4
    assert res.s01_exposed(LIMIT) == 0
    s01 = [t for t, c in res.sends if c == "S01"]
    shadow = [t for t, c in res.sends if c == "SHADOW"]
    assert len(s01) == 8 * 4                                  # S01 요청은 모두 나갔다 (120초 = tick 4회)
    for t in shadow:                                          # SHADOW 는 S01 tick 이 끝난 뒤의 여유만 쓴다
        assert not any(abs(t - u) < 1e-9 for u in s01)


def test_option_b_any_phase_holds():
    for offset in (-0.05, 0.0, 0.3, 5.0, 29.9):
        res = simulate("B", shadow_offset=offset)
        assert res.max_window() <= 4 and res.s01_exposed(LIMIT) == 0, offset
