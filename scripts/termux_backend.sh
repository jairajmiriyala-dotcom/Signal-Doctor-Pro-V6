#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/backend"
if [ ! -d .venv ]; then python -m venv .venv; fi
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
if [ ! -f .env ]; then cp .env.example .env; sed -i 's/AUTH_REQUIRED=true/AUTH_REQUIRED=false/' .env; sed -i 's/APP_CHECK_REQUIRED=true/APP_CHECK_REQUIRED=false/' .env; fi
exec python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
