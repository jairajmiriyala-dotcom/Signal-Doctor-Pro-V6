import pytest

from app.ml.candle_outcome_resolver import (
    parse_candle_time,
    validate_signal_levels,
    validate_outcome_candles,
)


def test_naive_timestamp_rejected():
    with pytest.raises(ValueError):
        parse_candle_time("2026-12-12T09:15:00")


def test_long_levels_valid():
    result = validate_signal_levels("LONG", 100, 95, 110, 120)
    assert result["direction"] == "LONG"


def test_short_levels_valid():
    result = validate_signal_levels("SHORT", 100, 105, 90, 80)
    assert result["direction"] == "SHORT"


def test_invalid_long_levels_rejected():
    with pytest.raises(ValueError):
        validate_signal_levels("LONG", 100, 105, 110)


def test_pre_signal_candle_rejected():
    result = validate_outcome_candles(
        [{
            "timestamp": "2026-12-12T09:14:00+05:30",
            "open": 100,
            "high": 102,
            "low": 99,
            "close": 101,
        }],
        "2026-12-12T09:15:00+05:30",
    )
    assert result["accepted_count"] == 0
    assert result["rejected_count"] == 1
