#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/flutter"

# Release builds require a real HTTPS API endpoint and Firebase client configuration.
: "${SDP_API_URL:?Set SDP_API_URL to your HTTPS production API URL}"
: "${FIREBASE_API_KEY:?Set FIREBASE_API_KEY}"
: "${FIREBASE_APP_ID:?Set FIREBASE_APP_ID}"
: "${FIREBASE_PROJECT_ID:?Set FIREBASE_PROJECT_ID}"
: "${FIREBASE_MESSAGING_SENDER_ID:?Set FIREBASE_MESSAGING_SENDER_ID}"
case "$SDP_API_URL" in https://*) ;; *) echo "SDP_API_URL must use HTTPS for release builds" >&2; exit 2;; esac

# Always generate a clean Android v2 host when the platform folder is absent.
if [ ! -f android/gradlew ]; then
  flutter create --platforms=android --org com.signaldoctorpro --project-name signal_doctor_pro .
fi

# Enforce the network permission and v2 embedding in the generated manifest.
MANIFEST="android/app/src/main/AndroidManifest.xml"
if ! grep -q 'android.permission.INTERNET' "$MANIFEST"; then
  sed -i '/<manifest /a\    <uses-permission android:name="android.permission.INTERNET" />' "$MANIFEST"
fi

flutter pub get
flutter analyze --no-fatal-infos
flutter test
flutter build apk --release \
  --dart-define="SDP_API_URL=$SDP_API_URL" \
  --dart-define="FIREBASE_API_KEY=$FIREBASE_API_KEY" \
  --dart-define="FIREBASE_APP_ID=$FIREBASE_APP_ID" \
  --dart-define="FIREBASE_PROJECT_ID=$FIREBASE_PROJECT_ID" \
  --dart-define="FIREBASE_MESSAGING_SENDER_ID=$FIREBASE_MESSAGING_SENDER_ID"
