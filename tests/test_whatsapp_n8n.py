"""Integração WhatsApp via n8n, em modo simulação: o n8n e a Meta são substituídos por dublês."""

import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from conftest import BUSINESS_NOW

from app.models import AutomationEvent, Channel, Contact, ContactStatus, Interaction, MessageTemplate, to_utc
from app.services import outreach
from app.services import whatsapp_n8n as wa


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(wa, "_now", lambda: BUSINESS_NOW)
    monkeypatch.setattr(outreach, "_now", lambda: BUSINESS_NOW)


@pytest.fixture
def n8n(monkeypatch):
    """Dublê do n8n: guarda os request_key recebidos."""
    calls = []

    def fake_dispatch(request_key):
        calls.append(request_key)
        return True, None

    monkeypatch.setattr(wa, "dispatch_to_n8n", fake_dispatch)
    return calls


def contact(db, n=1, **kw):
    data = {"office_name": f"Escritório {n}", "phone": f"+55619900000{n:02d}", "whatsapp_opt_in": True}
    data.update(kw)
    c = Contact(**data)
    db.add(c)
    db.commit()
    return c


def template(db, status="APPROVED"):
    t = MessageTemplate(
        name="primeiro-whats",
        channel=Channel.WHATSAPP,
        body="Olá {{responsavel}}, aqui é {{remetente}}.",
        whatsapp_template_name="primeiro_contato",
        whatsapp_language="pt_BR",
        whatsapp_params="responsavel,remetente",
        whatsapp_status=status,
    )
    db.add(t)
    db.commit()
    return t


# ---------- pedido → preflight → resultado ----------

def test_request_is_created_pending_and_dispatched(db, n8n):
    c, t = contact(db), template(db)
    interaction, reasons = wa.create_request(db, c, t, now=BUSINESS_NOW)
    assert reasons == []
    assert interaction.status == "pending"
    assert interaction.dry_run is True  # WHATSAPP_DRY_RUN padrão
    assert n8n == [interaction.request_key]


def test_request_refused_without_opt_in(db, n8n):
    c, t = contact(db, whatsapp_opt_in=False), template(db)
    interaction, reasons = wa.create_request(db, c, t, now=BUSINESS_NOW)
    assert interaction is None and any("autorização" in r for r in reasons)
    assert n8n == []


def test_duplicate_request_refused(db, n8n):
    c, t = contact(db), template(db)
    wa.create_request(db, c, t, now=BUSINESS_NOW)
    second, reasons = wa.create_request(db, c, t, now=BUSINESS_NOW)
    assert second is None and any("pendente" in r for r in reasons)


def test_template_not_approved_blocks(db, n8n):
    c, t = contact(db), template(db, status="PENDING")
    interaction, reasons = wa.create_request(db, c, t, now=BUSINESS_NOW)
    assert interaction is None and any("APPROVED" in r for r in reasons)


def test_preflight_releases_once(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    first = wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    assert first["allowed"] is True
    assert first["type"] == "template"
    assert first["template_name"] == "primeiro_contato"
    assert first["to"] == "5561990000001"
    assert first["dry_run"] is True
    assert first["params"][1] == "Vinicius"
    second = wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    assert second["allowed"] is False and second.get("duplicate")


def test_preflight_blocks_after_opt_out(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    # Descadastro chega antes de o n8n executar: o pedido é cancelado.
    outreach.handle_inbound(db, c, Channel.WHATSAPP, "pare de me mandar mensagem", "wamid.in1")
    db.refresh(interaction)
    assert interaction.status == "cancelled"
    assert wa.preflight(db, interaction.request_key, BUSINESS_NOW)["allowed"] is False


def test_preflight_blocks_when_contact_blocked_after_request(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    c.do_not_contact = True  # bloqueio manual que não passou por cancel_pending
    db.commit()
    pf = wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    assert pf["allowed"] is False
    db.refresh(interaction)
    assert interaction.status == "blocked"


def test_result_sent_updates_contact_and_ignores_repeats(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    ok, status = wa.record_result(db, interaction.request_key, "sent", message_id="wamid.OUT1", attempts=1)
    assert ok and status == "sent"
    db.refresh(c)
    assert c.attempts == 1 and c.status == ContactStatus.CONTATADO
    ok, _ = wa.record_result(db, interaction.request_key, "sent", message_id="wamid.OUT1")
    assert not ok  # segundo resultado não conta tentativa de novo
    db.refresh(c)
    assert c.attempts == 1


def test_result_sent_requires_message_id(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    ok, _ = wa.record_result(db, interaction.request_key, "sent")
    assert not ok


def test_result_simulated_does_not_count_attempt(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    ok, status = wa.record_result(db, interaction.request_key, "simulated")
    assert ok and status == "simulated"
    db.refresh(c)
    assert c.attempts == 0 and c.status == ContactStatus.NOVO


def test_failed_result_is_sanitized(db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    wa.record_result(db, interaction.request_key, "failed", error="erro com Bearer EAAGabc123segredo", http_status=400)
    db.refresh(interaction)
    assert interaction.status == "failed"
    assert "EAAGabc123segredo" not in interaction.error
    assert all("EAAGabc123segredo" not in (e.detail or "") for e in db.query(AutomationEvent))


def test_pending_requests_count_toward_daily_limit(db, n8n):
    t = template(db)
    for n in (1, 2):
        assert wa.create_request(db, contact(db, n), t, now=BUSINESS_NOW)[0] is not None
    third, reasons = wa.create_request(db, contact(db, 3), t, now=BUSINESS_NOW)
    assert third is None and any("limite diário" in r for r in reasons)


# ---------- pausa, retomada e campanhas ----------

def test_pause_defers_and_resume_redispatches(db, n8n):
    c, t = contact(db), template(db)
    wa.set_setting(db, "whatsapp_paused", "true")
    db.commit()
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    assert interaction.status == "pending" and n8n == []
    pf = wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    assert pf["allowed"] is False and pf["deferred"] is True
    db.refresh(interaction)
    assert interaction.status == "pending"  # pausa não perde o pedido
    wa.set_setting(db, "whatsapp_paused", "false")
    db.commit()
    assert wa.redispatch_pending(db) == 1
    assert n8n == [interaction.request_key]


def test_campaign_run_pause_cancel(client, db, n8n):
    t = template(db)
    for n in (1, 2):
        contact(db, n)
    r = client.post("/api/campaigns", json={"name": "Piloto Brasília", "template_id": t.id})
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    run = client.post(f"/api/campaigns/{cid}/run", json={"limit": 5}).json()
    assert run["created"] == 2
    assert client.post(f"/api/campaigns/{cid}/pause").json()["status"] == "pausada"
    key = db.query(Interaction).filter_by(campaign_id=cid).first().request_key
    pf = client.post(f"/api/whatsapp/requests/{key}/preflight").json()
    assert pf["allowed"] is False and pf["deferred"] is True
    cancel = client.post(f"/api/campaigns/{cid}/cancel").json()
    assert cancel["status"] == "cancelada" and cancel["cancelled_requests"] == 2
    assert client.post(f"/api/campaigns/{cid}/run", json={"limit": 5}).json()["created"] == 0


# ---------- respostas aprovadas por humanos ----------

def test_reply_needs_24h_window(db, n8n):
    c = contact(db, whatsapp_opt_in=False)
    interaction, reasons = wa.create_reply_request(db, c, "Obrigado pelo retorno!", BUSINESS_NOW)
    assert interaction is None and any("24h" in r for r in reasons)
    c.last_inbound_at = to_utc(BUSINESS_NOW - timedelta(hours=1))
    db.commit()
    interaction, reasons = wa.create_reply_request(db, c, "Obrigado pelo retorno!", BUSINESS_NOW)
    assert reasons == [] and interaction.template_id is None
    pf = wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    assert pf["allowed"] is True and pf["type"] == "text" and pf["body"] == "Obrigado pelo retorno!"


def test_inbound_never_sends_automatically(db, n8n, monkeypatch):
    from app.services import ai

    c = contact(db)
    monkeypatch.setattr(ai, "analyze_reply", lambda *a, **k: ai.ReplyAnalysis(
        intent="interessado", summary="Quer saber mais.", proposed_datetime=None, follow_up_date=None,
        suggested_reply="Que bom! Podemos conversar terça às 10h?"))
    outreach.handle_inbound(db, c, Channel.WHATSAPP, "Tenho interesse, me conta mais", "wamid.in2")
    assert n8n == []  # sugestão da IA fica aguardando aprovação humana
    assert db.query(Interaction).filter_by(direction="out").count() == 0


# ---------- eventos da Meta ----------

def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(b"app-secret-teste", body, hashlib.sha256).hexdigest()


def _status_payload(message_id: str, status: str) -> bytes:
    value = {"statuses": [{"id": message_id, "status": status, "recipient_id": "5561990000001"}]}
    return json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()


def test_status_events_advance_and_never_regress(client, db, n8n):
    c, t = contact(db), template(db)
    interaction, _ = wa.create_request(db, c, t, now=BUSINESS_NOW)
    wa.preflight(db, interaction.request_key, BUSINESS_NOW)
    wa.record_result(db, interaction.request_key, "sent", message_id="wamid.OUT2")
    for status in ("read", "delivered"):  # a Meta pode entregar fora de ordem
        body = _status_payload("wamid.OUT2", status)
        r = client.post("/api/whatsapp/events", content=body, headers={"X-Hub-Signature-256": _sign(body)})
        assert r.status_code == 200, r.text
    db.refresh(interaction)
    assert interaction.status == "read"
    counts = client.get("/api/whatsapp/status").json()["counts"]
    assert counts["sent"] == 1 and counts["delivered"] == 1 and counts["read"] == 1
    assert client.get("/api/metrics").json()["messages_sent"]["whatsapp"] == 1


def test_events_endpoint_checks_signature(client):
    body = _status_payload("wamid.X", "delivered")
    r = client.post("/api/whatsapp/events", content=body, headers={"X-Hub-Signature-256": "sha256=errado"})
    assert r.status_code == 401


def test_events_endpoint_requires_api_key(client):
    body = _status_payload("wamid.X", "delivered")
    r = client.post("/api/whatsapp/events", content=body,
                    headers={"X-Hub-Signature-256": _sign(body), "X-API-Key": "errada"})
    assert r.status_code == 401


def test_inbound_opt_out_via_events(client, db, n8n):
    c = contact(db)
    value = {"contacts": [{"wa_id": "5561990000001", "profile": {"name": "Ana"}}],
             "messages": [{"from": "5561990000001", "id": "wamid.in3", "type": "text", "text": {"body": "SAIR"}}]}
    body = json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()
    r = client.post("/api/whatsapp/events", content=body, headers={"X-Hub-Signature-256": _sign(body)})
    assert r.status_code == 200 and r.json()["messages"] == 1
    db.refresh(c)
    assert c.status == ContactStatus.DESCADASTRADO and c.do_not_contact


# ---------- sincronização e painel ----------

def test_template_sync_blocks_paused_template(client, db, n8n):
    t = template(db)
    r = client.post("/api/whatsapp/templates/sync",
                    json={"templates": [{"name": "primeiro_contato", "language": "pt_BR", "status": "PAUSED"}]})
    assert r.json()["updated"] == 1
    db.refresh(t)
    _, reasons = wa.create_request(db, contact(db), t, now=BUSINESS_NOW)
    assert any("PAUSED" in r for r in reasons)


def test_connection_and_status_endpoint(client, db):
    client.post("/api/whatsapp/connection", json={"ok": False, "error": "190 token inválido Bearer EAAGsecreto"})
    s = client.get("/api/whatsapp/status").json()
    assert s["dry_run"] is True and s["paused"] is False
    assert s["connection"]["ok"] is False and "EAAGsecreto" not in s["connection"]["error"]
    assert client.post("/api/whatsapp/automation/pause").json()["paused"] is True
    assert client.get("/api/whatsapp/status").json()["paused"] is True


def test_request_api_end_to_end_dry_run(client, db, n8n):
    c, t = contact(db), template(db)
    r = client.post("/api/whatsapp/requests", json={"contact_id": c.id, "template_id": t.id}).json()
    assert r["accepted"] and r["status"] == "pending"
    key = r["request_key"]
    pf = client.post(f"/api/whatsapp/requests/{key}/preflight").json()
    assert pf["allowed"] and pf["dry_run"]
    res = client.post(f"/api/whatsapp/requests/{key}/result", json={"outcome": "simulated"})
    assert res.status_code == 200 and res.json()["status"] == "simulated"
    assert client.get(f"/api/whatsapp/requests/{key}").json()["status"] == "simulated"
    again = client.post(f"/api/whatsapp/requests/{key}/result", json={"outcome": "simulated"})
    assert again.status_code == 409
    conv = client.get(f"/api/whatsapp/conversations/{c.id}").json()
    assert len(conv) == 1 and conv[0]["status"] == "simulated"
