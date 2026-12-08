#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/flutter"

# Always generate a clean Android v2 host when the platform folder is absent.
if [ ! -f android/gradlew ]; then
  flutter create --platforms=android --org com.signaldoctorpro --project-name signal_doctor_pro .
fi

# Enforce the network permission and v2 embedding in the generated manifest.
MANIFEST="android/app/src/main/AndroidManifest.xml"
if ! grep -q 'android.permission.INTERNET' "$MANIFEST"; then
  sed -i '/<manifest /a\    <uses-permission android:name="android.permission.INTERNET" />' "$MANIFEST"
fi
if ! grep -q 'android:usesCleartextTraffic="true"' "$MANIFEST"; then
  sed -i 's/<application$/<application android:usesCleartextTraffic="true"/' "$MANIFEST"
fi

flutter pub get
flutter analyze --no-fatal-infos
flutter test
flutter build apk --release --dart-define="SDP_API_URL=${SDP_API_URL:-http://127.0.0.1:8000/api/v1}"
