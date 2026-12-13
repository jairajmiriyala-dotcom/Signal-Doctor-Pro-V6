"""Firebase ID-token verification for protected API routes."""
from functools import lru_cache
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from app.config import settings

_bearer = HTTPBearer(auto_error=False)

@lru_cache(maxsize=1)
def _firebase_app():
    if not settings.firebase_project_id:
        raise RuntimeError("FIREBASE_PROJECT_ID is not configured")
    import firebase_admin
    from firebase_admin import credentials
    try:
        return firebase_admin.get_app()
    except ValueError:
        cred = credentials.Certificate(settings.firebase_service_account) if settings.firebase_service_account else credentials.ApplicationDefault()
        return firebase_admin.initialize_app(cred, {"projectId": settings.firebase_project_id})

def current_user(creds: HTTPAuthorizationCredentials | None = Depends(_bearer), app_check_token: str | None = __import__("fastapi").Header(default=None, alias="X-Firebase-AppCheck")):
    if not settings.auth_required:
        return {"uid": "local-development", "auth_mode": "DEV_BYPASS"}
    if not creds or creds.scheme.lower() != "bearer":
        raise HTTPException(401, "Firebase sign-in required", headers={"WWW-Authenticate":"Bearer"})
    try:
        from firebase_admin import auth
        firebase_app = _firebase_app()
        claims = auth.verify_id_token(creds.credentials, app=firebase_app, check_revoked=True)
        if settings.app_check_required:
            if not app_check_token:
                raise ValueError("Missing App Check token")
            from firebase_admin import app_check
            app_check.verify_token(app_check_token, app=firebase_app)
        return {"uid": claims["uid"], "email": claims.get("email"), "auth_mode":"FIREBASE"}
    except Exception:
        raise HTTPException(401, "Invalid or expired Firebase session", headers={"WWW-Authenticate":"Bearer"})

def admin_user(user=Depends(current_user)):
    if settings.auth_required and user.get("email") not in set(x.strip() for x in __import__('os').getenv('SDP_ADMIN_EMAILS','').split(',') if x.strip()):
        raise HTTPException(403, "Admin permission required")
    return user
