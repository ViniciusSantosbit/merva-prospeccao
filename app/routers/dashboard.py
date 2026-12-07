from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import SENT_STATUSES, Contact, ContactStatus, Interaction, Meeting, to_utc
from app.security import require_api_key
from app.services.policy import start_of_day

router = APIRouter(tags=["painel"])
STATIC = Path(__file__).resolve().parent.parent / "static"


@router.get("/health")
def health():
    return {"ok": True}


@router.get("/painel", include_in_schema=False)
def painel():
    return FileResponse(STATIC / "painel.html")


@router.get("/api/metrics", dependencies=[Depends(require_api_key)])
def metrics(db: Session = Depends(get_db)):
    s = get_settings()
    today = to_utc(start_of_day(datetime.now(s.tz)))

    by_status = dict(db.execute(select(Contact.status, func.count(Contact.id)).group_by(Contact.status)).all())

    def count_interactions(direction: str, status: str, channel: str | None = None, since=None) -> int:
        # "sent" inclui o que já foi entregue ou lido (o status avança com os webhooks da Meta).
        statuses = SENT_STATUSES if status == "sent" else (status,)
        stmt = select(func.count(Interaction.id)).where(
            Interaction.direction == direction, Interaction.status.in_(statuses)
        )
        if channel:
            stmt = stmt.where(Interaction.channel == channel)
        if since is not None:
            stmt = stmt.where(Interaction.created_at >= since)
        return db.scalar(stmt) or 0

    contacted = db.scalar(select(func.count(Contact.id)).where(Contact.attempts > 0)) or 0
    responded = db.scalar(
        select(func.count(func.distinct(Interaction.contact_id))).where(Interaction.direction == "in")
    ) or 0
    meetings = db.scalar(select(func.count(Meeting.id)).where(Meeting.status.in_(["confirmada", "realizada"]))) or 0

    return {
        "contacts_total": sum(by_status.values()),
        "contacts_by_status": {st.value: by_status.get(st.value, 0) for st in ContactStatus},
        "contacts_reached": contacted,
        "messages_sent": {
            "email": count_interactions("out", "sent", "email"),
            "whatsapp": count_interactions("out", "sent", "whatsapp"),
        },
        "messages_sent_today": {
            "email": count_interactions("out", "sent", "email", today),
            "whatsapp": count_interactions("out", "sent", "whatsapp", today),
        },
        "daily_limits": {"email": s.daily_limit_email, "whatsapp": s.daily_limit_whatsapp},
        "messages_failed": count_interactions("out", "failed"),
        "responses": count_interactions("in", "received"),
        "contacts_responded": responded,
        "response_rate": round(responded / contacted, 3) if contacted else 0.0,
        "meetings_scheduled": meetings,
        "opt_outs": by_status.get(ContactStatus.DESCADASTRADO.value, 0) + by_status.get(ContactStatus.RECUSOU.value, 0),
    }
