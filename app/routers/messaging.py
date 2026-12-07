from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import templating
from app.db import get_db
from app.models import Channel, Contact, Interaction, MessageTemplate
from app.routers.contacts import ContactOut
from app.security import require_api_key
from app.services import outreach

router = APIRouter(prefix="/api", tags=["mensagens"], dependencies=[Depends(require_api_key)])


class TemplateIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    channel: Channel
    subject: str | None = None
    body: str = Field(min_length=10)
    whatsapp_template_name: str | None = None
    whatsapp_language: str | None = "pt_BR"
    whatsapp_params: str | None = None
    active: bool = True

    @model_validator(mode="after")
    def check(self):
        templating.validate(self.body)
        templating.validate(self.subject or "")
        if self.channel == Channel.EMAIL and not self.subject:
            raise ValueError("Template de e-mail precisa de assunto")
        if self.channel == Channel.WHATSAPP:
            if not self.whatsapp_template_name:
                raise ValueError("Template de WhatsApp precisa do nome do template aprovado pela Meta")
            unknown = {p.strip() for p in (self.whatsapp_params or "").split(",") if p.strip()} - templating.ALLOWED_FIELDS
            if unknown:
                raise ValueError(f"Parâmetros desconhecidos: {', '.join(sorted(unknown))}")
        return self


class TemplateOut(TemplateIn):
    model_config = {"from_attributes": True}
    id: int


class SendIn(BaseModel):
    template_id: int
    dry_run: bool = True  # padrão seguro: só mostra a prévia


class BatchIn(SendIn):
    limit: int = Field(default=5, ge=1, le=50)


class ReplyIn(BaseModel):
    channel: Channel
    text: str = Field(min_length=2)
    subject: str | None = None


@router.post("/templates", response_model=TemplateOut)
def create_template(body: TemplateIn, db: Session = Depends(get_db)):
    if db.scalar(select(MessageTemplate).where(MessageTemplate.name == body.name)):
        raise HTTPException(409, "Já existe um template com esse nome")
    template = MessageTemplate(**body.model_dump())
    db.add(template)
    db.commit()
    return template


@router.get("/templates", response_model=list[TemplateOut])
def list_templates(db: Session = Depends(get_db)):
    return list(db.scalars(select(MessageTemplate).order_by(MessageTemplate.id)))


@router.put("/templates/{template_id}", response_model=TemplateOut)
def update_template(template_id: int, body: TemplateIn, db: Session = Depends(get_db)):
    template = db.get(MessageTemplate, template_id)
    if not template:
        raise HTTPException(404, "Template não encontrado")
    for key, value in body.model_dump().items():
        setattr(template, key, value)
    db.commit()
    return template


def _template(db: Session, template_id: int) -> MessageTemplate:
    template = db.get(MessageTemplate, template_id)
    if not template:
        raise HTTPException(404, "Template não encontrado")
    return template


@router.get("/queue", response_model=list[ContactOut])
def get_queue(channel: Channel, limit: int = 20, db: Session = Depends(get_db)):
    return outreach.queue(db, channel, limit=min(limit, 200))


@router.post("/send/{contact_id}")
def send_one(contact_id: int, body: SendIn, db: Session = Depends(get_db)):
    contact = db.get(Contact, contact_id)
    if not contact:
        raise HTTPException(404, "Contato não encontrado")
    return outreach.send_prospecting(db, contact, _template(db, body.template_id), dry_run=body.dry_run).__dict__


@router.post("/send-batch")
def send_batch(body: BatchIn, db: Session = Depends(get_db)):
    results = outreach.send_batch(db, _template(db, body.template_id), body.limit, dry_run=body.dry_run)
    return {
        "dry_run": body.dry_run,
        "sent": sum(r.sent for r in results),
        "blocked": sum(bool(r.reasons) for r in results),
        "failed": sum(bool(r.error) for r in results),
        "results": [r.__dict__ for r in results],
    }


@router.post("/contacts/{contact_id}/reply")
def reply(contact_id: int, body: ReplyIn, db: Session = Depends(get_db)):
    """Envia uma resposta escrita ou revisada por uma pessoa."""
    contact = db.get(Contact, contact_id)
    if not contact:
        raise HTTPException(404, "Contato não encontrado")
    return outreach.send_reply(db, contact, body.channel, body.text, body.subject).__dict__


@router.get("/inbox")
def inbox(limit: int = 50, db: Session = Depends(get_db)):
    """Respostas recebidas, mais recentes primeiro, com a análise da IA."""
    rows = db.execute(
        select(Interaction, Contact)
        .join(Contact, Contact.id == Interaction.contact_id)
        .where(Interaction.direction == "in")
        .order_by(Interaction.created_at.desc())
        .limit(min(limit, 200))
    ).all()
    return [
        {
            "interaction_id": i.id,
            "contact_id": c.id,
            "office_name": c.office_name,
            "status": c.status,
            "channel": i.channel,
            "content": i.content,
            "ai_intent": i.ai_intent,
            "ai_summary": i.ai_summary,
            "ai_suggested_reply": i.ai_suggested_reply,
            "created_at": i.created_at,
        }
        for i, c in rows
    ]
