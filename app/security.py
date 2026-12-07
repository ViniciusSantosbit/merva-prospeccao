import base64
import hashlib
import hmac

from fastapi import Header, HTTPException, status

from app.config import get_settings


def require_api_key(x_api_key: str = Header(default="")) -> None:
    expected = get_settings().api_key
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "API key inválida")


def _sign(payload: str) -> str:
    key = get_settings().unsubscribe_secret.encode()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()[:32]


def make_unsubscribe_token(contact_id: int) -> str:
    payload = base64.urlsafe_b64encode(str(contact_id).encode()).decode().rstrip("=")
    return f"{payload}.{_sign(payload)}"


def read_unsubscribe_token(token: str) -> int | None:
    try:
        payload, signature = token.split(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(signature, _sign(payload)):
        return None
    padded = payload + "=" * (-len(payload) % 4)
    try:
        return int(base64.urlsafe_b64decode(padded).decode())
    except ValueError:
        return None


def verify_meta_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Valida o header X-Hub-Signature-256 enviado pela Meta nos webhooks."""
    if not signature_header or not app_secret or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature_header.removeprefix("sha256="), expected)
