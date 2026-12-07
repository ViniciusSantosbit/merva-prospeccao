import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.update(
    {
        "API_KEY": "chave-de-teste",
        "UNSUBSCRIBE_SECRET": "segredo-de-teste",
        "PUBLIC_BASE_URL": "http://teste.local",
        "SENDER_NAME": "Vinicius",
        "SENDER_ORG": "MERVA",
        "SMTP_HOST": "smtp.teste.local",
        "SMTP_FROM": "prospeccao@teste.local",
        "WHATSAPP_ENABLED": "true",
        "WHATSAPP_APP_SECRET": "app-secret-teste",
        "WHATSAPP_VERIFY_TOKEN": "verify-teste",
        "AI_ENABLED": "false",
        "DAILY_LIMIT_EMAIL": "2",
        "DAILY_LIMIT_WHATSAPP": "2",
    }
)

from app import db as db_module  # noqa: E402
from app.config import get_settings  # noqa: E402

TZ = ZoneInfo("America/Sao_Paulo")
# Uma terça-feira às 10h: dentro do horário comercial.
BUSINESS_NOW = datetime(2026, 12, 8, 10, 0, tzinfo=TZ)


@pytest.fixture
def db(tmp_path):
    get_settings.cache_clear()
    db_module.init_engine(f"sqlite:///{tmp_path / 'teste.db'}")
    session = next(db_module.get_db())
    yield session
    session.close()


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        # O lifespan recria o engine com a URL padrão; volta para o banco do teste.
        db_module.init_engine(str(db.get_bind().url))
        c.headers["X-API-Key"] = "chave-de-teste"
        yield c


@pytest.fixture
def sent_emails(monkeypatch):
    sent = []

    def fake_send(to, subject, body, unsubscribe_url=None):
        sent.append({"to": to, "subject": subject, "body": body, "unsubscribe_url": unsubscribe_url})
        return f"<msg-{len(sent)}@teste>"

    from app.services import email_sender

    monkeypatch.setattr(email_sender, "send_email", fake_send)
    return sent
