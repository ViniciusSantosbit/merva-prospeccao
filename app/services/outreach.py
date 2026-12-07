"""Envio de prospecção, respostas aprovadas e tratamento de mensagens recebidas."""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import templating
from app.config import get_settings
from app.models import BLOCKED_STATUSES, Channel, Contact, ContactStatus, Interaction, MessageTemplate, to_utc
from app.services import ai, email_sender, whatsapp
from app.services.policy import check_can_send, is_opt_out_message, is_refusal_message
from app.services.scheduling import format_slot, suggest_slots
from app.services.suppression import suppress

log = logging.getLogger(__name__)


@dataclass
class SendResult:
    contact_id: int
    sent: bool
    dry_run: bool = False
    reasons: list[str] = field(default_factory=list)
    preview: dict | None = None
    interaction_id: int | None = None
    error: str | None = None
    status: str | None = None


def _now() -> datetime:
    return datetime.now(get_settings().tz)


def _render_preview(contact: Contact, template: MessageTemplate, now: datetime) -> dict:
    ctx = templating.build_context(contact, now)
    if template.channel == Channel.EMAIL:
        return {
            "to": contact.email,
            "subject": templating.render(template.subject or "", ctx),
            "body": templating.render(template.body, ctx) + templating.email_footer(ctx),
            "unsubscribe_url": ctx["link_descadastro"],
        }
    names = [n.strip() for n in (template.whatsapp_params or "").split(",") if n.strip()]
    return {
        "to": contact.phone,
        "template_name": template.whatsapp_template_name,
        "language": template.whatsapp_language or "pt_BR",
        "params": [ctx.get(n, "") for n in names],
        "body": templating.render(template.body, ctx),
    }


def queue(db: Session, channel: str, limit: int = 50) -> list[Contact]:
    """Contatos na fila, por prioridade (1 = mais alta) e ordem de cadastro."""
    now = _now()
    stmt = select(Contact).where(
        Contact.do_not_contact.is_(False),
        Contact.status.not_in([s.value for s in BLOCKED_STATUSES]),
        or_(
            Contact.status == ContactStatus.NOVO,
            Contact.status == ContactStatus.CONTATADO,
            (Contact.status == ContactStatus.CONTATO_POSTERIOR)
            & (or_(Contact.follow_up_at.is_(None), Contact.follow_up_at <= to_utc(now))),
        ),
        Contact.attempts < get_settings().max_attempts_per_contact,
    )
    if channel == Channel.EMAIL:
        stmt = stmt.where(Contact.email.is_not(None), Contact.email_opt_out.is_(False))
    else:
        stmt = stmt.where(Contact.phone.is_not(None), Contact.whatsapp_opt_in.is_(True))
    stmt = stmt.order_by(Contact.priority, Contact.attempts, Contact.id).limit(limit)
    return list(db.scalars(stmt))


def send_prospecting(
    db: Session, contact: Contact, template: MessageTemplate, *, dry_run: bool = False, now: datetime | None = None
) -> SendResult:
    now = now or _now()
    channel = template.channel
    reasons = check_can_send(db, contact, channel, template, now)
    result = SendResult(contact_id=contact.id, sent=False, dry_run=dry_run, reasons=reasons)
    if reasons:
        return result

    preview = _render_preview(contact, template, now)
    result.preview = preview
    if dry_run:
        return result

    if channel == Channel.WHATSAPP and get_settings().whatsapp_dispatch == "n8n":
        # O n8n executa o envio; aqui só nasce o pedido (status pending).
        from app.services.whatsapp_n8n import create_request

        interaction, reasons = create_request(db, contact, template, now=now)
        result.reasons = reasons
        result.status = interaction.status if interaction else None
        result.interaction_id = interaction.id if interaction else None
        return result

    interaction = Interaction(
        contact_id=contact.id, channel=channel, direction="out", content=preview["body"], created_at=to_utc(now)
    )
    try:
        if channel == Channel.EMAIL:
            interaction.external_id = email_sender.send_email(
                preview["to"], preview["subject"], preview["body"], preview["unsubscribe_url"]
            )
        else:
            interaction.external_id = whatsapp.send_template(
                preview["to"], preview["template_name"], preview["language"], preview["params"]
            )
        interaction.status = "sent"
        contact.attempts += 1
        contact.last_contacted_at = to_utc(now)
        if contact.status in (ContactStatus.NOVO, ContactStatus.CONTATO_POSTERIOR):
            contact.status = ContactStatus.CONTATADO
            contact.follow_up_at = None
        result.sent = True
    except Exception as exc:  # noqa: BLE001 - registra qualquer falha de envio
        log.exception("Falha ao enviar para contato %s", contact.id)
        interaction.status = "failed"
        interaction.error = str(exc)[:1000]
        result.error = interaction.error
    db.add(interaction)
    db.commit()
    result.interaction_id = interaction.id
    return result


def send_batch(db: Session, template: MessageTemplate, limit: int, *, dry_run: bool = False) -> list[SendResult]:
    results: list[SendResult] = []
    for contact in queue(db, template.channel, limit=limit * 3):
        if len([r for r in results if r.sent or r.status == "pending" or (r.dry_run and not r.reasons)]) >= limit:
            break
        result = send_prospecting(db, contact, template, dry_run=dry_run)
        results.append(result)
        # Limite diário ou horário comercial valem para todos: para o lote.
        if any("limite diário" in r or "horário comercial" in r for r in result.reasons):
            break
    return results


def send_reply(db: Session, contact: Contact, channel: str, text: str, subject: str | None = None) -> SendResult:
    """Resposta escrita ou aprovada por uma pessoa (pode ser a sugestão da IA, revisada)."""
    now = _now()
    if channel == Channel.WHATSAPP and get_settings().whatsapp_dispatch == "n8n":
        from app.services.whatsapp_n8n import create_reply_request

        interaction, reasons = create_reply_request(db, contact, text, now)
        return SendResult(
            contact_id=contact.id,
            sent=False,
            reasons=reasons,
            interaction_id=interaction.id if interaction else None,
            status=interaction.status if interaction else None,
        )
    reasons = check_can_send(db, contact, channel, None, now, is_reply=True)
    # Responder a quem respondeu é permitido mesmo sem opt-in prévio, mas nunca a quem pediu para sair.
    reasons = [r for r in reasons if "autorização registrada" not in r]
    result = SendResult(contact_id=contact.id, sent=False, reasons=reasons)
    if reasons:
        return result

    interaction = Interaction(contact_id=contact.id, channel=channel, direction="out", content=text, created_at=to_utc(now))
    try:
        if channel == Channel.EMAIL:
            ctx = templating.build_context(contact, now)
            body = text + templating.email_footer(ctx)
            interaction.content = body
            interaction.external_id = email_sender.send_email(
                contact.email, subject or f"Re: conversa com {contact.office_name}", body, ctx["link_descadastro"]
            )
        else:
            interaction.external_id = whatsapp.send_text(contact.phone, text)
        interaction.status = "sent"
        result.sent = True
    except Exception as exc:  # noqa: BLE001
        log.exception("Falha ao responder contato %s", contact.id)
        interaction.status = "failed"
        interaction.error = str(exc)[:1000]
        result.error = interaction.error
    db.add(interaction)
    db.commit()
    result.interaction_id = interaction.id
    return result


def _parse_date(value: str | None, tz) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = datetime.combine(date.fromisoformat(value[:10]), time(9, 0))
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def mark_opted_out(db: Session, contact: Contact, reason: str) -> None:
    contact.do_not_contact = True
    contact.email_opt_out = True
    contact.whatsapp_opt_in = False
    contact.status = ContactStatus.DESCADASTRADO if reason == "descadastro" else ContactStatus.RECUSOU
    contact.follow_up_at = None
    suppress(db, contact.phone, contact.email, reason=reason)
    # Pedidos de WhatsApp ainda não liberados para o n8n param aqui.
    from app.services.whatsapp_n8n import cancel_pending

    cancel_pending(db, contact_id=contact.id, reason=f"contato: {reason}")


def handle_inbound(
    db: Session, contact: Contact, channel: str, text: str, external_id: str | None = None
) -> Interaction | None:
    """Registra a resposta, aplica descadastro/recusa e pede a análise da IA."""
    if external_id and db.scalar(select(Interaction.id).where(Interaction.external_id == external_id)):
        return None  # webhook repetido

    now = _now()
    interaction = Interaction(
        contact_id=contact.id,
        channel=channel,
        direction="in",
        status="received",
        content=text,
        external_id=external_id,
        created_at=to_utc(now),
    )
    db.add(interaction)
    contact.last_inbound_at = to_utc(now)

    # 1) Regras determinísticas: valem mesmo com a IA desligada ou fora do ar.
    if is_opt_out_message(text):
        mark_opted_out(db, contact, "descadastro")
        interaction.ai_intent = "descadastro"
        interaction.ai_summary = "Pedido de descadastro detectado por regra fixa."
        db.commit()
        return interaction
    if is_refusal_message(text):
        mark_opted_out(db, contact, "recusa")
        interaction.ai_intent = "recusa"
        interaction.ai_summary = "Recusa detectada por regra fixa."
        db.commit()
        return interaction

    if contact.status in BLOCKED_STATUSES:
        db.commit()
        return interaction

    # 2) IA: classifica e sugere, sem enviar nada.
    last_out = db.scalar(
        select(Interaction.content)
        .where(Interaction.contact_id == contact.id, Interaction.direction == "out")
        .order_by(Interaction.created_at.desc())
    )
    slots = [format_slot(s) for s in suggest_slots(db, now)]
    analysis = ai.analyze_reply(contact.office_name, text, now.isoformat(), slots, last_out)

    if analysis is None:
        contact.status = ContactStatus.RESPONDEU
        interaction.ai_summary = "Sem análise automática: revisar manualmente."
        db.commit()
        return interaction

    interaction.ai_intent = analysis.intent
    interaction.ai_summary = analysis.summary
    interaction.ai_suggested_reply = analysis.suggested_reply

    if analysis.intent in ("recusa", "descadastro"):
        mark_opted_out(db, contact, analysis.intent)
    elif analysis.intent == "contato_posterior":
        contact.status = ContactStatus.CONTATO_POSTERIOR
        contact.follow_up_at = to_utc(_parse_date(analysis.follow_up_date, now.tzinfo))
    elif analysis.intent in ("interessado", "agendar_reuniao"):
        contact.status = ContactStatus.INTERESSADO
        if analysis.proposed_datetime:
            interaction.ai_summary = f"{analysis.summary} (horário proposto: {analysis.proposed_datetime})"
    else:
        contact.status = ContactStatus.RESPONDEU
    db.commit()
    return interaction
