"""Cliente mínimo da WhatsApp Business Cloud API (oficial, Meta).

Sem sessões pessoais, QR Code ou bibliotecas não oficiais: só chamadas HTTP à
Graph API com o token do app da empresa.
"""

from dataclasses import dataclass

import httpx

from app.config import get_settings


class WhatsAppError(RuntimeError):
    pass


def _endpoint() -> str:
    s = get_settings()
    return f"https://graph.facebook.com/{s.whatsapp_api_version}/{s.whatsapp_phone_number_id}/messages"


def _post(payload: dict) -> str:
    s = get_settings()
    headers = {"Authorization": f"Bearer {s.whatsapp_access_token}"}
    with httpx.Client(timeout=20) as client:
        response = client.post(_endpoint(), json=payload, headers=headers)
    if response.status_code >= 400:
        from app.services.whatsapp_n8n import sanitize

        raise WhatsAppError(f"HTTP {response.status_code}: {sanitize(response.text, 500)}")
    data = response.json()
    try:
        return data["messages"][0]["id"]
    except (KeyError, IndexError) as exc:
        raise WhatsAppError(f"Resposta inesperada: {data}") from exc


def _to(e164: str) -> str:
    return e164.lstrip("+")


def send_template(to_e164: str, template_name: str, language: str, params: list[str]) -> str:
    """Primeiro contato: só com template aprovado pela Meta."""
    template: dict = {"name": template_name, "language": {"code": language or "pt_BR"}}
    if params:
        template["components"] = [
            {"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}
        ]
    return _post({"messaging_product": "whatsapp", "to": _to(to_e164), "type": "template", "template": template})


def send_text(to_e164: str, body: str) -> str:
    """Texto livre: só dentro da janela de 24h após a última mensagem do contato."""
    return _post({"messaging_product": "whatsapp", "to": _to(to_e164), "type": "text", "text": {"body": body}})


@dataclass
class InboundMessage:
    wa_id: str
    message_id: str
    text: str
    profile_name: str | None


@dataclass
class StatusUpdate:
    message_id: str
    status: str  # sent | delivered | read | failed
    error: str | None


def parse_webhook(payload: dict) -> tuple[list[InboundMessage], list[StatusUpdate]]:
    messages: list[InboundMessage] = []
    statuses: list[StatusUpdate] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                if msg.get("type") == "text":
                    text = msg.get("text", {}).get("body", "")
                elif msg.get("type") == "button":
                    text = msg.get("button", {}).get("text", "")
                elif msg.get("type") == "interactive":
                    inter = msg.get("interactive", {})
                    text = (inter.get("button_reply") or inter.get("list_reply") or {}).get("title", "")
                else:
                    text = f"[mensagem do tipo {msg.get('type')}]"
                messages.append(
                    InboundMessage(
                        wa_id=msg.get("from", ""),
                        message_id=msg.get("id", ""),
                        text=text,
                        profile_name=names.get(msg.get("from")),
                    )
                )
            for st in value.get("statuses", []):
                errors = st.get("errors") or []
                statuses.append(
                    StatusUpdate(
                        message_id=st.get("id", ""),
                        status=st.get("status", ""),
                        error=errors[0].get("title") if errors else None,
                    )
                )
    return messages, statuses
