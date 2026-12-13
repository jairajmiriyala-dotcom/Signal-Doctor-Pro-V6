#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
echo "Project: $ROOT"
test -f "$ROOT/flutter/lib/main.dart"
test -f "$ROOT/backend/app/main.py"
echo "Flutter entry: flutter/lib/main.dart [OK]"
echo "Backend entry: backend/app/main.py [OK]"
cd "$ROOT/backend"
PYTHONPATH=. python -m compileall -q app
PYTHONPATH=. python -m pytest -q
