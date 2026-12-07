from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import Contact, ContactStatus, Meeting, from_db, to_utc
from app.security import require_api_key
from app.services.scheduling import format_slot, suggest_slots

router = APIRouter(prefix="/api/meetings", tags=["reuniões"], dependencies=[Depends(require_api_key)])


class MeetingIn(BaseModel):
    contact_id: int
    scheduled_for: datetime
    notes: str | None = None


class MeetingPatch(BaseModel):
    status: str | None = None  # confirmada | cancelada | realizada
    scheduled_for: datetime | None = None
    notes: str | None = None


def _out(m: Meeting) -> dict:
    local = from_db(m.scheduled_for).astimezone(get_settings().tz)
    return {
        "id": m.id,
        "contact_id": m.contact_id,
        "office_name": m.contact.office_name,
        "scheduled_for": local.isoformat(),
        "label": format_slot(local),
        "status": m.status,
        "notes": m.notes,
    }


@router.get("/slots")
def slots(db: Session = Depends(get_db)):
    now = datetime.now(get_settings().tz)
    return [{"datetime": s.isoformat(), "label": format_slot(s)} for s in suggest_slots(db, now)]


@router.get("")
def list_meetings(db: Session = Depends(get_db)):
    return [_out(m) for m in db.scalars(select(Meeting).order_by(Meeting.scheduled_for))]


@router.post("")
def create_meeting(body: MeetingIn, db: Session = Depends(get_db)):
    """Confirma uma reunião (decisão humana; a IA só sugere horários)."""
    contact = db.get(Contact, body.contact_id)
    if not contact:
        raise HTTPException(404, "Contato não encontrado")
    when = body.scheduled_for if body.scheduled_for.tzinfo else body.scheduled_for.replace(tzinfo=get_settings().tz)
    meeting = Meeting(contact_id=contact.id, scheduled_for=to_utc(when), notes=body.notes)
    contact.status = ContactStatus.REUNIAO_AGENDADA
    db.add(meeting)
    db.commit()
    return _out(meeting)


@router.patch("/{meeting_id}")
def update_meeting(meeting_id: int, body: MeetingPatch, db: Session = Depends(get_db)):
    meeting = db.get(Meeting, meeting_id)
    if not meeting:
        raise HTTPException(404, "Reunião não encontrada")
    if body.status:
        if body.status not in {"confirmada", "cancelada", "realizada"}:
            raise HTTPException(400, "Status inválido")
        meeting.status = body.status
        if body.status == "cancelada" and meeting.contact.status == ContactStatus.REUNIAO_AGENDADA:
            meeting.contact.status = ContactStatus.INTERESSADO
    if body.scheduled_for:
        when = body.scheduled_for if body.scheduled_for.tzinfo else body.scheduled_for.replace(tzinfo=get_settings().tz)
        meeting.scheduled_for = to_utc(when)
    if body.notes is not None:
        meeting.notes = body.notes
    db.commit()
    return _out(meeting)
