from datetime import datetime

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db import get_db
from app.importer import import_contacts
from app.models import Contact, ContactStatus, Interaction, to_utc, utcnow
from app.security import require_api_key
from app.services.outreach import mark_opted_out
from app.services.suppression import suppress

router = APIRouter(prefix="/api/contacts", tags=["contatos"], dependencies=[Depends(require_api_key)])

MAX_UPLOAD_BYTES = 5 * 1024 * 1024


class ContactOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    office_name: str
    phone: str | None
    email: str | None
    responsible: str | None
    segment: str | None
    priority: int
    status: str
    do_not_contact: bool
    email_opt_out: bool
    whatsapp_opt_in: bool
    whatsapp_opt_in_source: str | None
    attempts: int
    last_contacted_at: datetime | None
    follow_up_at: datetime | None
    notes: str | None


class InteractionOut(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    channel: str
    direction: str
    status: str
    content: str | None
    error: str | None
    ai_intent: str | None
    ai_summary: str | None
    ai_suggested_reply: str | None
    created_at: datetime


class ContactDetail(ContactOut):
    interactions: list[InteractionOut]


class ContactPatch(BaseModel):
    status: ContactStatus | None = None
    responsible: str | None = None
    priority: int | None = None
    notes: str | None = None
    follow_up_at: datetime | None = None


class ConsentIn(BaseModel):
    source: str = Field(min_length=10, description="Como e quando o contato autorizou (ex.: 'respondeu ao e-mail em 07/12 autorizando WhatsApp')")


@router.post("/import")
async def upload_contacts(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "Arquivo maior que 5 MB")
    try:
        report = import_contacts(db, file.filename or "", content)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return report.__dict__


@router.get("", response_model=list[ContactOut])
def list_contacts(
    status: ContactStatus | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
):
    stmt = select(Contact)
    if status:
        stmt = stmt.where(Contact.status == status)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Contact.office_name.ilike(like), Contact.email.ilike(like), Contact.phone.ilike(like)))
    return list(db.scalars(stmt.order_by(Contact.priority, Contact.id).offset(offset).limit(min(limit, 500))))


@router.get("/count")
def count_contacts(db: Session = Depends(get_db)):
    return {"total": db.scalar(select(func.count(Contact.id)))}


def _get(db: Session, contact_id: int) -> Contact:
    contact = db.get(Contact, contact_id)
    if not contact:
        raise HTTPException(404, "Contato não encontrado")
    return contact


@router.get("/{contact_id}", response_model=ContactDetail)
def get_contact(contact_id: int, db: Session = Depends(get_db)):
    return _get(db, contact_id)


@router.patch("/{contact_id}", response_model=ContactOut)
def update_contact(contact_id: int, patch: ContactPatch, db: Session = Depends(get_db)):
    contact = _get(db, contact_id)
    data = patch.model_dump(exclude_unset=True)
    if data.get("status") in (ContactStatus.RECUSOU, ContactStatus.DESCADASTRADO):
        mark_opted_out(db, contact, "descadastro" if data["status"] == ContactStatus.DESCADASTRADO else "recusa")
        data.pop("status")
    if "follow_up_at" in data:
        data["follow_up_at"] = to_utc(data["follow_up_at"])
    for key, value in data.items():
        setattr(contact, key, value)
    db.commit()
    return contact


@router.post("/{contact_id}/whatsapp-consent", response_model=ContactOut)
def record_whatsapp_consent(contact_id: int, body: ConsentIn, db: Session = Depends(get_db)):
    """Registra a autorização do contato para receber WhatsApp, com a origem."""
    contact = _get(db, contact_id)
    if contact.do_not_contact:
        raise HTTPException(409, "Contato pediu para não ser contatado")
    contact.whatsapp_opt_in = True
    contact.whatsapp_opt_in_at = utcnow()
    contact.whatsapp_opt_in_source = body.source
    db.add(Interaction(contact_id=contact.id, channel="whatsapp", direction="note", status="note",
                       content=f"[consentimento registrado] {body.source}"))
    db.commit()
    return contact


@router.delete("/{contact_id}", status_code=204)
def delete_contact(contact_id: int, db: Session = Depends(get_db)):
    """Apaga os dados do contato (LGPD) e mantém só o hash na lista de supressão."""
    contact = _get(db, contact_id)
    suppress(db, contact.phone, contact.email, reason="exclusao")
    db.delete(contact)
    db.commit()
