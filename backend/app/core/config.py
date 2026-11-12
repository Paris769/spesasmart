import json
import logging
import secrets
from typing import Annotated

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode


LOCAL_SECRET = "change_this_in_production_32chars"


class Settings(BaseSettings):
    APP_ENV: str = "production"
    PUBLIC_PRICE_REPORTS_ENABLED: bool = False
    CLOUD_OCR_ENABLED: bool = False
    OCR_TIMEOUT_SECONDS: float = Field(25.0, gt=0, le=120)
    OCR_MAX_CONCURRENCY: int = Field(1, ge=1, le=4)
    OCR_MAX_REQUESTS_PER_HOUR: int = Field(10, ge=1, le=100)
    # Su Render si scrive a mano: accetta sia un array JSON sia URL separati
    # da virgole, cosi' un formato "sbagliato" non impedisce l'avvio.
    CORS_ALLOWED_ORIGINS: Annotated[list[str], NoDecode] = Field(default_factory=list)
    FRONTEND_URL: str = ""
    VERCEL_URL: str = ""
    DATABASE_URL: str = "postgresql+asyncpg://spesasmart:spesasmart_dev@localhost:5432/spesasmart"
    REDIS_URL: str = "redis://localhost:6379/0"
    MEILI_URL: str = "http://localhost:7700"
    MEILI_MASTER_KEY: str = "spesasmart_search_key"
    SECRET_KEY: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    PEPESTO_API_KEY: str = ""
    PRISY_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""

    @field_validator("CORS_ALLOWED_ORIGINS", mode="before")
    @classmethod
    def split_origins(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if value.startswith("["):
                value = json.loads(value)
            else:
                value = value.split(",")
        return [o.strip().rstrip("/") for o in value if o and o.strip()]

    @model_validator(mode="after")
    def require_safe_secret(self):
        # Fuori dall'ambiente locale il segreto noto non si usa mai. Se manca,
        # il servizio non si ferma (cadrebbe tutto il sito per una funzione,
        # il login, che oggi nessuno usa): firma con un segreto casuale valido
        # finche' il processo resta vivo, e lo dice nei log.
        secret = self.SECRET_KEY.strip()
        if self.APP_ENV.lower() not in {"local", "development", "test"}:
            if not secret or secret == LOCAL_SECRET:
                logging.getLogger(__name__).warning(
                    "SECRET_KEY assente o di default: uso un segreto casuale, "
                    "i token non sopravvivono al riavvio. Impostala su Render."
                )
                secret = secrets.token_urlsafe(48)
        self.SECRET_KEY = secret or LOCAL_SECRET
        return self

    class Config:
        env_file = ".env"


settings = Settings()
