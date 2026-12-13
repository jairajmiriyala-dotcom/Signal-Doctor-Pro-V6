from fastapi import APIRouter, HTTPException, Query, Depends
from uuid import uuid4
import hashlib
import json
from app.schemas import SignalFeatures, PatternRequest
from app.core.legacy_engine import evaluate_signal, candle_pattern_engine, breakout_strength_engine
from app.config import settings
from app.db.database import SessionLocal
from app.db.models import Signal, Prediction, JournalTrade, SignalEvent, SignalFeatureSnapshot, SignalOutcomeEvidence
from sqlalchemy import select
from fastapi import UploadFile, File
from pathlib import Path
import tempfile, os
from app.ml.trainer import train_csv, predict
from app.ml.outcome_resolver import derive_outcomes
from app.ml.candle_evidence_service import capture_candle_evidence
from app.core.security import current_user, admin_user
from app.core.upstox import intraday_candles, full_quotes

router = APIRouter()
@router.get("/health")
def health(): return {"status":"ok", "version":settings.app_version, "auth_required":settings.auth_required, "app_check_required":settings.app_check_required, "upstox_configured":bool(settings.upstox_access_token), "firebase_configured":bool(settings.firebase_project_id), "probability_model":"CHECK /ml/status"}
@router.post("/signals/analyze")
def analyze(payload: SignalFeatures, user=Depends(current_user)):
    result = evaluate_signal(payload.features | {"direction":payload.direction})
    result["symbol"] = payload.symbol
    result["score_semantics"] = "HEURISTIC_QUALITY_SCORE_NOT_WIN_PROBABILITY"
    return result
@router.post("/patterns/detect")
def patterns(payload: PatternRequest):
    return {"candlestick":candle_pattern_engine(payload.candles,payload.direction), "breakout":breakout_strength_engine(payload.candles,payload.direction)}
@router.post("/signals")
def create_signal(payload: dict, user=Depends(current_user)):
    required=("symbol","direction","entry","stop_loss","target1")
    if any(k not in payload for k in required): raise HTTPException(422,"Missing required signal fields")
    sid=uuid4().hex
    row=Signal(id=sid,owner_uid=user["uid"],symbol=str(payload['symbol']).upper(),direction=str(payload['direction']).upper(),entry=float(payload['entry']),stop_loss=float(payload['stop_loss']),target1=float(payload['target1']),target2=payload.get('target2'),raw_text=payload.get('raw_text'))
    with SessionLocal() as db:
        db.add(row)

        # Preserve the exact features supplied at signal creation.
        # This snapshot is not recalculated from later candles.
        features = payload.get("features", {})
        if features is None:
            features = {}
        if not isinstance(features, dict):
            raise HTTPException(422, "features must be a JSON object")

        canonical = json.dumps(features, sort_keys=True, separators=(",", ":"), default=str)
        feature_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

        db.add(SignalFeatureSnapshot(
            id=uuid4().hex,
            signal_id=sid,
            owner_uid=user["uid"],
            features=features,
            feature_hash=feature_hash,
            feature_schema_version="1.0",
            source="SIGNAL_SUBMISSION"
        ))

        db.add(SignalEvent(
            id=uuid4().hex,
            signal_id=sid,
            owner_uid=user["uid"],
            from_status=None,
            to_status="RECEIVED",
            event_type="SIGNAL_CREATED"
        ))
        db.commit()
    return {"id":sid,"status":"RECEIVED"}
@router.get("/signals")
def list_signals(limit:int=100, user=Depends(current_user)):
    with SessionLocal() as db:
        rows=db.scalars(select(Signal).where(Signal.owner_uid==user["uid"]).order_by(Signal.created_at.desc()).limit(min(max(limit,1),500))).all()
        return [{"id":r.id,"symbol":r.symbol,"direction":r.direction,"entry":r.entry,"stop_loss":r.stop_loss,"target1":r.target1,"target2":r.target2,"status":r.status,"created_at":r.created_at} for r in rows]
@router.post("/predictions/estimate")
def estimate(payload: dict, user=Depends(current_user)):
    return predict(payload.get("features", {}), str(Path(settings.model_path).parent))

@router.post("/ml/train-csv")
async def ml_train_csv(file: UploadFile = File(...), user=Depends(admin_user)):
    if not file.filename.lower().endswith(".csv"):
        raise HTTPException(415, "Upload a CSV file")
    content = await file.read()
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(413, "CSV exceeds 25 MB limit")
    fd, path = tempfile.mkstemp(suffix=".csv")
    try:
        with os.fdopen(fd, "wb") as out: out.write(content)
        try: return train_csv(path, str(Path(settings.model_path).parent))
        except Exception as exc: raise HTTPException(422, str(exc))
    finally:
        if os.path.exists(path): os.unlink(path)

@router.get("/ml/status")
def ml_status(user=Depends(current_user)):
    manifest = Path(settings.model_path).parent / "model_manifest.json"
    if not manifest.exists(): return {"status":"NOT_TRAINED","active_model":None,"probabilities_enabled":False}
    import json
    try:
        data=json.loads(manifest.read_text())
        ready=bool(data.get("approved")) and (manifest.parent / data.get("artifact", "")).exists()
        return {"status":"READY" if ready else "BLOCKED", "active_model":data.get("model_version"), "probabilities_enabled":ready, "metrics":data}
    except Exception: return {"status":"ERROR","active_model":None,"probabilities_enabled":False}
@router.get("/journal/trades")
def journal(user=Depends(current_user)):
    with SessionLocal() as db:
        rows=db.scalars(select(JournalTrade).where(JournalTrade.owner_uid==user["uid"]).order_by(JournalTrade.created_at.desc()).limit(500)).all()
        return [{"id":r.id,"signal_id":r.signal_id,"outcome":r.outcome,"entry_price":r.entry_price,"exit_price":r.exit_price,"realized_r":r.realized_r,"notes":r.notes} for r in rows]
@router.post("/journal/trades")
def add_trade(payload:dict, user=Depends(current_user)):
    with SessionLocal() as db:
        linked = db.get(Signal, str(payload.get("signal_id", "")))
        if linked is None or linked.owner_uid != user["uid"]:
            raise HTTPException(404, "Signal not found for this account")
    tid=uuid4().hex
    row=JournalTrade(id=tid,owner_uid=user["uid"],signal_id=str(payload['signal_id']),entry_price=float(payload['entry_price']),outcome=str(payload.get('outcome','OPEN')),notes=payload.get('notes'))
    with SessionLocal() as db: db.add(row); db.commit()
    return {"id":tid,"status":"saved"}


# Explicit lifecycle state machine. Terminal states cannot be reopened implicitly.
_ALLOWED_TRANSITIONS = {
    "RECEIVED": {"VALIDATED", "REJECTED", "CANCELLED"},
    "VALIDATED": {"ACTIVE", "REJECTED", "CANCELLED", "EXPIRED"},
    "ACTIVE": {"T1_HIT", "T2_HIT", "SL_HIT", "EXPIRED", "CANCELLED"},
    "T1_HIT": {"T2_HIT", "SL_HIT", "EXPIRED"},
    "T2_HIT": set(), "SL_HIT": set(), "REJECTED": set(),
    "CANCELLED": set(), "EXPIRED": set(),
}

@router.get("/signals/{signal_id}")
def get_signal(signal_id: str, user=Depends(current_user)):
    with SessionLocal() as db:
        row = db.get(Signal, signal_id)
        if row is None or row.owner_uid != user["uid"]:
            raise HTTPException(404, "Signal not found")
        return {"id":row.id,"symbol":row.symbol,"direction":row.direction,"entry":row.entry,
                "stop_loss":row.stop_loss,"target1":row.target1,"target2":row.target2,
                "status":row.status,"created_at":row.created_at}

@router.patch("/signals/{signal_id}/status")
def update_signal_status(signal_id: str, payload: dict, user=Depends(current_user)):
    new_status = str(payload.get("status", "")).upper().strip()
    if new_status not in _ALLOWED_TRANSITIONS:
        raise HTTPException(422, "Unknown lifecycle status")
    with SessionLocal() as db:
        row = db.get(Signal, signal_id)
        if row is None or row.owner_uid != user["uid"]:
            raise HTTPException(404, "Signal not found")
        allowed = _ALLOWED_TRANSITIONS.get(row.status, set())
        if new_status not in allowed:
            raise HTTPException(409, f"Invalid lifecycle transition: {row.status} -> {new_status}")
        old_status = row.status
        row.status = new_status
        new_event = SignalEvent(
            id=uuid4().hex,
            signal_id=row.id,
            owner_uid=user["uid"],
            from_status=old_status,
            to_status=new_status
        )
        db.add(new_event)
        db.flush()

        # Rebuild labels from the complete ordered lifecycle event history.
        events = db.scalars(
            select(SignalEvent)
            .where(
                SignalEvent.signal_id == row.id,
                SignalEvent.owner_uid == user["uid"]
            )
            .order_by(SignalEvent.created_at.asc(), SignalEvent.id.asc())
        ).all()

        outcome = derive_outcomes(events)
        evidence = db.scalar(
            select(SignalOutcomeEvidence).where(
                SignalOutcomeEvidence.signal_id == row.id,
                SignalOutcomeEvidence.owner_uid == user["uid"]
            )
        )

        if evidence is None:
            evidence = SignalOutcomeEvidence(
                id=uuid4().hex,
                signal_id=row.id,
                owner_uid=user["uid"],
                **outcome
            )
            db.add(evidence)
        else:
            for key, value in outcome.items():
                setattr(evidence, key, value)

        db.commit()
        return {
            "id": row.id,
            "status": row.status,
            "transition": "ACCEPTED",
            "outcome_evidence": {
                "t1_outcome": outcome["t1_outcome"],
                "t2_outcome": outcome["t2_outcome"],
                "resolution_status": outcome["resolution_status"]
            }
        }

@router.get("/signals/{signal_id}/events")
def signal_events(signal_id: str, user=Depends(current_user)):
    with SessionLocal() as db:
        row=db.get(Signal,signal_id)
        if row is None or row.owner_uid != user["uid"]:
            raise HTTPException(404,"Signal not found")
        events=db.scalars(select(SignalEvent).where(SignalEvent.signal_id==signal_id,SignalEvent.owner_uid==user["uid"]).order_by(SignalEvent.created_at.asc())).all()
        return [{"id":e.id,"from_status":e.from_status,"to_status":e.to_status,"event_type":e.event_type,"created_at":e.created_at} for e in events]

@router.post("/risk/position-size")
def position_size(payload: dict):
    try:
        capital = float(payload["capital"])
        risk_pct = float(payload.get("risk_percent", 1.0))
        entry = float(payload["entry"])
        stop = float(payload["stop_loss"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "capital, entry and stop_loss must be numeric")
    if capital <= 0 or entry <= 0 or stop <= 0 or not 0 < risk_pct <= 5:
        raise HTTPException(422, "Use positive prices/capital and risk_percent between 0 and 5")
    per_unit = abs(entry - stop)
    if per_unit <= 0:
        raise HTTPException(422, "Entry and stop-loss must differ")
    risk_amount = capital * risk_pct / 100.0
    qty = int(risk_amount // per_unit)
    return {"risk_amount":round(risk_amount,2),"risk_per_unit":round(per_unit,4),
            "quantity":qty,"notional":round(qty*entry,2),"actual_risk":round(qty*per_unit,2),
            "warning":"Position-size estimate only; account margin, fees, slippage and lot size are not included."}

@router.get('/dashboard/metrics')
def dashboard_metrics(user=Depends(current_user)):
    """Lifecycle-aware counts; ambiguous and unresolved signals are excluded from win rate."""
    with SessionLocal() as db:
        rows = db.scalars(select(Signal).where(Signal.owner_uid==user["uid"])).all()
    statuses = [str(r.status or 'RECEIVED').upper() for r in rows]
    total = len(rows)
    t1 = statuses.count('T1_HIT')
    t2 = statuses.count('T2_HIT')
    sl = statuses.count('SL_HIT')
    ambiguous = statuses.count('AMBIGUOUS')
    expired = statuses.count('EXPIRED')
    wins = t1 + t2
    resolved = wins + sl
    active = sum(s in {'ACTIVE', 'VALIDATED', 'ENTRY_TRIGGERED'} for s in statuses)
    return {
        'total_signals': total,
        'active_signals': active,
        't1_hits': t1,
        't2_hits': t2,
        'stop_losses': sl,
        'ambiguous': ambiguous,
        'expired': expired,
        'resolved': resolved,
        'wins': wins,
        'resolved_win_rate_pct': round(wins / resolved * 100, 2) if resolved else None,
        'win_rate_denominator': 'T1_HIT + T2_HIT + SL_HIT; ambiguous/unresolved excluded',
    }


@router.get("/market/candles/intraday")
def market_intraday(instrument_key: str, unit: str="minutes", interval: int=1, user=Depends(current_user)):
    return intraday_candles(instrument_key, unit, interval)

@router.get("/market/quotes")
def market_quotes(instrument_keys: str, user=Depends(current_user)):
    return full_quotes([x.strip() for x in instrument_keys.split(",") if x.strip()])

@router.get("/account/me")
def account_me(user=Depends(current_user)):
    return {"uid":user["uid"],"email":user.get("email"),"auth_mode":user["auth_mode"],"session":"ACTIVE"}


@router.get("/signals/{signal_id}/outcome-evidence")
def get_outcome_evidence(signal_id: str, user=Depends(current_user)):
    with SessionLocal() as db:
        signal = db.get(Signal, signal_id)
        if signal is None or signal.owner_uid != user["uid"]:
            raise HTTPException(404, "Signal not found")

        evidence = db.scalar(
            select(SignalOutcomeEvidence).where(
                SignalOutcomeEvidence.signal_id == signal_id,
                SignalOutcomeEvidence.owner_uid == user["uid"]
            )
        )
        if evidence is None:
            return {
                "signal_id": signal_id,
                "t1_outcome": "PENDING",
                "t2_outcome": "PENDING",
                "resolution_status": "UNRESOLVED",
                "resolved_at": None,
                "evidence_event_ids": []
            }

        return {
            "signal_id": evidence.signal_id,
            "t1_outcome": evidence.t1_outcome,
            "t2_outcome": evidence.t2_outcome,
            "resolution_status": evidence.resolution_status,
            "resolved_at": evidence.resolved_at,
            "evidence_event_ids": evidence.evidence_event_ids
        }
@router.post("/signals/{signal_id}/candle-evidence")
def submit_candle_evidence(
    signal_id: str,
    payload: dict,
    user=Depends(current_user),
):
    required = (
        "instrument_key",
        "candle_interval",
        "candles",
        "coverage_start",
        "coverage_end",
    )

    if any(key not in payload for key in required):
        raise HTTPException(422, "Missing candle evidence fields")

    with SessionLocal() as db:
        signal = db.execute(
            select(Signal).where(
                Signal.id == signal_id,
                Signal.owner_uid == user["uid"],
            )
        ).scalar_one_or_none()

        if signal is None:
            raise HTTPException(404, "Signal not found")

        try:
            result = capture_candle_evidence(
                db=db,
                signal=signal,
                instrument_key=payload["instrument_key"],
                candle_interval=payload["candle_interval"],
                candles=payload["candles"],
                coverage_start=payload["coverage_start"],
                coverage_end=payload["coverage_end"],
                provider="VALIDATED_IMPORT",
            )
            db.commit()
            return result

        except ValueError as exc:
            db.rollback()
            raise HTTPException(422, str(exc))

        except Exception:
            db.rollback()
            raise HTTPException(500, "Candle evidence persistence failed")


@router.post("/signals/{signal_id}/candle-evidence/upstox")
def submit_upstox_candle_evidence(
    signal_id: str,
    instrument_key: str,
    unit: str = "minutes",
    interval: int = 1,
    user=Depends(current_user),
):
    from datetime import datetime

    with SessionLocal() as db:
        signal = db.execute(
            select(Signal).where(
                Signal.id == signal_id,
                Signal.owner_uid == user["uid"],
            )
        ).scalar_one_or_none()

        if signal is None:
            raise HTTPException(404, "Signal not found")

        # Fetch directly from the configured backend Upstox client.
        market_data = intraday_candles(instrument_key, unit, interval)
        candles = market_data.get("candles", [])

        if not candles:
            raise HTTPException(409, "Upstox returned no candles")

        try:
            timestamps = [
                datetime.fromisoformat(
                    candle["timestamp"].replace("Z", "+00:00")
                )
                for candle in candles
            ]

            coverage_start = min(timestamps).isoformat()
            coverage_end = max(timestamps).isoformat()

            result = capture_candle_evidence(
                db=db,
                signal=signal,
                instrument_key=instrument_key,
                candle_interval=f"{interval}{unit}",
                candles=candles,
                coverage_start=coverage_start,
                coverage_end=coverage_end,
                provider="UPSTOX",
            )

            db.commit()

            result["provider"] = "UPSTOX_V3"
            result["coverage_start"] = coverage_start
            result["coverage_end"] = coverage_end
            return result

        except ValueError as exc:
            db.rollback()
            raise HTTPException(422, str(exc))

        except Exception:
            db.rollback()
            raise HTTPException(500, "Upstox candle evidence persistence failed")
