from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    api_key: str
    unsubscribe_secret: str
    public_base_url: str = "http://localhost:8000"
    database_url: str = "sqlite:///./data/merva.db"

    sender_name: str = "Vinicius"
    sender_org: str = "MERVA"

    timezone: str = "America/Sao_Paulo"
    business_hours_start: int = 9
    business_hours_end: int = 18
    daily_limit_email: int = 20
    daily_limit_whatsapp: int = 10
    max_attempts_per_contact: int = 2

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_use_tls: bool = True

    whatsapp_enabled: bool = False
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_api_version: str = "v21.0"
    # "n8n": o n8n executa os envios e recebe os webhooks da Meta (padrão).
    # "direct": o backend fala direto com a Graph API (modo anterior).
    whatsapp_dispatch: str = "n8n"
    # Simulação: com true, nenhum WhatsApp é enviado (o n8n tem uma trava igual).
    whatsapp_dry_run: bool = True
    n8n_whatsapp_send_url: str = "http://n8n:5678/webhook/merva/whatsapp/enviar"
    n8n_webhook_token: str = ""

    ai_enabled: bool = True
    claude_model: str = "claude-opus-5-5"

    meeting_slot_minutes: int = 30
    meeting_slots_per_suggestion: int = 3

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@lru_cache
def get_settings() -> Settings:
    return Settings()
