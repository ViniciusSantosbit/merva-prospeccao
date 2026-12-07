from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Campaign, CampaignStatus, Channel, Interaction, MessageTemplate
from app.security import require_api_key
from app.services import whatsapp_n8n as wa

router = APIRouter(prefix="/api/campaigns", tags=["campanhas"], dependencies=[Depends(require_api_key)])


class CampaignIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    template_id: int
    dry_run: bool = True


class RunIn(BaseModel):
    limit: int = Field(default=5, ge=1, le=50)


def _out(db: Session, c: Campaign) -> dict:
    counts = dict(
        db.execute(
            select(Interaction.status, func.count(Interaction.id))
            .where(Interaction.campaign_id == c.id)
            .group_by(Interaction.status)
        ).all()
    )
    return {
        "id": c.id,
        "name": c.name,
        "template_id": c.template_id,
        "status": c.status,
        "dry_run": c.dry_run,
        "created_at": c.created_at,
        "messages_by_status": counts,
    }


def _get(db: Session, campaign_id: int) -> Campaign:
    c = db.get(Campaign, campaign_id)
    if not c:
        raise HTTPException(404, "Campanha não encontrada")
    return c


@router.post("")
def create(body: CampaignIn, db: Session = Depends(get_db)):
    template = db.get(MessageTemplate, body.template_id)
    if not template or template.channel != Channel.WHATSAPP:
        raise HTTPException(400, "Informe um template de WhatsApp existente")
    if db.scalar(select(Campaign).where(Campaign.name == body.name)):
        raise HTTPException(409, "Já existe uma campanha com esse nome")
    c = Campaign(name=body.name, template_id=template.id, dry_run=body.dry_run)
    db.add(c)
    db.commit()
    return _out(db, c)


@router.get("")
def list_campaigns(db: Session = Depends(get_db)):
    return [_out(db, c) for c in db.scalars(select(Campaign).order_by(Campaign.id))]


@router.get("/{campaign_id}")
def get_campaign(campaign_id: int, db: Session = Depends(get_db)):
    return _out(db, _get(db, campaign_id))


@router.post("/{campaign_id}/run")
def run(campaign_id: int, body: RunIn, db: Session = Depends(get_db)):
    """Cria pedidos de envio para os próximos contatos autorizados da fila."""
    return wa.run_campaign(db, _get(db, campaign_id), body.limit)


@router.post("/{campaign_id}/pause")
def pause(campaign_id: int, db: Session = Depends(get_db)):
    c = _get(db, campaign_id)
    if c.status == CampaignStatus.CANCELADA:
        raise HTTPException(409, "Campanha cancelada")
    c.status = CampaignStatus.PAUSADA
    wa.log_event(db, "controle", f"campanha_{c.id}_pausada", "ok")
    db.commit()
    return _out(db, c)


@router.post("/{campaign_id}/resume")
def resume(campaign_id: int, db: Session = Depends(get_db)):
    c = _get(db, campaign_id)
    if c.status == CampaignStatus.CANCELADA:
        raise HTTPException(409, "Campanha cancelada")
    c.status = CampaignStatus.ATIVA
    wa.log_event(db, "controle", f"campanha_{c.id}_retomada", "ok")
    db.commit()
    redispatched = wa.redispatch_pending(db, campaign_id=c.id)
    return _out(db, c) | {"redispatched": redispatched}


@router.post("/{campaign_id}/cancel")
def cancel(campaign_id: int, db: Session = Depends(get_db)):
    c = _get(db, campaign_id)
    c.status = CampaignStatus.CANCELADA
    cancelled = wa.cancel_pending(db, campaign_id=c.id, reason="campanha cancelada")
    wa.log_event(db, "controle", f"campanha_{c.id}_cancelada", "ok", detail=f"{cancelled} pedido(s) cancelado(s)")
    db.commit()
    return _out(db, c) | {"cancelled_requests": cancelled}
