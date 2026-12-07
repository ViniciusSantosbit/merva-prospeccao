import hashlib
import hmac

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Suppression


def _hash(value: str) -> str:
    key = get_settings().unsubscribe_secret.encode()
    return hmac.new(key, value.strip().lower().encode(), hashlib.sha256).hexdigest()


def suppress(db: Session, *values: str | None, reason: str) -> None:
    for value in values:
        if not value:
            continue
        h = _hash(value)
        if not db.scalar(select(Suppression).where(Suppression.value_hash == h)):
            db.add(Suppression(value_hash=h, reason=reason))


def is_suppressed(db: Session, *values: str | None) -> bool:
    hashes = [_hash(v) for v in values if v]
    if not hashes:
        return False
    return db.scalar(select(Suppression.id).where(Suppression.value_hash.in_(hashes))) is not None
