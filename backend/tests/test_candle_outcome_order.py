import pytest

from app.ml.candle_outcome_resolver import resolve_candle_outcomes

SIGNAL_TIME = "2026-12-12T09:15:00+05:30"


def candle(minute, high, low, open_price=100, close=100):
    return {
        "timestamp": f"2026-12-12T09:{minute:02d}:00+05:30",
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
    }


def resolve(direction, candles, target2=120):
    if direction == "LONG":
        return resolve_candle_outcomes(
            direction, 100, 95, 110, target2, candles, SIGNAL_TIME
        )
    return resolve_candle_outcomes(
        direction, 100, 105, 90, 80 if target2 else None,
        candles, SIGNAL_TIME
    )


def test_long_t1_then_sl():
    result = resolve("LONG", [
        candle(16, 111, 99),
        candle(17, 101, 94),
    ])
    assert result["t1_outcome"] == "HIT"
    assert result["t2_outcome"] == "MISS"


def test_long_sl_before_t1():
    result = resolve("LONG", [candle(16, 105, 94)])
    assert result["t1_outcome"] == "MISS"
    assert result["t2_outcome"] == "MISS"


def test_long_same_candle_t1_and_sl():
    result = resolve("LONG", [candle(16, 111, 94)])
    assert result["t1_outcome"] == "AMBIGUOUS"


def test_long_t1_then_t2():
    result = resolve("LONG", [
        candle(16, 111, 99),
        candle(17, 121, 109, open_price=110, close=120),
    ])
    assert result["t1_outcome"] == "HIT"
    assert result["t2_outcome"] == "HIT"


def test_short_t1_hit():
    result = resolve("SHORT", [candle(16, 101, 89)])
    assert result["t1_outcome"] == "HIT"


def test_no_target_or_stop_is_pending():
    result = resolve("LONG", [candle(16, 105, 99)])
    assert result["t1_outcome"] == "PENDING"
    assert result["t2_outcome"] == "PENDING"
