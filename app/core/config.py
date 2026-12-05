
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):

    APP_ENV: str = "development"
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/shopflow"

    # Database Connection Pool Settings (Tuned for up to 20 connections in PostgreSQL)
    DATABASE_POOL_SIZE: int = 8
    DATABASE_MAX_OVERFLOW: int = 4
    DATABASE_POOL_TIMEOUT: int = 15
    DATABASE_POOL_RECYCLE: int = 1800
    DATABASE_POOL_PRE_PING: bool = True

    # Upstash Redis Configuration (Optional Low-Latency Performance Layer)
    UPSTASH_REDIS_REST_URL: str | None = None
    UPSTASH_REDIS_REST_TOKEN: str | None = None
    REDIS_ENABLED: bool = True
    REDIS_CONNECT_TIMEOUT: float = 0.15
    REDIS_OPERATION_TIMEOUT: float = 0.15
    REDIS_GET_TIMEOUT: float = 0.12
    REDIS_SET_TIMEOUT: float = 0.15
    REDIS_DELETE_TIMEOUT: float = 0.15
    REDIS_HEALTH_TIMEOUT: float = 0.15
    REDIS_DEFAULT_TTL: int = 300

    # JWT Authentication
    JWT_SECRET_KEY: str = "default-insecure-secret-key-change-in-production"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    # CORS
    CORS_ALLOWED_ORIGINS: str = (
        "http://localhost:3000,"
        "http://localhost:8000,"
        "https://shopflow.cryvex.in,"
        "https://shopflowtest.netlify.app/"
    )

    # Logging
    LOG_LEVEL: str = "INFO"

    # Idempotency Configuration
    IDEMPOTENCY_EXPIRE_HOURS: int = 24

    # Security & Trusted Proxies (comma-separated IP addresses)
    TRUSTED_PROXIES: str = "127.0.0.1,::1"

    # Rate Limiting Limits
    RATE_LIMIT_LOGIN_PER_MINUTE: int = 5
    RATE_LIMIT_REGISTER_PER_10_MINUTES: int = 3

    # CRYVEX Cloud internal communication
    CLOUD_INTERNAL_SERVICE_TOKEN: str | None = None

    # Voice AI read-only catalogue authentication
    VOICE_AI_INTERNAL_SERVICE_TOKEN: str | None = None

    # Main backend -> Voice AI
    VOICE_AI_BASE_URL: str = (
        "https://shopflow-voice-ai.onrender.com"
    )

    # Existing voice transcription credential
    VOICE_AI_TRANSCRIPTION_SERVICE_KEY: str | None = None

    # New product intelligence credential
    VOICE_AI_PRODUCT_INTELLIGENCE_SERVICE_KEY: str | None = None

    @property
    def get_cors_origins(self) -> list[str]:
        origins = []
        for raw_origin in self.CORS_ALLOWED_ORIGINS.split(","):
            cleaned = raw_origin.strip()
            if cleaned:
                # Browsers send Origin without trailing slash (e.g. https://domain.com)
                normalized = cleaned.rstrip("/")
                origins.append(normalized)
        return origins

    @property
    def get_trusted_proxies(self) -> set[str]:
        proxies = set()
        for p in self.TRUSTED_PROXIES.split(","):
            cleaned = p.strip()
            if cleaned:
                proxies.add(cleaned)
        return proxies

    @model_validator(mode="after")
    def validate_database_pool(self) -> "Settings":
        if self.DATABASE_POOL_SIZE <= 0:
            raise ValueError("DATABASE_POOL_SIZE must be greater than 0")
        if self.DATABASE_MAX_OVERFLOW < 0:
            raise ValueError("DATABASE_MAX_OVERFLOW cannot be negative")
        if self.DATABASE_POOL_TIMEOUT <= 0:
            raise ValueError("DATABASE_POOL_TIMEOUT must be greater than 0")
        if self.DATABASE_POOL_RECYCLE <= 0:
            raise ValueError("DATABASE_POOL_RECYCLE must be greater than 0")

        total_conn = self.DATABASE_POOL_SIZE + self.DATABASE_MAX_OVERFLOW
        if total_conn > 14:
            raise ValueError(
                f"Unsafe database pool configuration: total connections per worker "
                f"({self.DATABASE_POOL_SIZE} pool + {self.DATABASE_MAX_OVERFLOW} overflow = {total_conn}) "
                f"exceeds maximum allowed application connection budget of 14, leaving fewer than "
                f"the mandatory 6 reserved connections on a 20-connection PostgreSQL instance."
            )

        # Validate production security constraints
        is_production = self.APP_ENV.lower() in ("production", "prod")
        insecure_placeholders = {
            "default-insecure-secret-key-change-in-production",
            "secret",
            "changeme",
            "password",
            "jwt-secret",
            "123456",
            "admin",
        }
        secret = (self.JWT_SECRET_KEY or "").strip()
        if is_production:
            if not secret:
                raise ValueError(
                    "CRITICAL SECURITY ERROR: JWT_SECRET_KEY environment variable is missing. "
                    "Production deployment requires a dedicated, cryptographically strong JWT_SECRET_KEY."
                )
            if secret.lower() in insecure_placeholders or len(secret) < 32:
                raise ValueError(
                    "CRITICAL SECURITY ERROR: Insecure, weak, or default placeholder JWT_SECRET_KEY detected in production. "
                    "JWT_SECRET_KEY must be at least 32 characters long and cannot be a default placeholder."
                )

        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
    )


settings = Settings()
