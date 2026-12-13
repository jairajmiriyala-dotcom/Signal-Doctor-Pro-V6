import os
os.environ.setdefault("AUTH_REQUIRED", "false")
from app.core.legacy_engine import evaluate_signal, candle_pattern_engine
def test_invalid_price_is_no_trade():
    r=evaluate_signal({"price":0})
    assert r["action"]=="NO TRADE" and r["score_is_probability"] is False
def test_missing_evidence_is_ungraded():
    r=evaluate_signal({"price":100,"direction":"LONG"})
    assert r["grade"]=="UNGRADED"
def test_pattern_requires_candles():
    assert candle_pattern_engine([],"LONG")["status"]=="INSUFFICIENT_CANDLES"

def test_position_size_core_math():
    from fastapi.testclient import TestClient
    from app.main import app
    c=TestClient(app)
    r=c.post('/api/v1/risk/position-size',json={'capital':100000,'risk_percent':1,'entry':100,'stop_loss':95})
    assert r.status_code==200
    assert r.json()['risk_amount']==1000
    assert r.json()['quantity']==200

def test_dashboard_metrics_endpoint():
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    r = c.get('/api/v1/dashboard/metrics')
    assert r.status_code == 200
    body = r.json()
    assert {'total_signals','active_signals','t1_hits','t2_hits','stop_losses','resolved_win_rate_pct'} <= body.keys()

def test_ml_trainer_rejects_missing_required_columns(tmp_path):
    import pandas as pd
    from app.ml.trainer import train_csv
    p=tmp_path/'bad.csv'; pd.DataFrame({'price':[1,2]}).to_csv(p,index=False)
    try:
        train_csv(str(p),str(tmp_path/'models'))
        assert False, 'expected ValueError'
    except ValueError as e:
        assert 'signal_time and outcome' in str(e)

def test_firebase_session_gate_rejects_missing_token(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.config import settings
    monkeypatch.setattr(settings, "auth_required", True)
    try:
        response = TestClient(app).get('/api/v1/account/me')
        assert response.status_code == 401
    finally:
        monkeypatch.setattr(settings, "auth_required", False)

def test_paper_wallet_order_and_close_flow():
    from fastapi.testclient import TestClient
    from app.main import app
    import uuid
    c=TestClient(app)
    symbol='TESTPAPER'+uuid.uuid4().hex[:6].upper()
    client_id='paper-'+uuid.uuid4().hex
    w=c.get('/api/v1/paper/wallet')
    assert w.status_code==200 and w.json()['initial_balance']==100000.0
    order=c.post('/api/v1/paper/orders',json={'symbol':symbol,'direction':'LONG','quantity':2,'reference_price':100,'client_order_id':client_id})
    assert order.status_code==200, order.text
    assert order.json()['status']=='FILLED'
    pos=c.get('/api/v1/paper/positions')
    p=next(x for x in pos.json() if x['symbol']==symbol)
    close=c.post(f"/api/v1/paper/positions/{p['id']}/close",json={'reference_price':110})
    assert close.status_code==200, close.text
    assert close.json()['status']=='CLOSED'
    assert close.json()['net_pnl']>0
    ledger=c.get('/api/v1/paper/ledger')
    assert ledger.status_code==200 and len(ledger.json())>=3

def test_signal_event_history_created():
    from fastapi.testclient import TestClient
    from app.main import app
    c=TestClient(app)
    r=c.post('/api/v1/signals',json={'symbol':'EVENTTEST','direction':'LONG','entry':100,'stop_loss':95,'target1':110})
    assert r.status_code==200
    events=c.get(f"/api/v1/signals/{r.json()['id']}/events")
    assert events.status_code==200 and events.json()[0]['to_status']=='RECEIVED'

def test_profit_zone_rules_are_not_probability():
    from app.core.intelligence_engines import profit_zones
    r=profit_zones('LONG',100,95,110,120)
    assert r['reward_risk_t1']==2.0
    assert r['probability_claim'] is False

def test_paper_mark_to_market_updates_unrealized_pnl():
    from fastapi.testclient import TestClient
    from app.main import app
    import uuid
    c=TestClient(app); symbol='MARK'+uuid.uuid4().hex[:6].upper()
    order=c.post('/api/v1/paper/orders',json={'symbol':symbol,'direction':'LONG','quantity':1,'reference_price':100,'client_order_id':uuid.uuid4().hex})
    assert order.status_code==200
    mark=c.post('/api/v1/paper/mark',json={'symbol':symbol,'price':110})
    assert mark.status_code==200 and mark.json()['updated_positions']==1
    positions=c.get('/api/v1/paper/positions').json()
    pos=next(p for p in positions if p['symbol']==symbol)
    assert pos['unrealized_pnl']>0

def test_evidence_validator_rejects_invalid_ohlc():
    from app.core.intelligence_engines import validate_candles
    r=validate_candles([{'timestamp':'2026-01-01T09:15:00+05:30','open':100,'high':90,'low':95,'close':98}])
    assert r['status']=='INVALID' and r['rejected_count']==1

def test_chatgpt_ai_status_is_explicit_when_unconfigured():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.config import settings
    old=settings.openai_api_key
    settings.openai_api_key=''
    try:
        r=TestClient(app).get('/api/v1/ai/status')
        assert r.status_code==200
        assert r.json()['configured'] is False
        assert r.json()['can_execute_orders'] is False
    finally:
        settings.openai_api_key=old
def test_candle_evidence_api_persists_without_lifecycle_change():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.db.database import SessionLocal
    from app.db.models import Signal, SignalCandleEvidence
    from sqlalchemy import select
    from datetime import datetime, timezone, timedelta

    client = TestClient(app)

    created = client.post("/api/v1/signals", json={
        "symbol": "CANDLETEST",
        "direction": "LONG",
        "entry": 100,
        "stop_loss": 95,
        "target1": 110,
    })

    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    candle_time = (
        datetime.now(timezone.utc) + timedelta(minutes=5)
    ).replace(microsecond=0).isoformat()

    response = client.post(
        f"/api/v1/signals/{sid}/candle-evidence",
        json={
            "instrument_key": "NSE_EQ|TEST",
            "candle_interval": "1minute",
            "coverage_start": candle_time,
            "coverage_end": candle_time,
            "candles": [{
                "timestamp": candle_time,
                "open": 100,
                "high": 102,
                "low": 99,
                "close": 101,
            }],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["resolution_status"] == "PENDING"
    assert response.json()["probability_claim"] is False

    with SessionLocal() as db:
        signal = db.get(Signal, sid)
        evidence = db.execute(
            select(SignalCandleEvidence).where(
                SignalCandleEvidence.signal_id == sid
            )
        ).scalar_one()

        assert signal.status == "RECEIVED"
        assert evidence.candle_count == 1
        assert evidence.validation_status == "VALID"
