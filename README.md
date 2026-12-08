# Signal Doctor Pro V6.0.0 — GitHub-pushable source bundle

This is the V6.0.0 Flutter + FastAPI application foundation migrated from the saved V5.4.18 reference. It includes a dark Flutter Android client (Overview, Analyze, Intelligence, Journal, Settings), a FastAPI service, SQLite/PostgreSQL-compatible SQLAlchemy storage, V5.4.18-derived deterministic signal-quality and candle-pattern functions, guarded signal lifecycle transitions, position sizing, journal endpoints, dashboard metrics, backend tests, and GitHub Actions workflows for backend tests and Android APK builds.

## Important release status — read before publishing

**This bundle is prepared to push to GitHub and run its CI workflows. It is not yet a production-ready public trading service or a signed Play Store release.** The saved V5.4.18 Python file is retained under `legacy/` as a reference; only selected deterministic analysis functions have been ported into the V6 backend. The original Kivy application has not been fully translated screen-for-screen.

The following integrations require implementation and/or your own credentials and external account setup before a public release:

- Upstox OAuth/token lifecycle, instrument master, live/historical candle ingestion and rate-limit/resume handling.
- Full historical backtest audit and walk-forward validation are still required. A first leakage-conscious CSV training pipeline is now included: it requires `signal_time` and `outcome`, uses numeric pre-signal features, splits chronologically 70/15/15, calibrates on a later disjoint block, records Brier/log-loss/AUC, and enables T1 inference only when a model artifact and approved manifest exist. This is not yet a substitute for a full strategy-specific walk-forward backtest or independent model validation.
- Firebase Authentication, App Check, Firestore synchronization and server-side user/account isolation.
- Google Play Billing, AdMob, consent management and premium entitlement verification.
- Production HTTPS, secret management, database migrations, monitoring, backups, abuse protection, security review and Play signing.

Do not publish until these release gates are completed. Never commit Upstox tokens, Firebase service-account files, signing keys or user data.

## Project layout

- `flutter/` — Android-first Flutter client.
- `backend/` — FastAPI API, SQLAlchemy models, analysis engine and tests.
- `legacy/V5_4_18_reference.py` — saved V5.4.18 source reference.
- `.github/workflows/backend-tests.yml` — backend CI.
- `.github/workflows/android-apk.yml` — Flutter analysis, widget tests and release APK artifact.
- `scripts/` — local build and APK inspection helpers.

## Run backend on Termux / Ubuntu

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Test in another terminal:

```bash
curl http://127.0.0.1:8000/api/v1/health
curl http://127.0.0.1:8000/api/v1/dashboard/metrics
```

Backend tests:

```bash
cd backend
PYTHONPATH=. python -m pytest -q
```

## Run Flutter on Android

Install Flutter and Android SDK/command-line tools in the Ubuntu environment first. Then:

```bash
cd flutter
flutter create --platforms=android --org com.signaldoctorpro --project-name signal_doctor_pro .
flutter pub get
flutter analyze
flutter test
flutter build apk --release --dart-define="SDP_API_URL=http://127.0.0.1:8000/api/v1"
```

APK path: `flutter/build/app/outputs/flutter-apk/app-release.apk`.

For a physical Android phone where the backend runs on the same phone, `127.0.0.1` is appropriate only when both processes share the same network namespace. If the backend runs on another computer, use that computer's reachable LAN address. `10.0.2.2` is for an Android emulator, not a physical phone.

## GitHub push and APK artifact

1. Create an empty private GitHub repository.
2. Extract this bundle and push the contents of `Signal_Doctor_Pro_V6.0.0/` to the repository's `main` branch.
3. Open **Actions**. Backend tests run on push/PR; Android APK workflow runs on push to `main` or manually via **Run workflow**.
4. Download the APK from the Android workflow's Artifacts section after the workflow succeeds.
5. Set repository variable `SDP_API_URL` if the backend is hosted somewhere other than the workflow's default. The default loopback URL is for local same-device development only and is not a public deployment endpoint.

## API surface

- `GET /api/v1/health`
- `GET /api/v1/dashboard/metrics`
- `POST /api/v1/signals/analyze` — heuristic quality assessment, not probability
- `POST /api/v1/patterns/detect`
- `POST /api/v1/signals`, `GET /api/v1/signals`, `GET /api/v1/signals/{id}`
- `PATCH /api/v1/signals/{id}/status` — guarded lifecycle transitions
- `POST /api/v1/risk/position-size`
- `GET /api/v1/ml/status`, `POST /api/v1/ml/train-csv` (multipart CSV upload), `POST /api/v1/predictions/estimate`
- `GET /api/v1/journal/trades`, `POST /api/v1/journal/trades`

## Dashboard metric semantics

Resolved win rate is `(T1_HIT + T2_HIT) / (T1_HIT + T2_HIT + SL_HIT)`. Ambiguous, expired, active and unresolved records are not counted in this denominator. This is a historical journal statistic, not a forecast or guarantee.

### ML training CSV format

Upload a resolved backtest CSV to `POST /api/v1/ml/train-csv`. Required columns: `signal_time` (ISO timestamp) and `outcome` (`T1_HIT`, `T2_HIT`, `SL_HIT`, or `NOT_T1`). Add at least three numeric features that were available at signal time (for example `rsi`, `rvol`, `atr_pct`, `ema9_ema20_pct`, `vwap_distance_pct`). Outcome/identity/price/time columns are excluded from features. The pipeline refuses small or single-class datasets and uses chronological rather than shuffled partitions. This endpoint is for controlled development use; add authenticated admin-only access, background jobs, artifact signing and resource limits before public deployment.
