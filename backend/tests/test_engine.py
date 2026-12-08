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
