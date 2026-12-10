"""Deterministic checks for the shared relative-timing guard."""

import pytest

from tests import _timing


@pytest.mark.parametrize(
    ("rounds", "max_ratio", "expected", "expected_rounds"),
    [
        ([(8.0, 1.0), (6.0, 2.0), (1.0, 1.0)], None, 3.0, 2),
        ([(8.0, 2.0), (7.0, 1.0), (10.0, 2.0)], None, 4.0, _timing._ROUNDS),
        ([(2.0, 1.0), (1.0, 1.0)], None, 2.0, 1),
        ([(2.5, 1.0), (1.5, 1.0)], 2.0, 1.5, 2),
    ],
    ids=["retry-and-stop", "all-fail", "first-passes", "custom-limit"],
)
def test_time_ratio_rounds(
    monkeypatch: pytest.MonkeyPatch,
    rounds: list[tuple[float, float]],
    max_ratio: float | None,
    expected: float,
    expected_rounds: int,
) -> None:
    samples = iter(
        value for pair in rounds for _ in range(_timing._REPEATS) for value in pair
    )
    calls = 0

    def fake_seconds(_fn: object) -> float:
        nonlocal calls
        calls += 1
        return next(samples)

    monkeypatch.setattr(_timing, "_seconds", fake_seconds)
    kwargs = {} if max_ratio is None else {"max_ratio": max_ratio}
    assert _timing.time_ratio(lambda: None, lambda: None, **kwargs) == expected
    assert calls == expected_rounds * _timing._REPEATS * 2
