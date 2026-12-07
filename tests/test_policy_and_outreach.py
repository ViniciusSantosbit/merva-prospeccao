from datetime import timedelta

import pytest
from conftest import BUSINESS_NOW

from app import templating
from app.models import Channel, Contact, ContactStatus, MessageTemplate
from app.services import ai, outreach
from app.services.policy import check_can_send, is_opt_out_message, is_refusal_message


def make_contact(db, **kw):
    data = {"office_name": "Escritório Teste", "phone": "+5561990000001", "email": "contato@teste.exemplo"}
    data.update(kw)
    c = Contact(**data)
    db.add(c)
    db.commit()
    return c


def email_template(db):
    t = MessageTemplate(
        name="primeiro-email",
        channel=Channel.EMAIL,
        subject="{{nome_escritorio}}: rotina operacional",
        body="{{saudacao}}, {{responsavel}}! Sou {{remetente}}, da {{organizacao}}.",
    )
    db.add(t)
    db.commit()
    return t


def whatsapp_template(db, approved=True):
    t = MessageTemplate(
        name="primeiro-whats",
        channel=Channel.WHATSAPP,
        body="Olá {{responsavel}}, aqui é {{remetente}}.",
        whatsapp_template_name="primeiro_contato" if approved else None,
        whatsapp_params="responsavel,remetente",
    )
    db.add(t)
    db.commit()
    return t


@pytest.mark.parametrize("text", [
    "SAIR", "Pare de enviar mensagens", "Por favor, me remova da lista", "não quero receber",
    "pare de me mandar mensagem", "Não quero mais receber isso", "Parem de me procurar.",
    "não me manda mais nada", "Exclua meu número, por favor", "Não entrem mais em contato",
    "me tira dessa lista", "Não queremos ser contatados",
])
def test_opt_out_detection(text):
    assert is_opt_out_message(text)


@pytest.mark.parametrize("text", [
    "Pode ser na terça?", "Quero saber mais", "Vou sair para almoçar e te respondo",
    "Pode me mandar mais informações?", "Me manda o link da reunião", "Pode me ligar amanhã?",
    "Não recebi o material ainda",
])
def test_not_opt_out(text):
    assert not is_opt_out_message(text)


def test_refusal_detection():
    assert is_refusal_message("Obrigado, mas não temos interesse.")


def test_template_rejects_unknown_field():
    with pytest.raises(ValueError):
        templating.validate("Olá {{cpf}}")


def test_whatsapp_requires_opt_in_and_approved_template(db):
    contact = make_contact(db)
    t = whatsapp_template(db, approved=False)
    reasons = check_can_send(db, contact, Channel.WHATSAPP, t, BUSINESS_NOW)
    assert any("autorização" in r for r in reasons)
    assert any("template aprovado" in r for r in reasons)


def test_blocks_outside_business_hours(db):
    contact = make_contact(db)
    t = email_template(db)
    saturday = BUSINESS_NOW + timedelta(days=4)
    assert any("horário comercial" in r for r in check_can_send(db, contact, Channel.EMAIL, t, saturday))
    assert check_can_send(db, contact, Channel.EMAIL, t, BUSINESS_NOW) == []


def test_blocks_do_not_contact(db):
    contact = make_contact(db, do_not_contact=True)
    assert check_can_send(db, contact, Channel.EMAIL, email_template(db), BUSINESS_NOW)


def test_send_email_renders_and_logs(db, sent_emails):
    contact = make_contact(db, responsible="Ana")
    t = email_template(db)
    result = outreach.send_prospecting(db, contact, t, now=BUSINESS_NOW)
    assert result.sent, result.reasons
    assert sent_emails[0]["subject"] == "Escritório Teste: rotina operacional"
    assert sent_emails[0]["body"].startswith("Bom dia, Ana! Sou Vinicius")
    assert "/descadastro/" in sent_emails[0]["body"]
    db.refresh(contact)
    assert contact.status == ContactStatus.CONTATADO
    assert contact.attempts == 1


def test_dry_run_sends_nothing(db, sent_emails):
    contact = make_contact(db)
    result = outreach.send_prospecting(db, contact, email_template(db), dry_run=True, now=BUSINESS_NOW)
    assert not result.sent and result.preview and not sent_emails


def test_daily_limit(db, sent_emails):
    t = email_template(db)
    contacts = [make_contact(db, email=f"c{i}@teste.exemplo", phone=None) for i in range(3)]
    results = [outreach.send_prospecting(db, c, t, now=BUSINESS_NOW) for c in contacts]
    assert [r.sent for r in results] == [True, True, False]
    assert any("limite diário" in r for r in results[2].reasons)


def test_inbound_opt_out_blocks_future_sends(db, sent_emails):
    contact = make_contact(db)
    outreach.handle_inbound(db, contact, Channel.EMAIL, "Por favor, não me envie mais nada.")
    db.refresh(contact)
    assert contact.status == ContactStatus.DESCADASTRADO
    assert contact.do_not_contact
    result = outreach.send_prospecting(db, contact, email_template(db), now=BUSINESS_NOW)
    assert not result.sent


def test_inbound_uses_ai_analysis(db, monkeypatch):
    contact = make_contact(db)
    monkeypatch.setattr(
        ai,
        "analyze_reply",
        lambda *a, **k: ai.ReplyAnalysis(
            intent="contato_posterior",
            summary="Pediu retorno em janeiro.",
            proposed_datetime=None,
            follow_up_date="2027-01-11",
            suggested_reply="Combinado, retorno em janeiro.",
        ),
    )
    interaction = outreach.handle_inbound(db, contact, Channel.EMAIL, "Agora estamos no fechamento, me procure em janeiro.")
    db.refresh(contact)
    assert contact.status == ContactStatus.CONTATO_POSTERIOR
    assert contact.follow_up_at is not None
    assert interaction.ai_suggested_reply == "Combinado, retorno em janeiro."


def test_inbound_without_ai_goes_to_manual_review(db):
    contact = make_contact(db)
    interaction = outreach.handle_inbound(db, contact, Channel.EMAIL, "Pode me explicar melhor?")
    db.refresh(contact)
    assert contact.status == ContactStatus.RESPONDEU
    assert "manualmente" in interaction.ai_summary


def test_duplicate_inbound_ignored(db):
    contact = make_contact(db)
    assert outreach.handle_inbound(db, contact, Channel.WHATSAPP, "Oi", external_id="wamid.1")
    assert outreach.handle_inbound(db, contact, Channel.WHATSAPP, "Oi", external_id="wamid.1") is None
