import html
import json
import logging
import re
from email.utils import parseaddr

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.importer import normalize_email
from app.models import Channel, Contact, Interaction
from app.security import read_unsubscribe_token, require_api_key, verify_meta_signature
from app.services.outreach import handle_inbound, mark_opted_out
from app.services.whatsapp_n8n import process_meta_payload

log = logging.getLogger(__name__)
router = APIRouter(tags=["entrada"])


# ---------- WhatsApp Cloud API ----------

@router.get("/webhooks/whatsapp", response_class=PlainTextResponse)
def whatsapp_verify(
    mode: str = Query(alias="hub.mode", default=""),
    token: str = Query(alias="hub.verify_token", default=""),
    challenge: str = Query(alias="hub.challenge", default=""),
):
    """Verificação do webhook feita pela Meta ao cadastrar a URL."""
    s = get_settings()
    if mode == "subscribe" and s.whatsapp_verify_token and token == s.whatsapp_verify_token:
        return challenge
    raise HTTPException(403, "Token de verificação inválido")


@router.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()
    s = get_settings()
    if not verify_meta_signature(raw, request.headers.get("X-Hub-Signature-256"), s.whatsapp_app_secret):
        raise HTTPException(401, "Assinatura inválida")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, "JSON inválido") from exc

    # Mesmo tratamento do caminho via n8n (/api/whatsapp/events): status, descadastro, IA.
    process_meta_payload(db, payload)
    # A Meta só precisa de um 200 rápido.
    return {"ok": True}


# ---------- E-mail (chamado pelo n8n a partir da caixa IMAP) ----------

class InboundEmail(BaseModel):
    from_address: str
    subject: str | None = None
    text: str
    message_id: str | None = None


QUOTE_MARKERS = (
    re.compile(r"^\s*Em .+ escreveu:\s*$", re.IGNORECASE),
    re.compile(r"^\s*On .+ wrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*(Mensagem original|Original Message)", re.IGNORECASE),
    re.compile(r"^\s*(De|From):\s", re.IGNORECASE),
)


def strip_quoted(text: str) -> str:
    """Mantém só o que a pessoa escreveu, sem o histórico citado abaixo."""
    kept = []
    for line in (text or "").splitlines():
        if any(p.match(line) for p in QUOTE_MARKERS):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip() or (text or "").strip()


@router.post("/api/inbound/email", dependencies=[Depends(require_api_key)])
def inbound_email(body: InboundEmail, db: Session = Depends(get_db)):
    email = normalize_email(parseaddr(body.from_address)[1] or body.from_address)
    if not email:
        raise HTTPException(400, "Remetente inválido")
    contact = db.scalar(select(Contact).where(Contact.email == email))
    if contact is None:
        return {"matched": False, "detail": "remetente não está na base; ignorado"}
    interaction = handle_inbound(db, contact, Channel.EMAIL, strip_quoted(body.text), body.message_id)
    return {
        "matched": True,
        "contact_id": contact.id,
        "status": contact.status,
        "ai_intent": interaction.ai_intent if interaction else None,
        "duplicate": interaction is None,
    }


# ---------- Descadastro (link público dos e-mails) ----------

PAGE = """<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Descadastro</title>
<style>body{{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;color:#222}}
button{{font-size:1rem;padding:.6rem 1.2rem;cursor:pointer}}</style></head><body>{content}</body></html>"""


@router.get("/descadastro/{token}", response_class=HTMLResponse)
def unsubscribe_page(token: str, db: Session = Depends(get_db)):
    contact_id = read_unsubscribe_token(token)
    if contact_id is None or not db.get(Contact, contact_id):
        return HTMLResponse(PAGE.format(content="<p>Link inválido ou expirado.</p>"), status_code=404)
    safe = html.escape(token)
    return PAGE.format(
        content=(
            "<h1>Não receber mais mensagens</h1>"
            "<p>Confirme para que o seu contato não receba novas mensagens.</p>"
            f'<form method="post" action="/descadastro/{safe}"><button type="submit">Confirmar descadastro</button></form>'
        )
    )


@router.post("/descadastro/{token}", response_class=HTMLResponse)
def unsubscribe(token: str, db: Session = Depends(get_db)):
    """Também atende o List-Unsubscribe-Post (um clique) dos clientes de e-mail."""
    contact_id = read_unsubscribe_token(token)
    contact = db.get(Contact, contact_id) if contact_id is not None else None
    if contact is None:
        return HTMLResponse(PAGE.format(content="<p>Link inválido ou expirado.</p>"), status_code=404)
    mark_opted_out(db, contact, "descadastro")
    db.add(Interaction(contact_id=contact.id, channel=Channel.EMAIL, direction="in", status="received",
                       content="[descadastro pelo link]", ai_intent="descadastro"))
    db.commit()
    return PAGE.format(content="<h1>Pronto</h1><p>Você não receberá mais mensagens nossas.</p>")
