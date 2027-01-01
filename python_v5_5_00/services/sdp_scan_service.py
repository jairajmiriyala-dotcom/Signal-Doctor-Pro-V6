# Signal Doctor Pro V5.5.00 — Android foreground overnight scan service
# Runs independently of the Kivy activity. No remote backend host is used.
import json
import os
import sys
import time
import traceback
from pathlib import Path
from datetime import datetime


def _write_state(path, **values):
    payload = dict(values)
    payload["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _acquire_wake_lock():
    try:
        from jnius import autoclass
        service = autoclass("org.kivy.android.PythonService").mService
        try:
            service.setAutoRestartService(True)
        except Exception:
            pass
        Context = autoclass("android.content.Context")
        PowerManager = autoclass("android.os.PowerManager")
        manager = service.getSystemService(Context.POWER_SERVICE)
        lock = manager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "SignalDoctorPro:SdpScan")
        lock.setReferenceCounted(False)
        # Bounded lock: 6 hours; service releases it in finally in all normal/error paths.
        lock.acquire(6 * 60 * 60 * 1000)
        return lock
    except Exception:
        return None


def _run(uid):
    # main.py is the exact V5.5.00 application source packaged in the same APK.
    import main as app

    user_dir = app.activate_user_storage(uid)
    state_file = Path(user_dir) / "overnight_service_state.json"
    report_file = Path(user_dir) / "overnight_scan_latest.txt"
    lock = _acquire_wake_lock()
    try:
        _write_state(state_file, status="RUNNING", message="Connecting to Upstox V3…",
                     progress=0, total=500, report="")
        token = app.Storage.load_token()
        if not token:
            raise RuntimeError("No saved Upstox access token. Open MORE → UPSTOX ACCESS TOKEN, save and validate a fresh token.")
        client = app.UpstoxClient(token)
        engine = app.ProfitZoneEngine(user_dir)

        def progress(index, total, symbol, found, errors=0):
            _write_state(state_file, status="RUNNING",
                         message=f"Overnight scan {index}/{total} • {symbol} • {found} candidates • {errors} errors",
                         progress=index, total=total, current_symbol=symbol,
                         candidates=found, errors=errors, report="")

        results, total, asof_date, target_date, errors = engine.scan_overnight(
            client, progress_callback=progress, limit=100)
        lines = [
            "SIGNAL DOCTOR PRO • OVERNIGHT PREDICTOR / NEXT SESSION",
            f"Historical cutoff: {asof_date} | Target session: {target_date}",
            f"Official NIFTY 500 scanned: {total} | Ranked candidates: {len(results)} | Symbol errors: {len(errors)}",
            "Source: Upstox V3 historical 5-minute candles, fetched directly per symbol.",
            "No remote backend host; local app-private SQLite/model files are used.",
            "Future candles used: NO. Candidate ranking is not a guaranteed forecast.",
            "",
        ]
        for n, z in enumerate(results[:100], 1):
            p1 = "N/A" if z.get("p_t1") is None else f"{z['p_t1']*100:.1f}% model estimate"
            lines.append(
                f"{n}. {z.get('symbol','—')} • Rank {z.get('rank',0):.1f} • {z.get('zone_quality_label','—')}\n"
                f"Close ₹{z.get('price',0):.2f} | Zone ₹{z.get('zone_low',0):.2f}–₹{z.get('zone_high',0):.2f}\n"
                f"Entry ₹{z.get('entry',0):.2f} | SL ₹{z.get('sl',0):.2f} | T1 ₹{z.get('t1',0):.2f} | T2 ₹{z.get('t2',0):.2f}\n"
                f"Structure {z.get('structural_quality',0):.1f} | Behaviour {z.get('behavioural_quality',0):.1f} | Execution {z.get('execution_quality',0):.1f} | T1 {p1}\n"
                f"Last candle {z.get('last_candle','—')} | Future data used: NO\n"
            )
        if errors:
            lines.extend(["", "Feed/history errors (first 20):"])
            lines.extend(f"{symbol}: {reason}" for symbol, reason in errors[:20])
        report = "\n".join(lines)
        report_file.write_text(report, encoding="utf-8")
        _write_state(state_file, status="COMPLETE",
                     message=f"OVERNIGHT COMPLETE • {len(results)} candidates • target {target_date}",
                     progress=total, total=total, candidates=len(results), errors=len(errors),
                     report=report, report_path=str(report_file), target_session=target_date)
    except Exception as exc:
        detail = "OVERNIGHT SERVICE ERROR: " + str(exc)
        try:
            _write_state(state_file, status="ERROR", message=detail,
                         progress=0, total=500, error=traceback.format_exc(), report="")
        except Exception:
            pass
    finally:
        try:
            if lock is not None and lock.isHeld():
                lock.release()
        except Exception:
            pass


if __name__ == "__main__":
    uid = (os.environ.get("PYTHON_SERVICE_ARGUMENT") or "").strip()
    if not uid:
        # Sticky restart fallback: recover the most recently authenticated UID from
        # the app's private request record written by the main process.
        try:
            from android.storage import app_storage_path
            base = Path(app_storage_path())
            request = json.loads((base / "sdp_overnight_service_request.json").read_text(encoding="utf-8"))
            uid = str(request.get("uid", "")).strip()
        except Exception:
            uid = ""
    if uid:
        try:
            from android.storage import app_storage_path
            base = Path(app_storage_path())
            base.mkdir(parents=True, exist_ok=True)
            (base / "sdp_overnight_service_request.json").write_text(
                json.dumps({"uid": uid, "updated_at": datetime.now().astimezone().isoformat()}),
                encoding="utf-8")
        except Exception:
            pass
        _run(uid)
    else:
        # Fail visibly in logcat; do not guess or cross-select an account.
        print("SDP service: missing authenticated UID; scan not started")
