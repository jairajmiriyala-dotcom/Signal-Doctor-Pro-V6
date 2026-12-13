import hashlib
import json
from uuid import uuid4
from datetime import datetime, timezone

from sqlalchemy import select

from app.db.models import SignalCandleEvidence
from app.ml.candle_outcome_resolver import (
    parse_candle_time,
    validate_outcome_candles,
    resolve_candle_outcomes,
)

RESOLVER_VERSION = "1.0.1"


def capture_candle_evidence(
    db, signal, instrument_key, candle_interval,
    candles, coverage_start, coverage_end,
    provider="VALIDATED_IMPORT",
):
    if not isinstance(candles, list) or not candles:
        raise ValueError("Non-empty candle list required")

    if not instrument_key or not candle_interval:
        raise ValueError("Instrument key and interval required")

    provider = str(provider).upper().strip()
    if provider not in {"UPSTOX", "VALIDATED_IMPORT"}:
        raise ValueError("Unsupported provider")

    signal_time = signal.created_at
    if signal_time.tzinfo is None:
        signal_time = signal_time.replace(tzinfo=timezone.utc)

    start = parse_candle_time(coverage_start)
    end = parse_candle_time(coverage_end)

    if end < start:
        raise ValueError("Invalid coverage period")

    checked = validate_outcome_candles(candles, signal_time)

    for candle in checked["candles"]:
        ts = candle["timestamp"]
        if ts < start or ts > end:
            raise ValueError("Candle outside declared coverage")

    stored = json.loads(json.dumps(candles, sort_keys=True, default=str))

    canonical = json.dumps({
        "signal_id": signal.id,
        "owner_uid": signal.owner_uid,
        "instrument_key": str(instrument_key),
        "provider": provider,
        "interval": str(candle_interval),
        "coverage_start": start.isoformat(),
        "coverage_end": end.isoformat(),
        "candles": stored,
    }, sort_keys=True, separators=(",", ":"))

    evidence_hash = hashlib.sha256(canonical.encode()).hexdigest()

    existing = db.execute(
        select(SignalCandleEvidence).where(
            SignalCandleEvidence.signal_id == signal.id,
            SignalCandleEvidence.candle_hash == evidence_hash,
        )
    ).scalar_one_or_none()

    if existing:
        raise ValueError("Duplicate candle evidence")

    outcome = resolve_candle_outcomes(
        direction=signal.direction,
        entry=signal.entry,
        stop_loss=signal.stop_loss,
        target1=signal.target1,
        target2=signal.target2,
        candles=candles,
        signal_time=signal_time,
    )

    status = outcome["resolution_status"]

    row = SignalCandleEvidence(
        id=uuid4().hex,
        signal_id=signal.id,
        owner_uid=signal.owner_uid,
        instrument_key=str(instrument_key),
        provider=provider,
        candle_interval=str(candle_interval),
        coverage_start=start,
        coverage_end=end,
        candle_count=checked["accepted_count"],
        candles=stored,
        candle_hash=evidence_hash,
        validation_status=checked["status"],
        validation_issues=checked["issues"],
        t1_outcome=outcome["t1_outcome"],
        t2_outcome=outcome["t2_outcome"],
        resolution_status=status,
        resolver_version=RESOLVER_VERSION,
        resolved_at=(
            datetime.now(timezone.utc)
            if status == "RESOLVED" else None
        ),
    )

    db.add(row)
    db.flush()

    return {
        "evidence_id": row.id,
        "signal_id": row.signal_id,
        "validation_status": row.validation_status,
        "resolution_status": row.resolution_status,
        "t1_outcome": row.t1_outcome,
        "t2_outcome": row.t2_outcome,
        "candle_count": row.candle_count,
        "candle_hash": row.candle_hash,
        "resolver_version": row.resolver_version,
        "probability_claim": False,
    }
