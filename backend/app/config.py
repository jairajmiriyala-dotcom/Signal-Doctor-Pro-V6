from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "Signal Doctor Pro API"
    app_version: str = "6.0.0"
    database_url: str = "sqlite:///./signal_doctor_v600.db"
    upstox_access_token: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4.1-mini"
    openai_base_url: str = "https://api.openai.com/v1"
    firebase_project_id: str = ""
    firebase_service_account: str = ""
    auth_required: bool = True
    app_check_required: bool = False
    upstox_base_url: str = "https://api.upstox.com"
    cors_origins: str = "http://localhost"
    model_path: str = "./model_registry/active_model.joblib"
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
