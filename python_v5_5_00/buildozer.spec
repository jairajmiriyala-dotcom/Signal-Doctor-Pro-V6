[app]

title = Signal Doctor Pro
package.name = signaldoctorpro
package.domain = com.signaldoctorpro
source.dir = .
source.include_exts = py,png,jpg,jpeg,kv,atlas,json,gz,csv,pkl,txt
source.exclude_dirs = .git,bin,__pycache__,.venv,venv,tests

version = 5.5.00

requirements = python3,kivy,requests,cryptography,pyjnius,android

orientation = portrait
fullscreen = 0

android.permissions = INTERNET,ACCESS_NETWORK_STATE,WAKE_LOCK,FOREGROUND_SERVICE,FOREGROUND_SERVICE_DATA_SYNC,POST_NOTIFICATIONS
android.api = 35
android.minapi = 23
android.ndk = 28c
android.skip_update = True
android.archs = arm64-v8a
android.private_storage = True
android.allow_backup = False

p4a.bootstrap = sdl2
p4a.branch = develop

services = SdpScan:services/sdp_scan_service.py:foreground:sticky:foregroundServiceType=dataSync

android.accept_sdk_license = True

[buildozer]
log_level = 2
warn_on_root = 1
