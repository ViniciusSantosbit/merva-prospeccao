"""Mensagens padrão com campos {{assim}} preenchidos por contato."""

import re
from datetime import datetime

from app.config import get_settings
from app.models import Contact
from app.security import make_unsubscribe_token

PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
ALLOWED_FIELDS = {
    "nome_escritorio",
    "responsavel",
    "saudacao",
    "remetente",
    "organizacao",
    "link_descadastro",
}


def placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER.findall(text or ""))


def validate(text: str) -> None:
    unknown = placeholders(text) - ALLOWED_FIELDS
    if unknown:
        raise ValueError(f"Campos desconhecidos: {', '.join(sorted(unknown))}. Permitidos: {', '.join(sorted(ALLOWED_FIELDS))}")


def greeting(now: datetime) -> str:
    if now.hour < 12:
        return "Bom dia"
    if now.hour < 18:
        return "Boa tarde"
    return "Boa noite"


def build_context(contact: Contact, now: datetime | None = None) -> dict[str, str]:
    settings = get_settings()
    now = now or datetime.now(settings.tz)
    return {
        "nome_escritorio": contact.office_name,
        "responsavel": contact.responsible or "equipe",
        "saudacao": greeting(now),
        "remetente": settings.sender_name,
        "organizacao": settings.sender_org,
        "link_descadastro": f"{settings.public_base_url.rstrip('/')}/descadastro/{make_unsubscribe_token(contact.id)}",
    }


def render(text: str, context: dict[str, str]) -> str:
    validate(text)
    return PLACEHOLDER.sub(lambda m: context.get(m.group(1), ""), text or "")


def email_footer(context: dict[str, str]) -> str:
    return (
        "\n\n--\n"
        f"{context['remetente']} - {context['organizacao']}\n"
        "Você recebeu esta mensagem porque o contato do escritório é público. "
        f"Para não receber mais mensagens: {context['link_descadastro']}"
    )
