SIGNAL DOCTOR PRO V5.5.00 — APK-ONLY FOREGROUND SCAN SERVICE

WHAT THIS PACKAGE DOES
- Keeps the existing Signal Doctor Pro signal/validation/lifecycle/ML/zone engines intact.
- Adds one Android foreground service process for Overnight Next-Session Scan.
- Service fetches Upstox V3 historical 5-minute candles directly from the phone.
- Results, progress and errors are saved to app-private local files/SQLite/model storage.
- No VPS, API server, Firebase Functions host or other backend host is required for this scan.

FILES
- main.py: complete app source, V5.4.99 baseline plus narrowly scoped service integration.
- services/sdp_scan_service.py: separate Android foreground service entry point.
- buildozer.spec.additions.txt: settings to merge into your existing spec.

BUILD
1. Copy your existing buildozer.spec into this folder (or set this folder as source.dir).
2. Merge buildozer.spec.additions.txt into [app]. Preserve your existing package.name/domain,
   android.api, android.ndk, requirements, source.include_exts and other settings.
3. Ensure the requirements list includes python3,kivy,requests,cryptography,pyjnius,android plus all
   requirements already used by your current app.
4. Ensure service source file is included in the project directory.
5. Use a python-for-android revision supporting foregroundServiceType (p4a.branch = develop).
6. Run: buildozer android debug
7. Install APK and test: start overnight scan -> confirm persistent notification -> press Home ->
   lock screen -> wait -> reopen app -> verify progress/result.

IMPORTANT LIMITS
- Android may stop work after Force Stop, device shutdown, revoked permissions, or OEM battery
  killing. Sticky restart is requested, but Android does not guarantee restart after Force Stop.
- Android 15 applies time limits to dataSync foreground services; long scans must be monitored.
- Upstox API token and network connection must remain valid. No scan can run without internet data.
- This service only migrates the Overnight Next-Session scan. Other auto-refresh loops are not
  silently converted to background jobs.
- This environment did not build an APK or run on the user's Android device.
