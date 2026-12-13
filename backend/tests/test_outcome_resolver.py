from datetime import datetime, timezone
from types import SimpleNamespace

from app.ml.outcome_resolver import derive_outcomes


def events(*statuses):
    now = datetime.now(timezone.utc)
    return [
        SimpleNamespace(
            id=str(i),
            to_status=status,
            created_at=now
        )
        for i, status in enumerate(statuses)
    ]


def test_t1_then_sl_is_t1_success_and_t2_failure():
    result = derive_outcomes(events("RECEIVED", "VALIDATED", "ACTIVE", "T1_HIT", "SL_HIT"))
    assert result["t1_outcome"] == "HIT"
    assert result["t2_outcome"] == "MISS"
    assert result["resolution_status"] == "RESOLVED"


def test_t1_then_t2_is_both_success():
    result = derive_outcomes(events("RECEIVED", "VALIDATED", "ACTIVE", "T1_HIT", "T2_HIT"))
    assert result["t1_outcome"] == "HIT"
    assert result["t2_outcome"] == "HIT"
    assert result["resolution_status"] == "RESOLVED"


def test_sl_before_t1_is_both_failure():
    result = derive_outcomes(events("RECEIVED", "VALIDATED", "ACTIVE", "SL_HIT"))
    assert result["t1_outcome"] == "MISS"
    assert result["t2_outcome"] == "MISS"
    assert result["resolution_status"] == "RESOLVED"


def test_expiry_before_targets_is_censored():
    result = derive_outcomes(events("RECEIVED", "VALIDATED", "ACTIVE", "EXPIRED"))
    assert result["t1_outcome"] == "CENSORED"
    assert result["t2_outcome"] == "CENSORED"
    assert result["resolution_status"] == "CENSORED"


def test_t1_then_expiry_keeps_t1_success():
    result = derive_outcomes(events("RECEIVED", "VALIDATED", "ACTIVE", "T1_HIT", "EXPIRED"))
    assert result["t1_outcome"] == "HIT"
    assert result["t2_outcome"] == "CENSORED"
    assert result["resolution_status"] == "CENSORED"


def test_unresolved_signal_stays_pending():
    result = derive_outcomes(events("RECEIVED", "VALIDATED", "ACTIVE"))
    assert result["t1_outcome"] == "PENDING"
    assert result["t2_outcome"] == "PENDING"
    assert result["resolution_status"] == "UNRESOLVED"
