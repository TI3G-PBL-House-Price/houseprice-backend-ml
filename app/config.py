import os
from datetime import timedelta
from dotenv import load_dotenv

load_dotenv()

_DEFAULT_SECRET_KEY = "default-dev-secret-key-32-chars-min"
_DEFAULT_JWT_SECRET_KEY = "default-dev-jwt-secret-key-min-32"


class Config:
    FLASK_ENV = os.getenv("FLASK_ENV", "development").strip().lower()
    IS_PRODUCTION = FLASK_ENV == "production"
    TESTING = os.getenv("TESTING", "false").strip().lower() in ("true", "1", "yes")

    SECRET_KEY = os.getenv("SECRET_KEY") or _DEFAULT_SECRET_KEY
    JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY") or _DEFAULT_JWT_SECRET_KEY
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(days=int(os.getenv("JWT_ACCESS_TOKEN_EXPIRES_DAYS", 7)))

    MAX_CONTENT_LENGTH = int(os.getenv("MAX_CONTENT_LENGTH_MB", 16)) * 1024 * 1024

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = IS_PRODUCTION
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.getenv("ADMIN_SESSION_HOURS", 8)))

    RATELIMIT_ENABLED = os.getenv("RATELIMIT_ENABLED", "true").strip().lower() in ("true", "1", "yes")

    DB_USER = os.getenv("DB_USER", "houseprice_admin")
    DB_PASSWORD = os.getenv("DB_PASSWORD", "houseprice_secret_pass")
    DB_HOST = os.getenv("DB_HOST", "localhost")
    DB_PORT = os.getenv("DB_PORT", "5432")
    DB_NAME = os.getenv("DB_NAME", "houseprice_db")

    # Gunakan postgresql+psycopg2://
    SQLALCHEMY_DATABASE_URI = (
        f"postgresql+psycopg2://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    MODEL_PATH = os.getenv("MODEL_PATH", "models_artefacts/house_price_xgb_model.pkl")
    FCM_ENABLED = os.getenv("FCM_ENABLED", "true").strip().lower() in ("true", "1", "yes")
    FIREBASE_CREDENTIALS_PATH = os.getenv("FIREBASE_CREDENTIALS_PATH", "").strip()
    FIREBASE_CREDENTIALS_JSON = os.getenv("FIREBASE_CREDENTIALS_JSON", "").strip()
    ALLOWED_ORIGINS = [
        origin.strip()
        for origin in os.getenv(
            "ALLOWED_ORIGINS",
            "https://api.houseprice.me" if IS_PRODUCTION else "*",
        ).split(",")
        if origin.strip()
    ]

    @classmethod
    def validate_runtime_security(cls, app_config):
        """Memastikan kunci rahasia produksi tidak memakai nilai default atau lemah."""
        if not app_config.get("IS_PRODUCTION") or app_config.get("TESTING", False):
            return

        secret = app_config.get("SECRET_KEY") or ""
        jwt_secret = app_config.get("JWT_SECRET_KEY") or ""

        if not secret or secret == _DEFAULT_SECRET_KEY or len(secret) < 32:
            raise RuntimeError(
                "SECRET_KEY produksi wajib diset minimal 32 karakter dan bukan nilai default."
            )
        if not jwt_secret or jwt_secret == _DEFAULT_JWT_SECRET_KEY or len(jwt_secret) < 32:
            raise RuntimeError(
                "JWT_SECRET_KEY produksi wajib diset minimal 32 karakter dan bukan nilai default."
            )
        if secret == jwt_secret:
            raise RuntimeError(
                "SECRET_KEY dan JWT_SECRET_KEY produksi wajib menggunakan nilai acak yang berbeda."
            )