import hashlib
import hmac
import json

from app.models import Contact, ContactStatus
from app.routers.inbound import strip_quoted
from app.security import make_unsubscribe_token


def test_requires_api_key(client):
    r = client.get("/api/metrics", headers={"X-API-Key": "errada"})
    assert r.status_code == 401


def test_import_and_metrics(client):
    csv = "Nome do escritório;Telefone;E-mail\nAlfa;(61) 99000-0001;a@alfa.exemplo\n".encode()
    r = client.post("/api/contacts/import", files={"file": ("lista.csv", csv, "text/csv")})
    assert r.status_code == 200, r.text
    assert r.json()["inserted"] == 1
    m = client.get("/api/metrics").json()
    assert m["contacts_total"] == 1
    assert m["contacts_by_status"]["novo"] == 1


def test_template_validation(client):
    r = client.post("/api/templates", json={"name": "x", "channel": "whatsapp", "body": "Olá {{responsavel}}, tudo bem?"})
    assert r.status_code == 422  # falta o template aprovado pela Meta


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(b"app-secret-teste", body, hashlib.sha256).hexdigest()


def _payload(text: str, wa_id: str = "5561990000001") -> bytes:
    return json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "contacts": [{"wa_id": wa_id, "profile": {"name": "Ana"}}],
                                "messages": [{"from": wa_id, "id": "wamid.ABC", "type": "text", "text": {"body": text}}],
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()


def test_whatsapp_webhook_rejects_bad_signature(client):
    body = _payload("oi")
    r = client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": "sha256=errado"})
    assert r.status_code == 401


def test_whatsapp_webhook_verification(client):
    r = client.get("/webhooks/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-teste", "hub.challenge": "123"})
    assert r.status_code == 200 and r.text == "123"


def test_whatsapp_webhook_opt_out(client, db):
    db.add(Contact(office_name="Alfa", phone="+5561990000001"))
    db.commit()
    body = _payload("SAIR")
    r = client.post("/webhooks/whatsapp", content=body, headers={"X-Hub-Signature-256": _sign(body)})
    assert r.status_code == 200, r.text
    db.expire_all()
    contact = db.query(Contact).filter_by(phone="+5561990000001").one()
    assert contact.status == ContactStatus.DESCADASTRADO


def test_unsubscribe_link(client, db):
    c = Contact(office_name="Beta", email="b@beta.exemplo")
    db.add(c)
    db.commit()
    token = make_unsubscribe_token(c.id)
    assert client.get(f"/descadastro/{token}").status_code == 200
    assert client.post(f"/descadastro/{token}").status_code == 200
    db.expire_all()
    assert db.get(Contact, c.id).email_opt_out
    assert client.get("/descadastro/abc.def").status_code == 404


def test_strip_quoted_reply():
    text = "Pode ser quinta às 10h.\n\nEm seg., 7 de dez. de 2026, Vinicius escreveu:\n> Bom dia!"
    assert strip_quoted(text) == "Pode ser quinta às 10h."
