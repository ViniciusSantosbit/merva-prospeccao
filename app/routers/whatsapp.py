"""Rotas da integração WhatsApp + n8n.

- Painel e sistema principal: pedir envio, consultar resultado, histórico, pausar/retomar, status.
- n8n: preflight, resultado do envio, eventos da Meta, sincronização de templates e conexão.
Todas exigem X-API-Key. A rota de eventos exige também a assinatura da Meta.
"""

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import (
    SENT_STATUSES,
    AutomationEvent,
    Channel,
    Contact,
    Interaction,
    MessageTemplate,
)
from app.security import require_api_key, verify_meta_signature
from app.services import whatsapp_n8n as wa

router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"], dependencies=[Depends(require_api_key)])
automation_router = APIRouter(prefix="/api/automation", tags=["whatsapp"], dependencies=[Depends(require_api_key)])


class RequestIn(BaseModel):
    contact_id: int
    template_id: int
    dry_run: bool | None = None  # None: segue a configuração (padrão: simulação)


class ResultIn(BaseModel):
    outcome: Literal["sent", "failed", "blocked", "simulated"]
    message_id: str | None = None
    error: str | None = Field(default=None, max_length=2000)
    http_status: int | None = None
    attempts: int | None = None


class TemplateStatus(BaseModel):
    name: str
    language: str | None = None
    status: str | None = None
    category: str | None = None


class TemplatesSyncIn(BaseModel):
    templates: list[TemplateStatus]


class ConnectionIn(BaseModel):
    ok: bool
    display_phone_number: str | None = None
    verified_name: str | None = None
    quality_rating: str | None = None
    messaging_limit_tier: str | None = None
    error: str | None = None


class AutomationEventIn(BaseModel):
    workflow: str = Field(max_length=60)
    event: str = Field(max_length=60)
    outcome: Literal["ok", "failed", "blocked", "deferred", "simulated"]
    request_key: str | None = None
    detail: str | None = Field(default=None, max_length=2000)


def _request_out(i: Interaction) -> dict:
    return {
        "request_key": i.request_key,
        "interaction_id": i.id,
        "contact_id": i.contact_id,
        "campaign_id": i.campaign_id,
        "template_id": i.template_id,
        "status": i.status,
        "dry_run": i.dry_run,
        "message_id": i.external_id,
        "error": i.error,
        "created_at": i.created_at,
        "status_updated_at": i.status_updated_at,
    }


# ---------- sistema principal / painel ----------

@router.post("/requests")
def request_send(body: RequestIn, db: Session = Depends(get_db)):
    """Pede o envio de um template a um contato. O n8n executa; o backend valida antes e depois."""
    contact = db.get(Contact, body.contact_id)
    template = db.get(MessageTemplate, body.template_id)
    if not contact or not template:
        raise HTTPException(404, "Contato ou template não encontrado")
    interaction, reasons = wa.create_request(db, contact, template, dry_run=body.dry_run)
    if interaction is None:
        return {"accepted": False, "reasons": reasons}
    return {"accepted": True} | _request_out(interaction)


@router.get("/requests/{request_key}")
def get_request(request_key: str, db: Session = Depends(get_db)):
    interaction = db.scalar(select(Interaction).where(Interaction.request_key == request_key))
    if not interaction:
        raise HTTPException(404, "Pedido não encontrado")
    return _request_out(interaction)


@router.post("/requests/{request_key}/redispatch")
def redispatch(request_key: str, db: Session = Depends(get_db)):
    """Reenvia ao n8n um pedido que ficou pendente (ex.: n8n estava fora do ar)."""
    interaction = db.scalar(select(Interaction).where(Interaction.request_key == request_key))
    if not interaction:
        raise HTTPException(404, "Pedido não encontrado")
    if interaction.status != "pending":
        raise HTTPException(409, f"Pedido está '{interaction.status}'")
    wa._dispatch(db, interaction)
    return _request_out(interaction)


@router.get("/conversations/{contact_id}")
def conversation(contact_id: int, db: Session = Depends(get_db)):
    if not db.get(Contact, contact_id):
        raise HTTPException(404, "Contato não encontrado")
    rows = db.scalars(
        select(Interaction)
        .where(Interaction.contact_id == contact_id, Interaction.channel == Channel.WHATSAPP)
        .order_by(Interaction.created_at)
    )
    return [
        {
            "direction": i.direction,
            "status": i.status,
            "content": i.content,
            "created_at": i.created_at,
            "status_updated_at": i.status_updated_at,
            "error": i.error,
            "ai_intent": i.ai_intent,
            "ai_summary": i.ai_summary,
            "ai_suggested_reply": i.ai_suggested_reply,
        }
        for i in rows
    ]


@router.post("/automation/pause")
def pause(db: Session = Depends(get_db)):
    wa.set_setting(db, "whatsapp_paused", "true")
    wa.log_event(db, "controle", "pausa_global", "ok")
    db.commit()
    return {"paused": True}


@router.post("/automation/resume")
def resume(db: Session = Depends(get_db)):
    wa.set_setting(db, "whatsapp_paused", "false")
    wa.log_event(db, "controle", "retomada_global", "ok")
    db.commit()
    return {"paused": False, "redispatched": wa.redispatch_pending(db)}


@router.get("/status")
def status(db: Session = Depends(get_db)):
    """Tudo o que a seção WhatsApp do painel mostra."""
    s = get_settings()

    def count_out(*statuses: str) -> int:
        return db.scalar(
            select(func.count(Interaction.id)).where(
                Interaction.channel == Channel.WHATSAPP,
                Interaction.direction == "out",
                Interaction.status.in_(statuses),
            )
        ) or 0

    received = db.scalar(
        select(func.count(Interaction.id)).where(
            Interaction.channel == Channel.WHATSAPP, Interaction.direction == "in", Interaction.status == "received"
        )
    ) or 0
    authorized = db.scalar(
        select(func.count(Contact.id)).where(Contact.whatsapp_opt_in.is_(True), Contact.do_not_contact.is_(False))
    ) or 0
    blocked = db.scalar(select(func.count(Contact.id)).where(Contact.do_not_contact.is_(True))) or 0

    templates = [
        {
            "id": t.id,
            "name": t.name,
            "meta_name": t.whatsapp_template_name,
            "language": t.whatsapp_language,
            "status": t.whatsapp_status or "não sincronizado",
            "category": t.whatsapp_category,
            "checked_at": t.whatsapp_status_checked_at,
            "active": t.active,
        }
        for t in db.scalars(select(MessageTemplate).where(MessageTemplate.channel == Channel.WHATSAPP))
    ]
    events = [
        {
            "created_at": e.created_at,
            "workflow": e.workflow,
            "event": e.event,
            "outcome": e.outcome,
            "request_key": e.request_key,
            "detail": e.detail,
        }
        for e in db.scalars(select(AutomationEvent).order_by(AutomationEvent.id.desc()).limit(30))
    ]
    return {
        "enabled": s.whatsapp_enabled,
        "dispatch": s.whatsapp_dispatch,
        "dry_run": s.whatsapp_dry_run,
        "paused": wa.is_paused(db),
        "connection": wa.connection(db),
        "templates": templates,
        "counts": {
            "pending": count_out("pending", "processing"),
            "sent": count_out(*SENT_STATUSES),
            "delivered": count_out("delivered", "read"),
            "read": count_out("read"),
            "failed": count_out("failed"),
            "blocked": count_out("blocked"),
            "simulated": count_out("simulated"),
            "received": received,
            "authorized_contacts": authorized,
            "blocked_contacts": blocked,
        },
        "events": events,
    }


# ---------- chamadas do n8n ----------

@router.post("/requests/{request_key}/preflight")
def preflight(request_key: str, db: Session = Depends(get_db)):
    return wa.preflight(db, request_key)


@router.post("/requests/{request_key}/result")
def result(request_key: str, body: ResultIn, db: Session = Depends(get_db)):
    ok, detail = wa.record_result(
        db, request_key, body.outcome, body.message_id, body.error, body.http_status, body.attempts
    )
    if not ok:
        raise HTTPException(409, detail)
    return {"ok": True, "status": detail}


@router.post("/events")
async def meta_events(request: Request, db: Session = Depends(get_db)):
    """Webhook da Meta repassado pelo n8n com o corpo original. A assinatura é conferida de novo aqui."""
    raw = await request.body()
    if not verify_meta_signature(raw, request.headers.get("X-Hub-Signature-256"), get_settings().whatsapp_app_secret):
        wa.log_event(db, "webhook", "assinatura_invalida", "blocked")
        db.commit()
        raise HTTPException(401, "Assinatura inválida")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "JSON inválido") from exc
    return wa.process_meta_payload(db, payload)


@router.post("/templates/sync")
def templates_sync(body: TemplatesSyncIn, db: Session = Depends(get_db)):
    return wa.sync_templates(db, [t.model_dump() for t in body.templates])


@router.post("/connection")
def connection_update(body: ConnectionIn, db: Session = Depends(get_db)):
    wa.set_connection(db, body.model_dump())
    return {"ok": True}


@automation_router.post("/events")
def automation_event(body: AutomationEventIn, db: Session = Depends(get_db)):
    """Erros e marcos que o próprio n8n quer registrar no histórico."""
    wa.log_event(db, body.workflow, body.event, body.outcome, body.request_key, body.detail)
    db.commit()
    return {"ok": True}
