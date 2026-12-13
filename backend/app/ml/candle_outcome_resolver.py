"""Independent candle-backed signal outcome verification."""

from datetime import datetime, timezone
import math


def parse_candle_time(value):
    """Parse a timezone-aware timestamp and normalize it to UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

    if dt.tzinfo is None:
        raise ValueError("Timezone-aware timestamp required")

    return dt.astimezone(timezone.utc)


def validate_signal_levels(direction, entry, stop_loss, target1, target2=None):
    direction = str(direction).upper()
    entry = float(entry)
    stop = float(stop_loss)
    t1 = float(target1)
    t2 = float(target2) if target2 is not None else None

    if direction not in {"LONG", "SHORT"}:
        raise ValueError("Direction must be LONG or SHORT")

    if any(
        not (math.isfinite(price) and price > 0)
        for price in (entry, stop, t1)
    ):
        raise ValueError("Prices must be finite and positive")

    if direction == "LONG":
        if not stop < entry < t1:
            raise ValueError("Invalid LONG price ordering")
        if t2 is not None and not t2 > t1:
            raise ValueError("LONG target2 must exceed target1")
    else:
        if not t1 < entry < stop:
            raise ValueError("Invalid SHORT price ordering")
        if t2 is not None and not t2 < t1:
            raise ValueError("SHORT target2 must be below target1")

    if t2 is not None and not (t2 > 0 and t2 < float("inf")):
        raise ValueError("Target2 must be finite and positive")

    return {
        "direction": direction,
        "entry": entry,
        "stop_loss": stop,
        "target1": t1,
        "target2": t2,
    }

def validate_outcome_candles(candles, signal_time):
    start = parse_candle_time(signal_time)
    accepted = []
    rejected = []
    seen = set()

    for index, candle in enumerate(candles or []):
        try:
            ts = parse_candle_time(candle["timestamp"])
            o = float(candle["open"])
            h = float(candle["high"])
            low = float(candle["low"])
            close = float(candle["close"])

            values = (o, h, low, close)
            if not all(math.isfinite(value) and value > 0 for value in values):
                raise ValueError("Invalid OHLC values")

            if h < max(o, low, close):
                raise ValueError("Invalid high")

            if low > min(o, h, close):
                raise ValueError("Invalid low")

            if ts <= start:
                raise ValueError("Pre-signal or signal-time candle")

            if ts in seen:
                raise ValueError("Duplicate timestamp")

            seen.add(ts)
            accepted.append({
                "timestamp": ts,
                "open": o,
                "high": h,
                "low": low,
                "close": close,
            })

        except Exception as exc:
            rejected.append({
                "index": index,
                "issue": str(exc),
            })

    accepted.sort(key=lambda item: item["timestamp"])

    return {
        "status": (
            "VALID" if accepted and not rejected
            else "PARTIAL" if accepted
            else "INVALID"
        ),
        "candles": accepted,
        "accepted_count": len(accepted),
        "rejected_count": len(rejected),
        "issues": rejected[:100],
    }


def resolve_candle_outcomes(
    direction,
    entry,
    stop_loss,
    target1,
    target2,
    candles,
    signal_time,
):
    levels = validate_signal_levels(
        direction, entry, stop_loss, target1, target2
    )
    checked = validate_outcome_candles(candles, signal_time)

    if checked["status"] != "VALID":
        return {
            "resolution_status": "DATA_INCOMPLETE",
            "t1_outcome": "UNRESOLVED",
            "t2_outcome": (
                "NOT_CONFIGURED" if levels["target2"] is None
                else "UNRESOLVED"
            ),
            "accepted_candles": checked["accepted_count"],
            "rejected_candles": checked["rejected_count"],
            "probability_claim": False,
        }

    direction = levels["direction"]
    stop = levels["stop_loss"]
    t1 = levels["target1"]
    t2 = levels["target2"]

    t1_result = "PENDING"
    t2_result = "NOT_CONFIGURED" if t2 is None else "PENDING"
    t1_time = None
    t2_time = None
    stop_time = None

    for candle in checked["candles"]:
        high = candle["high"]
        low = candle["low"]
        timestamp = candle["timestamp"]

        if direction == "LONG":
            stop_hit = low <= stop
            t1_hit = high >= t1
            t2_hit = t2 is not None and high >= t2
        else:
            stop_hit = high >= stop
            t1_hit = low <= t1
            t2_hit = t2 is not None and low <= t2

        if t1_result == "PENDING":
            if stop_hit and (t1_hit or t2_hit):
                t1_result = "AMBIGUOUS"
                t1_time = timestamp
                if t2 is not None and t2_result == "PENDING" and t2_hit:
                    t2_result = "AMBIGUOUS"
                    t2_time = timestamp
                stop_time = timestamp
                break

            if stop_hit:
                t1_result = "MISS"
                t1_time = timestamp
                if t2 is not None:
                    t2_result = "MISS"
                    t2_time = timestamp
                stop_time = timestamp
                break

            if t1_hit or t2_hit:
                t1_result = "HIT"
                t1_time = timestamp

        if t2 is not None and t2_result == "PENDING":
            if stop_hit and t2_hit:
                t2_result = "AMBIGUOUS"
                t2_time = timestamp
                stop_time = timestamp
                break

            if stop_hit:
                t2_result = "MISS"
                t2_time = timestamp
                stop_time = timestamp
                break

            if t2_hit:
                t2_result = "HIT"
                t2_time = timestamp

    if "AMBIGUOUS" in {t1_result, t2_result}:
        resolution_status = "AMBIGUOUS"
    elif (
        t1_result in {"HIT", "MISS"}
        and (
            t2_result == "NOT_CONFIGURED"
            or t2_result in {"HIT", "MISS"}
        )
    ):
        resolution_status = "RESOLVED"
    else:
        resolution_status = "PENDING"

    return {
        "source": "UPSTOX_OR_VALIDATED_OHLC_CANDLES",
        "resolution_status": resolution_status,
        "t1_outcome": t1_result,
        "t2_outcome": t2_result,
        "t1_timestamp": t1_time.isoformat() if t1_time else None,
        "t2_timestamp": t2_time.isoformat() if t2_time else None,
        "stop_timestamp": stop_time.isoformat() if stop_time else None,
        "accepted_candles": checked["accepted_count"],
        "rejected_candles": checked["rejected_count"],
        "probability_claim": False,
    }
