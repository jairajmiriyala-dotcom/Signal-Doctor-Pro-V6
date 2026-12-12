# Signal Doctor Pro V6.0.0 — Integrated Flutter + Python Build

This rebuild uses one canonical project layout and lowercase paths to avoid the Termux/Linux case-sensitive path errors from the previous folder.

## What is integrated in this build

- **Flutter Android frontend:** Overview, Analyze, Intelligence / ML training, Journal, Market Data and Settings pages.
- **Python FastAPI backend:** signal analysis, lifecycle state transitions, journal, dashboard metrics and position sizing.
- **Firebase session sign-in:** Email/password account creation and sign-in; Firebase ID tokens are attached to API calls. The backend verifies tokens with Firebase Admin when `AUTH_REQUIRED=true`.
- **Firebase App Check:** Android Play Integrity token is attached to API requests. Backend verification can be enforced with `APP_CHECK_REQUIRED=true`.
- **Account data isolation:** signal and journal records carry an owner UID and list/detail/lifecycle reads are scoped to the signed-in user.
- **Upstox V3 REST data:** authenticated endpoints for current full quotes and intraday 1-minute candles. The Flutter Market page can request both.
- **ChatGPT AI module:** server-side OpenAI Responses API proxy for explanation of app metrics and evidence; it cannot place orders, change lifecycle state or override model outputs.
- **Paper Trading:** per-user INR virtual wallet, simulated market orders, positions, mark-to-market, close settlement, estimated fees/slippage and append-only ledger. No broker order placement.
- **Evidence / regime / profit zones:** deterministic OHLC validation, rule-based market-regime labels and signal-level-derived entry/target zones; none are represented as probabilities.
- **Lifecycle event history:** additive signal creation and status-transition event records.
- **T1 ML workflow:** upload a resolved backtest CSV from the Intelligence page; chronological 70/15/15 split, soft-voting ensemble, later-block sigmoid calibration, held-out metrics, dataset hash and a conservative approval gate. The Analyze page displays a T1 percentage only when the model manifest is approved and the model artifact exists.
- **V5.4.18 reference:** retained under `legacy/` as a source reference. It is not a complete screen-by-screen migration of the original Kivy application.

## Important limitations — not a public production release yet

This is an integrated development build, not a signed Play Store release and not a claim that every production integration is complete. You must configure your own Firebase project and Upstox developer access. The current Upstox page uses REST refresh, **not a continuous WebSocket stream**. Paper Trading currently accepts manually supplied reference prices and does not yet consume Upstox quotes automatically. Firestore cloud journal sync, full V5.4.18 feature parity, full historical strategy backtesting / walk-forward model validation, limit/stop pending orders, partial fills, automatic Upstox-to-paper mark-price synchronization, subscription billing, AdMob, full historical strategy backtesting, production deployment/monitoring and a Play Store upload-signed release are not completed in this build. Do not publish or use it as an automated trading system until these release gates are implemented and audited.

The ML approval gate currently requires held-out test AUC >= 0.55 and Brier score < 0.25. Passing these basic gates is not proof of future profitability. A missing, blocked or mismatched model returns `NOT AVAILABLE`; the heuristic quality grade is never substituted for probability.

## Canonical folder layout

```text
Signal_Doctor_Pro_V6.0.0/
  flutter/lib/main.dart
  flutter/pubspec.yaml
  flutter/android/app/src/main/AndroidManifest.xml
  backend/app/main.py
  backend/app/api/routes.py
  backend/app/core/security.py
  backend/app/core/upstox.py
  backend/app/ml/trainer.py
  backend/tests/
  legacy/V5_4_18_reference.py
  scripts/
```

Use exactly `flutter/lib/main.dart` (lowercase `flutter` and `lib`). Linux/Termux treats `Flutter`, `flutter`, `Lib` and `lib` as different paths.

## 1. Start backend in Termux / Ubuntu

Install Python and venv support if needed, extract this folder, then:

```bash
cd ~/Signal_Doctor_Pro_V6.0.0
bash scripts/termux_backend.sh
```

The script creates a virtual environment, installs dependencies, creates a local-development `.env` with auth/App Check enforcement disabled, and starts the API at `http://127.0.0.1:8000`.

In a second Termux session, test:

```bash
curl http://127.0.0.1:8000/api/v1/health
```

Run tests:

```bash
bash scripts/check_project.sh
```

For local development, the script sets `AUTH_REQUIRED=false`. The Flutter app still requires Firebase client configuration to open the sign-in screen. Before deployment, set `AUTH_REQUIRED=true` and `APP_CHECK_REQUIRED=true` in the backend `.env`, configure the Firebase service identity securely, and set `SDP_ADMIN_EMAILS` for ML training access.

## 2. Firebase setup

1. Create a Firebase project and register an Android app with package ID `com.signaldoctorpro.signal_doctor_pro` (use the package ID generated by Flutter if you change the project name).
2. Enable **Authentication → Email/Password**.
3. Configure **App Check → Play Integrity** and register the app signing certificate SHA-256. For local debug, use Firebase's debug provider workflow instead of enforcing Play Integrity.
4. Create a service account for the Python backend. Store its JSON outside the project folder and never commit it.
5. Put the Firebase project ID and service-account path in `backend/.env`.

Build-time Flutter values are passed using `--dart-define`; never place the Firebase Admin service-account JSON, Upstox access token or OpenAI API key in Flutter. Set `OPENAI_API_KEY` and optionally `OPENAI_MODEL` in the backend `.env` to enable ChatGPT AI.

## 3. Upstox setup

Create/authorize an Upstox developer app, obtain a valid access token, and put it in `backend/.env` as `UPSTOX_ACCESS_TOKEN`. Keep it on the backend only. Market requests need a valid Upstox instrument key, for example an NSE equity key. Access token expiry/refresh automation and WebSocket feed management remain separate deployment tasks.

## 4. Generate Android project files and run Flutter

Install Flutter and Android SDK/command-line tools in Ubuntu first. Then:

```bash
cd ~/Signal_Doctor_Pro_V6.0.0/flutter
flutter create --platforms=android --org com.signaldoctorpro --project-name signal_doctor_pro .
flutter pub get
flutter analyze
flutter test
flutter run \
  --dart-define=SDP_API_URL=http://127.0.0.1:8000/api/v1 \
  --dart-define=FIREBASE_API_KEY=YOUR_FIREBASE_WEB_API_KEY \
  --dart-define=FIREBASE_APP_ID=YOUR_ANDROID_FIREBASE_APP_ID \
  --dart-define=FIREBASE_PROJECT_ID=YOUR_FIREBASE_PROJECT_ID \
  --dart-define=FIREBASE_MESSAGING_SENDER_ID=YOUR_FIREBASE_SENDER_ID
```

To build an APK after successful analysis and device testing:

```bash
flutter build apk --release \
  --dart-define=SDP_API_URL=https://YOUR_HTTPS_API_HOST/api/v1 \
  --dart-define=FIREBASE_API_KEY=YOUR_FIREBASE_WEB_API_KEY \
  --dart-define=FIREBASE_APP_ID=YOUR_ANDROID_FIREBASE_APP_ID \
  --dart-define=FIREBASE_PROJECT_ID=YOUR_FIREBASE_PROJECT_ID \
  --dart-define=FIREBASE_MESSAGING_SENDER_ID=YOUR_FIREBASE_SENDER_ID
```

Do not use an HTTP public backend for release. The local `127.0.0.1` URL is for same-device development only.

## API endpoints

- `GET /api/v1/health`
- `GET /api/v1/account/me`
- `GET /api/v1/dashboard/metrics`
- `POST /api/v1/signals/analyze`
- `POST /api/v1/signals`, `GET /api/v1/signals`, `GET /api/v1/signals/{id}`
- `PATCH /api/v1/signals/{id}/status`
- `POST /api/v1/predictions/estimate`
- `GET /api/v1/ml/status`, `POST /api/v1/ml/train-csv`
- `GET /api/v1/market/candles/intraday?instrument_key=...&unit=minutes&interval=1`
- `GET /api/v1/market/quotes?instrument_keys=...`
- `GET /api/v1/journal/trades`, `POST /api/v1/journal/trades`
- `POST /api/v1/risk/position-size`

## T1 training CSV

Required: `signal_time`, `outcome`, and at least three numeric pre-signal feature columns. Outcomes: `T1_HIT`, `T2_HIT`, `SL_HIT`, `NOT_T1`. Do not include post-signal/future values as features. Known outcome/exit/realized/PnL/MFE/MAE columns are excluded automatically, but you must still inspect your CSV for leakage before training. Use a sufficiently large, representative and chronologically complete dataset. The trainer refuses tiny or single-class partitions.

## Verification status in this build workspace

- Backend Python compile: passed.
- Backend pytest: 6 passed.
- Flutter/Dart analyze, widget test, APK build and physical-device run: not run in this workspace because Flutter/Dart SDK is unavailable here. Run the Flutter commands above in your Ubuntu environment and share the first error output if one occurs.
