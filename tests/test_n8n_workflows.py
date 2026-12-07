"""Validação estrutural dos workflows do n8n (o n8n em si não roda nos testes)."""

import json
import re
from pathlib import Path

import pytest

N8N = Path(__file__).resolve().parent.parent / "n8n"
FILES = sorted(N8N.glob("*.json"))
# Coisas que nunca podem estar num workflow versionado.
SECRET_LIKE = re.compile(r"EAA[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9]{10,}|access_token=", re.IGNORECASE)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_all_workflows_present():
    names = {p.name for p in FILES}
    assert {"03_whatsapp_envio.json", "04_whatsapp_webhook.json", "05_whatsapp_sync.json"} <= names


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_connections_reference_existing_nodes(path):
    wf = load(path)
    names = [n["name"] for n in wf["nodes"]]
    assert len(names) == len(set(names)), "nomes de nós repetidos"
    for src, conn in wf["connections"].items():
        assert src in names, f"origem inexistente: {src}"
        for output in conn["main"]:
            for target in output:
                assert target["node"] in names, f"destino inexistente: {target['node']}"


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_secrets_in_workflow(path):
    text = path.read_text(encoding="utf-8")
    assert not SECRET_LIKE.search(text)
    for n in load(path)["nodes"]:
        for cred in n.get("credentials", {}).values():
            assert cred.get("id") == "", "credencial deve ser escolhida no n8n, não embutida"


def _node(wf, name):
    return next(n for n in wf["nodes"] if n["name"] == name)


def test_send_workflow_checks_dry_run_before_meta():
    wf = load(N8N / "03_whatsapp_envio.json")
    conns = wf["connections"]
    # preflight → liberado? → simulação? (antes de qualquer chamada à Meta)
    assert conns["Preflight"]["main"][0][0]["node"] == "Liberado?"
    assert conns["Liberado?"]["main"][0][0]["node"] == "Simulação?"
    assert conns["Liberado?"]["main"][1] == []  # não liberado: nada é enviado
    assert conns["Simulação?"]["main"][0][0]["node"] == "Resultado: simulado"
    expr = _node(wf, "Simulação?")["parameters"]["conditions"]["conditions"][0]["leftValue"]
    assert "WHATSAPP_DRY_RUN !== 'false'" in expr  # qualquer valor diferente de 'false' simula
    # template precisa estar APPROVED na Meta antes do envio
    assert conns["Template aprovado?"]["main"][0][0]["node"] == "Montar mensagem"
    assert "APPROVED" in _node(wf, "Conferir status do template")["parameters"]["jsCode"]


def test_send_workflow_retry_is_bounded():
    wf = load(N8N / "03_whatsapp_envio.json")
    js = _node(wf, "Classificar resposta")["parameters"]["jsCode"]
    assert "MAX_TENTATIVAS = 3" in js
    for code in ("131048", "131056"):  # limites antispam da Meta: nunca repetir
        assert code in js
    assert _node(wf, "Pedido do backend")["parameters"]["authentication"] == "headerAuth"


def test_webhook_workflow_validates_signature():
    wf = load(N8N / "04_whatsapp_webhook.json")
    js = _node(wf, "Validar assinatura")["parameters"]["jsCode"]
    assert "createHmac('sha256'" in js and "timingSafeEqual" in js
    assert _node(wf, "Meta: eventos (POST)")["parameters"]["options"]["rawBody"] is True
    fwd = _node(wf, "Repassar ao backend")["parameters"]
    assert fwd["contentType"] == "binaryData"  # corpo original, para o backend conferir a assinatura
    assert wf["connections"]["Assinatura válida?"]["main"][1][0]["node"] == "Responder 401"
