"""Regras que decidem se uma mensagem de prospecção pode sair.

Toda rota de envio passa por check_can_send(). Se a lista de motivos não estiver
vazia, nada é enviado.
"""

import re
import unicodedata
from datetime import datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import (
    BLOCKED_STATUSES,
    IN_FLIGHT_STATUSES,
    SENT_STATUSES,
    Channel,
    Contact,
    ContactStatus,
    Interaction,
    MessageTemplate,
    from_db,
    to_utc,
)

OPT_OUT_WORDS = {"sair", "parar", "pare", "stop", "remover", "descadastrar", "cancelar"}
# Aplicadas ao texto normalizado (minúsculo, sem acento, sem pontuação).
_SEND = r"(enviar|envia|enviando|mandar|manda|mandando|chamar|chamando|procurar|contatar|ligar|incomodar|mensagens?)"
OPT_OUT_PATTERNS = tuple(re.compile(p) for p in (
    r"\bnao (quero|queremos|desejo|desejamos)( mais)? (receber|ser contatad|ser procurad|contato|mensage)",
    r"\bnao (me|nos) (envie|enviem|mande|mandem|procure|procurem|contate|contatem|chame|chamem|ligue|liguem)",
    r"\bnao (me|nos) (envia|manda|chama|procura|liga) mais\b",
    rf"\b(pare|parem|para|parar) de (me |nos )?{_SEND}",
    r"\bnao entrem? (mais )?em contato",
    r"\b(me|nos) (remova|removam|remove|retire|retirem|retira|tire|tirem|tira|exclua|excluam)\b",
    r"\b(remov|exclu|apag|tir)\w* (o )?(meu|nosso) (numero|contato|telefone|cadastro)",
    r"descadastr",
    r"\bunsubscribe\b",
))
REFUSAL_PHRASES = ("nao tenho interesse", "nao temos interesse", "sem interesse", "nao ha interesse")


def _normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text)).strip()


def is_opt_out_message(text: str) -> bool:
    """Detecção determinística de pedido de descadastro. Não depende da IA."""
    t = _normalize_text(text)
    return t in OPT_OUT_WORDS or any(p.search(t) for p in OPT_OUT_PATTERNS)


def is_refusal_message(text: str) -> bool:
    t = _normalize_text(text)
    return any(p in t for p in REFUSAL_PHRASES)


def start_of_day(now: datetime) -> datetime:
    return datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)


def sent_today(db: Session, channel: str, now: datetime, exclude_interaction_id: int | None = None) -> int:
    """Envios do dia, contando também os pedidos que ainda aguardam o n8n."""
    stmt = select(func.count(Interaction.id)).where(
        Interaction.direction == "out",
        Interaction.status.in_(SENT_STATUSES + IN_FLIGHT_STATUSES),
        Interaction.channel == channel,
        Interaction.created_at >= to_utc(start_of_day(now)),
    )
    if exclude_interaction_id is not None:
        stmt = stmt.where(Interaction.id != exclude_interaction_id)
    return db.scalar(stmt) or 0


def within_business_hours(now: datetime) -> bool:
    s = get_settings()
    return now.weekday() < 5 and s.business_hours_start <= now.hour < s.business_hours_end


def inside_whatsapp_window(contact: Contact, now: datetime) -> bool:
    """Mensagens livres no WhatsApp só valem até 24h após a última mensagem do contato."""
    if not contact.last_inbound_at:
        return False
    return now - from_db(contact.last_inbound_at) < timedelta(hours=24)


def check_can_send(
    db: Session,
    contact: Contact,
    channel: str,
    template: MessageTemplate | None,
    now: datetime | None = None,
    *,
    is_reply: bool = False,
    exclude_interaction_id: int | None = None,
) -> list[str]:
    s = get_settings()
    now = now or datetime.now(s.tz)
    reasons: list[str] = []

    if contact.do_not_contact or contact.status in BLOCKED_STATUSES:
        reasons.append("contato pediu para não ser contatado, recusou ou está inválido")

    if channel == Channel.EMAIL:
        if not contact.email:
            reasons.append("contato sem e-mail")
        if contact.email_opt_out:
            reasons.append("contato descadastrado do e-mail")
        if not s.smtp_host or not s.smtp_from:
            reasons.append("SMTP não configurado")
    elif channel == Channel.WHATSAPP:
        if not s.whatsapp_enabled:
            reasons.append("WhatsApp desativado (WHATSAPP_ENABLED=false)")
        if not contact.phone:
            reasons.append("contato sem telefone")
        if not contact.whatsapp_opt_in:
            reasons.append("sem autorização registrada para receber WhatsApp")
        if is_reply:
            if not inside_whatsapp_window(contact, now):
                reasons.append("fora da janela de 24h: use um template aprovado")
        elif not template or not template.whatsapp_template_name:
            reasons.append("primeiro contato no WhatsApp exige template aprovado pela Meta")
        elif template.whatsapp_status and template.whatsapp_status.upper() != "APPROVED":
            reasons.append(f"template com status '{template.whatsapp_status}' na Meta (precisa estar APPROVED)")
    else:
        reasons.append(f"canal desconhecido: {channel}")

    if template is not None and not is_reply:
        if template.channel != channel:
            reasons.append("template é de outro canal")
        if not template.active:
            reasons.append("template inativo")

    if not is_reply:
        if not within_business_hours(now):
            reasons.append("fora do horário comercial")
        limit = s.daily_limit_email if channel == Channel.EMAIL else s.daily_limit_whatsapp
        if sent_today(db, channel, now, exclude_interaction_id) >= limit:
            reasons.append(f"limite diário de {limit} envios por {channel} atingido")
        if contact.attempts >= s.max_attempts_per_contact:
            reasons.append("número máximo de tentativas atingido")
        if contact.status not in {ContactStatus.NOVO, ContactStatus.CONTATADO, ContactStatus.CONTATO_POSTERIOR}:
            reasons.append(f"status '{contact.status}' não está na fila de prospecção")
        if contact.status == ContactStatus.CONTATO_POSTERIOR and contact.follow_up_at:
            if from_db(contact.follow_up_at) > now:
                reasons.append("contato pediu retorno em data futura")

    return reasons
