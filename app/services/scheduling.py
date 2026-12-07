from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Meeting, from_db, to_utc


def suggest_slots(db: Session, now: datetime, count: int | None = None) -> list[datetime]:
    """Próximos horários livres em dias úteis, a partir de amanhã, dentro do horário comercial."""
    s = get_settings()
    count = count or s.meeting_slots_per_suggestion
    step = timedelta(minutes=s.meeting_slot_minutes)

    busy = {
        from_db(m.scheduled_for).astimezone(now.tzinfo)
        for m in db.scalars(select(Meeting).where(Meeting.status == "confirmada", Meeting.scheduled_for >= to_utc(now)))
    }

    slots: list[datetime] = []
    day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    for _ in range(30):
        if day.weekday() < 5:
            # Horários "redondos" espalhados no dia: um de manhã e outros à tarde.
            for hour in (10, 14, 16):
                if not (s.business_hours_start <= hour < s.business_hours_end):
                    continue
                candidate = day.replace(hour=hour)
                if all(abs(candidate - b) >= step for b in busy):
                    slots.append(candidate)
                    break  # um horário por dia, para dar opções em dias diferentes
        if len(slots) >= count:
            break
        day += timedelta(days=1)
    return slots


def format_slot(dt: datetime) -> str:
    dias = ["segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo"]
    return f"{dias[dt.weekday()]}, {dt:%d/%m} às {dt:%H:%M}"
