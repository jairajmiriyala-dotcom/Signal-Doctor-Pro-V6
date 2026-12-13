"""Leakage-conscious T1 outcome training from historical, resolved signal CSVs.

Required CSV columns: signal_time, outcome, plus numeric feature columns.
Outcome must be T1_HIT or NOT_T1. Rows are sorted chronologically before splitting.
"""
from __future__ import annotations
import hashlib, json, os
from datetime import datetime, timezone
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier, HistGradientBoostingClassifier, VotingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score, accuracy_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

TARGETS = {"T1_HIT": 1, "NOT_T1": 0, "SL_HIT": 0, "T2_HIT": 1}
NON_FEATURES = {"signal_time", "outcome", "signal_id", "symbol", "direction", "entry", "stop_loss", "target1", "target2", "exit_time", "exit_price", "label", "t1_hit", "t2_hit", "sl_hit", "mfe", "mae", "pnl", "profit", "loss", "realized_r", "return_pct", "target_hit", "exit_reason", "trade_status"}
LEAKAGE_TOKENS = ("outcome", "target_hit", "t1_hit", "t2_hit", "sl_hit", "exit", "future", "forward", "label", "realized", "profit", "pnl", "mfe", "mae", "result")

def train_csv(path: str, model_dir: str, min_rows: int = 100) -> dict:
    df = pd.read_csv(path)
    required = {"signal_time", "outcome"}
    if not required.issubset(df.columns):
        raise ValueError("CSV must contain signal_time and outcome columns")
    df["signal_time"] = pd.to_datetime(df["signal_time"], errors="coerce", utc=True)
    df["label"] = df["outcome"].astype(str).str.upper().map(TARGETS)
    df = df.dropna(subset=["signal_time", "label"]).sort_values("signal_time").reset_index(drop=True)
    features = [c for c in df.columns if c.lower() not in NON_FEATURES and not any(t in c.lower() for t in LEAKAGE_TOKENS) and pd.api.types.is_numeric_dtype(df[c])]
    if len(features) < 3:
        raise ValueError("At least 3 numeric pre-signal feature columns are required")
    df = df.dropna(subset=["label"])
    if len(df) < min_rows or df.label.nunique() != 2:
        raise ValueError(f"Need at least {min_rows} resolved rows and both T1/non-T1 outcomes; got {len(df)}")
    X, y = df[features].replace([np.inf, -np.inf], np.nan), df["label"].astype(int)
    cut = int(len(df) * .70); val_cut = int(len(df) * .85)
    X_train, y_train = X.iloc[:cut], y.iloc[:cut]
    X_cal, y_cal = X.iloc[cut:val_cut], y.iloc[cut:val_cut]
    X_test, y_test = X.iloc[val_cut:], y.iloc[val_cut:]
    if min(y_train.value_counts().min(), y_cal.value_counts().min(), y_test.value_counts().min()) < 2:
        raise ValueError("Chronological train/calibration/test partitions need at least 2 rows per class")
    base = VotingClassifier(estimators=[
        ("rf", Pipeline([("impute", SimpleImputer(strategy="median")), ("model", RandomForestClassifier(n_estimators=300, min_samples_leaf=3, class_weight="balanced", random_state=42, n_jobs=-1))])),
        ("hgb", Pipeline([("impute", SimpleImputer(strategy="median")), ("model", HistGradientBoostingClassifier(max_iter=150, learning_rate=.06, l2_regularization=1.0, random_state=42))])),
        ("lr", Pipeline([("impute", SimpleImputer(strategy="median")), ("scale", StandardScaler()), ("model", LogisticRegression(max_iter=1500, class_weight="balanced"))])),
    ], voting="soft", weights=[2,2,1], n_jobs=-1)
    base.fit(X_train, y_train)
    # Calibration uses a later, disjoint time block; no random shuffle.
    calibrated = CalibratedClassifierCV(base, method="sigmoid", cv="prefit")
    calibrated.fit(X_cal, y_cal)
    probs = calibrated.predict_proba(X_test)[:, 1]
    pred = (probs >= .5).astype(int)
    os.makedirs(model_dir, exist_ok=True)
    artifact = os.path.join(model_dir, "t1_hybrid.joblib")
    joblib.dump({"model": calibrated, "features": features, "model_version": "v6-hybrid-t1-1"}, artifact)
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    auc = float(roc_auc_score(y_test, probs))
    brier = float(brier_score_loss(y_test, probs))
    approved = bool(np.isfinite(auc) and auc >= 0.55 and brier < 0.25)
    manifest = {"approved": approved, "status": "READY" if approved else "BLOCKED_METRICS", "approval_rule": "test AUC >= 0.55 and Brier < 0.25", "model_version": "v6-hybrid-t1-1", "artifact": "t1_hybrid.joblib", "features": features, "dataset_sha256": digest, "rows": len(df), "train_rows": len(X_train), "calibration_rows": len(X_cal), "test_rows": len(X_test), "test_brier_score": brier, "test_log_loss": float(log_loss(y_test, probs, labels=[0,1])), "test_auc": auc, "test_accuracy": float(accuracy_score(y_test, pred)), "trained_at": datetime.now(timezone.utc).isoformat(), "split": "chronological 70/15/15"}
    Path(model_dir, "model_manifest.json").write_text(json.dumps(manifest, indent=2))
    return manifest

def predict(features: dict, model_dir: str) -> dict:
    manifest_path = Path(model_dir, "model_manifest.json")
    if not manifest_path.exists(): return {"status":"MODEL_NOT_TRAINED","t1_probability":None}
    manifest = json.loads(manifest_path.read_text())
    artifact = Path(model_dir, manifest["artifact"])
    if not manifest.get("approved") or not artifact.exists(): return {"status":"MODEL_BLOCKED","t1_probability":None}
    bundle = joblib.load(artifact)
    row = pd.DataFrame([{k: features.get(k) for k in bundle["features"]}])
    p = float(bundle["model"].predict_proba(row)[0,1])
    return {"status":"PREDICTED","t1_probability":round(p,4),"model_version":bundle["model_version"],"semantics":"CALIBRATED_OUT_OF_SAMPLE_T1_FREQUENCY_ESTIMATE_NOT_GUARANTEED_RESULT"}
