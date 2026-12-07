"""WhatsApp executado pelo n8n.

O backend decide se uma mensagem pode sair (regras, autorização, pausa) e guarda
o histórico. O n8n fala com a Meta: confere o template, envia, recebe webhooks e
devolve os resultados para as rotas de app/routers/whatsapp.py.

Ciclo de um pedido (Interaction.status):
    pending ──preflight──► processing ──resultado──► sent | simulated | failed | blocked
       │                                               sent ──webhook──► delivered ──► read
       ├─ pausa: continua pending (reenviado ao retomar)
       └─ cancelamento/descadastro: cancelled
"""

import json
import logging
import re
import uuid
from datetime import datetime

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import templating
from app.config import get_settings
from app.models import (
    IN_FLIGHT_STATUSES,
    OUT_STATUS_RANK,
    AppSetting,
    AutomationEvent,
    Campaign,
    CampaignStatus,
    Channel,
    Contact,
    ContactStatus,
    Interaction,
    MessageTemplate,
    to_utc,
    utcnow,
)
from app.services.policy import check_can_send

log = logging.getLogger(__name__)

SECRET_PATTERN = re.compile(r"(Bearer\s+|access_token=|\"access_token\"\s*:\s*\")[A-Za-z0-9._\-]+", re.IGNORECASE)


def sanitize(text: str | None, limit: int = 1000) -> str | None:
    """Remove qualquer coisa parecida com token antes de gravar ou devolver."""
    if text is None:
        return None
    return SECRET_PATTERN.sub(r"\1[oculto]", str(text))[:limit]


def _now() -> datetime:
    return datetime.now(get_settings().tz)


# ---------- configurações em tempo de execução ----------

def get_setting(db: Session, key: str, default: str | None = None) -> str | None:
    row = db.get(AppSetting, key)
    return row.value if row else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))


def is_paused(db: Session) -> bool:
    return get_setting(db, "whatsapp_paused", "false") == "true"


def log_event(
    db: Session, workflow: str, event: str, outcome: str, request_key: str | None = None, detail: str | None = None
) -> None:
    db.add(AutomationEvent(workflow=workflow, event=event, outcome=outcome, request_key=request_key, detail=sanitize(detail)))


# ---------- comunicação com o n8n ----------

def dispatch_to_n8n(request_key: str) -> tuple[bool, str | None]:
    """Avisa o n8n de que há um pedido. Só o identificador viaja; o resto o n8n busca no preflight."""
    s = get_settings()
    if not s.n8n_whatsapp_send_url or not s.n8n_webhook_token:
        return False, "N8N_WHATSAPP_SEND_URL ou N8N_WEBHOOK_TOKEN não configurados"
    last_error = None
    for _ in range(2):
        try:
            with httpx.Client(timeout=10) as client:
                r = client.post(
                    s.n8n_whatsapp_send_url,
                    json={"request_key": request_key},
                    headers={"X-MERVA-Token": s.n8n_webhook_token},
                )
            if r.status_code < 300:
                return True, None
            last_error = f"n8n respondeu HTTP {r.status_code}"
        except httpx.HTTPError as exc:
            last_error = f"n8n indisponível: {exc.__class__.__name__}"
    return False, last_error


# ---------- pedidos de envio ----------

def _effective_dry_run(requested: bool | None, campaign: Campaign | None) -> bool:
    if get_settings().whatsapp_dry_run:
        return True
    if requested is not None:
        return requested
    return campaign.dry_run if campaign else True


def create_request(
    db: Session,
    contact: Contact,
    template: MessageTemplate,
    *,
    campaign: Campaign | None = None,
    dry_run: bool | None = None,
    now: datetime | None = None,
) -> tuple[Interaction | None, list[str]]:
    now = now or _now()
    reasons = check_can_send(db, contact, Channel.WHATSAPP, template, now)
    if campaign and campaign.status == CampaignStatus.CANCELADA:
        reasons.append("campanha cancelada")
    duplicate = db.scalar(
        select(Interaction.id).where(
            Interaction.contact_id == contact.id,
            Interaction.template_id == template.id,
            Interaction.channel == Channel.WHATSAPP,
            Interaction.status.in_(IN_FLIGHT_STATUSES),
        )
    )
    if duplicate:
        reasons.append("já existe um pedido pendente para este contato e template")
    if reasons:
        log_event(db, "envio", "pedido_recusado", "blocked", detail=f"contato {contact.id}: " + "; ".join(reasons))
        db.commit()
        return None, reasons

    ctx = templating.build_context(contact, now)
    interaction = Interaction(
        contact_id=contact.id,
        channel=Channel.WHATSAPP,
        direction="out",
        status="pending",
        content=templating.render(template.body, ctx),
        request_key=str(uuid.uuid4()),
        template_id=template.id,
        campaign_id=campaign.id if campaign else None,
        dry_run=_effective_dry_run(dry_run, campaign),
        created_at=to_utc(now),
        status_updated_at=to_utc(now),
    )
    db.add(interaction)
    db.commit()
    _dispatch(db, interaction)
    return interaction, []


def _reply_reasons(db: Session, contact: Contact, now: datetime, exclude_interaction_id: int | None = None) -> list[str]:
    reasons = check_can_send(db, contact, Channel.WHATSAPP, None, now, is_reply=True,
                             exclude_interaction_id=exclude_interaction_id)
    # Responder a quem escreveu é permitido sem opt-in prévio, mas nunca a quem pediu para sair.
    return [r for r in reasons if "autorização registrada" not in r]


def create_reply_request(
    db: Session, contact: Contact, text: str, now: datetime | None = None
) -> tuple[Interaction | None, list[str]]:
    """Resposta aprovada por uma pessoa: texto livre, só dentro da janela de 24h."""
    now = now or _now()
    reasons = _reply_reasons(db, contact, now)
    if reasons:
        log_event(db, "envio", "resposta_recusada", "blocked", detail=f"contato {contact.id}: " + "; ".join(reasons))
        db.commit()
        return None, reasons
    interaction = Interaction(
        contact_id=contact.id,
        channel=Channel.WHATSAPP,
        direction="out",
        status="pending",
        content=text,
        request_key=str(uuid.uuid4()),
        dry_run=get_settings().whatsapp_dry_run,
        created_at=to_utc(now),
        status_updated_at=to_utc(now),
    )
    db.add(interaction)
    db.commit()
    _dispatch(db, interaction)
    return interaction, []


def _dispatch(db: Session, interaction: Interaction) -> None:
    if is_paused(db):
        log_event(db, "envio", "aguardando_retomada", "deferred", interaction.request_key, "automação pausada")
        db.commit()
        return
    ok, error = dispatch_to_n8n(interaction.request_key)
    if ok:
        log_event(db, "envio", "pedido_enviado_ao_n8n", "ok", interaction.request_key)
    else:
        # Continua pending: pode ser reenviado em /resume ou /redispatch.
        interaction.error = sanitize(error)
        log_event(db, "envio", "n8n_indisponivel", "failed", interaction.request_key, error)
    db.commit()


def preflight(db: Session, request_key: str, now: datetime | None = None) -> dict:
    """Chamado pelo n8n antes de enviar. Libera cada pedido uma única vez."""
    s = get_settings()
    now = now or _now()
    interaction = db.scalar(select(Interaction).where(Interaction.request_key == request_key))
    if interaction is None:
        return {"allowed": False, "reasons": ["pedido não encontrado"]}
    if interaction.status != "pending":
        log_event(db, "envio", "preflight_duplicado", "blocked", request_key, f"status atual: {interaction.status}")
        db.commit()
        return {"allowed": False, "duplicate": True, "reasons": [f"pedido já está '{interaction.status}'"]}

    contact = db.get(Contact, interaction.contact_id)
    template = db.get(MessageTemplate, interaction.template_id) if interaction.template_id else None
    campaign = db.get(Campaign, interaction.campaign_id) if interaction.campaign_id else None

    if campaign and campaign.status == CampaignStatus.CANCELADA:
        _set_status(interaction, "cancelled", now, "campanha cancelada")
        log_event(db, "envio", "preflight", "blocked", request_key, "campanha cancelada")
        db.commit()
        return {"allowed": False, "reasons": ["campanha cancelada"]}

    paused_reasons = []
    if is_paused(db):
        paused_reasons.append("automação pausada")
    if campaign and campaign.status == CampaignStatus.PAUSADA:
        paused_reasons.append("campanha pausada")
    if paused_reasons:
        log_event(db, "envio", "preflight", "deferred", request_key, "; ".join(paused_reasons))
        db.commit()
        return {"allowed": False, "deferred": True, "reasons": paused_reasons}

    is_reply = template is None
    if is_reply:
        reasons = _reply_reasons(db, contact, now, exclude_interaction_id=interaction.id)
    else:
        reasons = check_can_send(db, contact, Channel.WHATSAPP, template, now, exclude_interaction_id=interaction.id)
    if reasons:
        _set_status(interaction, "blocked", now, "; ".join(reasons))
        log_event(db, "envio", "preflight", "blocked", request_key, "; ".join(reasons))
        db.commit()
        return {"allowed": False, "reasons": reasons}

    _set_status(interaction, "processing", now)
    log_event(db, "envio", "preflight", "ok", request_key)
    db.commit()
    base = {
        "allowed": True,
        "request_key": request_key,
        "contact_id": contact.id,
        "to": contact.phone.lstrip("+"),
        "dry_run": bool(interaction.dry_run) or s.whatsapp_dry_run,
    }
    if is_reply:
        return base | {"type": "text", "body": interaction.content}
    ctx = templating.build_context(contact, now)
    names = [n.strip() for n in (template.whatsapp_params or "").split(",") if n.strip()]
    return base | {
        "type": "template",
        "template_name": template.whatsapp_template_name,
        "language": template.whatsapp_language or "pt_BR",
        "params": [ctx.get(n, "") for n in names],
    }


def _set_status(interaction: Interaction, status: str, now: datetime, error: str | None = None) -> None:
    interaction.status = status
    interaction.status_updated_at = to_utc(now)
    if error is not None:
        interaction.error = sanitize(error)


def record_result(
    db: Session,
    request_key: str,
    outcome: str,
    message_id: str | None = None,
    error: str | None = None,
    http_status: int | None = None,
    attempts: int | None = None,
) -> tuple[bool, str]:
    now = _now()
    interaction = db.scalar(select(Interaction).where(Interaction.request_key == request_key))
    if interaction is None:
        return False, "pedido não encontrado"
    if interaction.status != "processing":
        return False, f"pedido está '{interaction.status}', resultado ignorado"

    detail_parts = [p for p in (f"HTTP {http_status}" if http_status else None,
                                f"{attempts} tentativa(s)" if attempts else None, error) if p]
    detail = "; ".join(detail_parts) or None

    if outcome == "sent":
        if not message_id:
            return False, "resultado 'sent' sem message_id"
        interaction.external_id = message_id
        _set_status(interaction, "sent", now)
        if interaction.template_id is not None:  # prospecção conta tentativa; resposta aprovada não
            contact = db.get(Contact, interaction.contact_id)
            contact.attempts += 1
            contact.last_contacted_at = to_utc(now)
            if contact.status in (ContactStatus.NOVO, ContactStatus.CONTATO_POSTERIOR):
                contact.status = ContactStatus.CONTATADO
                contact.follow_up_at = None
        log_event(db, "envio", "enviado", "ok", request_key, detail)
    elif outcome == "simulated":
        _set_status(interaction, "simulated", now, "simulação: nada foi enviado")
        log_event(db, "envio", "simulado", "simulated", request_key, detail)
    elif outcome in ("failed", "blocked"):
        _set_status(interaction, outcome, now, error or detail or outcome)
        log_event(db, "envio", "falha" if outcome == "failed" else "bloqueado", outcome, request_key, detail)
    else:
        return False, f"resultado desconhecido: {outcome}"
    db.commit()
    return True, interaction.status


def redispatch_pending(db: Session, campaign_id: int | None = None) -> int:
    stmt = select(Interaction).where(Interaction.status == "pending", Interaction.channel == Channel.WHATSAPP)
    if campaign_id is not None:
        stmt = stmt.where(Interaction.campaign_id == campaign_id)
    pending = list(db.scalars(stmt))
    for interaction in pending:
        _dispatch(db, interaction)
    return len(pending)


def cancel_pending(db: Session, *, contact_id: int | None = None, campaign_id: int | None = None, reason: str) -> int:
    stmt = update(Interaction).where(Interaction.status == "pending")
    if contact_id is not None:
        stmt = stmt.where(Interaction.contact_id == contact_id)
    if campaign_id is not None:
        stmt = stmt.where(Interaction.campaign_id == campaign_id)
    result = db.execute(stmt.values(status="cancelled", error=reason, status_updated_at=utcnow()))
    return result.rowcount or 0


# ---------- campanhas ----------

def run_campaign(db: Session, campaign: Campaign, limit: int) -> dict:
    from app.services.outreach import queue  # import local: evita ciclo

    if campaign.status != CampaignStatus.ATIVA:
        return {"created": 0, "blocked": [], "detail": f"campanha está '{campaign.status}'"}
    created, blocked = 0, []
    for contact in queue(db, Channel.WHATSAPP, limit=limit * 3):
        if created >= limit:
            break
        interaction, reasons = create_request(db, contact, campaign.template, campaign=campaign)
        if interaction:
            created += 1
        else:
            blocked.append({"contact_id": contact.id, "reasons": reasons})
            if any("limite diário" in r or "horário comercial" in r or "pausad" in r for r in reasons):
                break
    return {"created": created, "blocked": blocked}


# ---------- eventos da Meta ----------

def apply_status(db: Session, message_id: str, status: str, error: str | None) -> bool:
    interaction = db.scalar(select(Interaction).where(Interaction.external_id == message_id, Interaction.direction == "out"))
    if interaction is None:
        return False
    if status == "failed":
        _set_status(interaction, "failed", _now(), error or "falha informada pela Meta")
        return True
    current = OUT_STATUS_RANK.get(interaction.status, -1)
    if OUT_STATUS_RANK.get(status, -1) > current:  # nunca regride (read não volta para delivered)
        _set_status(interaction, status, _now())
    return True


def process_meta_payload(db: Session, payload: dict) -> dict:
    """Trata o corpo de um webhook da Meta (já com assinatura validada)."""
    from app.importer import normalize_phone
    from app.services import whatsapp
    from app.services.outreach import handle_inbound

    messages, statuses = whatsapp.parse_webhook(payload)
    summary = {"messages": 0, "duplicates": 0, "statuses": 0, "unknown_statuses": 0}

    for st in statuses:
        if apply_status(db, st.message_id, st.status, st.error):
            summary["statuses"] += 1
        else:
            summary["unknown_statuses"] += 1
    db.commit()

    for msg in messages:
        phone = normalize_phone(msg.wa_id)
        contact = db.scalar(select(Contact).where(Contact.phone == phone)) if phone else None
        if contact is None:
            # Alguém escreveu sem estar na base: registra para atendimento, sem prospectar.
            contact = Contact(
                office_name=msg.profile_name or f"Contato WhatsApp {msg.wa_id[-4:]}",
                phone=phone,
                status=ContactStatus.RESPONDEU,
                notes="Criado a partir de mensagem recebida no WhatsApp.",
            )
            db.add(contact)
            db.flush()
        if handle_inbound(db, contact, Channel.WHATSAPP, msg.text, msg.message_id) is None:
            summary["duplicates"] += 1
        else:
            summary["messages"] += 1

    log_event(db, "webhook", "evento_meta", "ok", detail=json.dumps(summary))
    db.commit()
    return summary


# ---------- sincronização (n8n → backend) ----------

def sync_templates(db: Session, templates: list[dict]) -> dict:
    now = utcnow()
    updated, unknown = 0, []
    for t in templates:
        name, language = t.get("name"), t.get("language")
        rows = list(db.scalars(select(MessageTemplate).where(MessageTemplate.whatsapp_template_name == name)))
        rows = [r for r in rows if not language or (r.whatsapp_language or "pt_BR") == language]
        if not rows:
            unknown.append(name)
        for row in rows:
            row.whatsapp_status = (t.get("status") or "").upper() or None
            row.whatsapp_category = t.get("category")
            row.whatsapp_status_checked_at = now
            updated += 1
    log_event(db, "sincronizacao", "templates", "ok", detail=f"{updated} atualizado(s); fora da base: {len(unknown)}")
    db.commit()
    return {"updated": updated, "not_in_system": unknown}


def set_connection(db: Session, info: dict) -> None:
    info = {k: info.get(k) for k in ("ok", "display_phone_number", "verified_name", "quality_rating", "messaging_limit_tier", "error")}
    info["error"] = sanitize(info.get("error"), 300)
    info["checked_at"] = utcnow().isoformat()
    set_setting(db, "whatsapp_connection", json.dumps(info))
    log_event(db, "sincronizacao", "conexao", "ok" if info.get("ok") else "failed", detail=info.get("error"))
    db.commit()


def connection(db: Session) -> dict | None:
    raw = get_setting(db, "whatsapp_connection")
    return json.loads(raw) if raw else None
