# MERVA · Prospecção

API FastAPI + SQLite que guarda contatos, autorizações, descadastros, histórico e regras de envio. O n8n executa o WhatsApp (Business Cloud API oficial da Meta) e lê a caixa de e-mail. A IA (Claude) só classifica respostas e sugere texto. Detalhes: [README.md](README.md) e [docs/PLANO_WHATSAPP_N8N.md](docs/PLANO_WHATSAPP_N8N.md).

## Regras que não mudam

- **Só a WhatsApp Business Cloud API oficial.** Nada de WhatsApp Web, QR Code, sessões pessoais, Baileys, Venom ou equivalentes. Nada de lotes ou intervalos para contornar limites ou o antispam da Meta.
- **Toda mensagem identifica a MERVA e o motivo real do contato.** Não se passar por estudante ou pesquisador e não esconder o objetivo comercial.
- **WhatsApp só para quem autorizou**, com a origem registrada (`POST /api/contacts/{id}/whatsapp-consent`). Descadastro e recusa bloqueiam na hora, por regra fixa (`policy.OPT_OUT_PATTERNS`), sem depender da IA.
- **Nenhuma resposta sai sem aprovação humana.** A IA só sugere.
- **Começa em simulação:** `WHATSAPP_DRY_RUN=true` no `.env` e no `.env.n8n`. Basta um dos dois para nada ser enviado.
- **Segredos fora do código:** o token da Meta fica só na credencial "WhatsApp Cloud API" do n8n. Nunca versionar `.env` ou `.env.n8n`, nem gravar token em log, resposta de API ou workflow (`whatsapp_n8n.sanitize`).
- O backend é a fonte da verdade. Reaproveitar tabelas e funções existentes antes de criar novas, e não reconstruir o que já funciona.

## Comandos

```powershell
pip install -r requirements.txt
uvicorn app.main:app --reload    # API em :8000, painel em /painel
pytest -q                        # 83 testes, sem envio real e sem IA
```

O caminho desta pasta é longo: o repositório usa `core.longpaths=true`.

## Próximos passos do sistema de disparo

Estado em 07/12/2026: as etapas 1 a 4 estão feitas (análise, workflows 03/04/05, integração com o backend, segurança). A comunicação backend ↔ n8n foi validada só com um n8n simulado por HTTP. Ainda não houve execução num n8n real nem chamada real à Meta.

### Etapa 5: testes com números de teste da Meta (manual)

1. **Conta Meta:** criar o app Business com WhatsApp; anotar o WABA ID, o Phone Number ID e o App Secret; gerar o token permanente de um usuário do sistema (`whatsapp_business_messaging` e `whatsapp_business_management`).
2. **Template:** submeter o template do primeiro contato, identificando a MERVA e o motivo, e esperar o status `APPROVED`. Cadastrar com o mesmo nome e idioma em `POST /api/templates`.
3. **Infra:** preencher `.env` e `.env.n8n`, publicar o n8n em HTTPS (`WEBHOOK_URL`), subir com `docker compose up -d --build`.
4. **n8n:** criar as credenciais "MERVA API", "WhatsApp Cloud API" e "MERVA -> n8n (webhook)"; importar e ativar os workflows 03, 04 e 05.
5. **Webhook na Meta:** URL `https://SEU-N8N/webhook/merva/whatsapp/webhook`, com o mesmo `WHATSAPP_VERIFY_TOKEN`, assinando o campo `messages`.
6. **Roteiro** (seção 7 do plano): rodar o 05 e ver "Conectado" e `APPROVED` no painel; pedido terminando em `simulated`; desligar o dry-run só no n8n (continua `simulated`); depois também na API, com um número de teste (espera-se `sent` → `delivered` → `read`); "SAIR" bloqueia o contato; POST sem assinatura recebe 401.
7. **Ajustes:** corrigir o que aparecer na execução real dos workflows. Pontos a observar:
   - nomes de campos de saída do nó HTTP com `fullResponse`;
   - repasse do corpo binário no 04;
   - `$env` liberado (`N8N_BLOCK_ENV_ACCESS_IN_NODE=false`);
   - `crypto` liberado (`NODE_FUNCTION_ALLOW_BUILTIN=crypto`).

### Etapa 6: produção

1. Importar só contatos com autorização real e registrada, e conferir a lista de supressão.
2. Criar a campanha (`POST /api/campaigns`, começa com `dry_run: true`), rodar com `limit` pequeno e acompanhar o painel.
3. Desligar `WHATSAPP_DRY_RUN` nos dois lados só depois do roteiro da etapa 5. Em qualquer problema: botão "Pausar automação" no painel ou `POST /api/whatsapp/automation/pause`.
4. Acompanhar a qualidade do número no painel (dado vindo do workflow 05). Se cair, pausar e revisar o texto e o público.

### Melhorias pendentes (código)

- **Pedidos presos em `processing`:** acontece quando o n8n cai no meio do envio. Hoje é tratado à mão. Criar uma rota ou job que liste os pedidos parados há mais de X minutos para revisão. Não reenviar automaticamente, para não duplicar mensagens.
- **Aprovação de respostas no painel:** mostrar a sugestão da IA com os botões editar, aprovar e enviar, usando a rota existente `POST /api/contacts/{id}/reply`.
- **Campanhas no painel:** criar, rodar, pausar e cancelar pela interface (as rotas já existem).
- **Agendamento das campanhas de WhatsApp no n8n:** como o `01_envio_em_lotes.json`, chamando `/api/campaigns/{id}/run` em horário comercial, respeitando o limite diário. Não usar o agendamento para burlar limites.
- **Registro de consentimento:** guardar a evidência da autorização (texto ou print da conversa) junto com a origem.
- **Banco:** trocar SQLite por Postgres se houver mais de uma instância da API.
- **LGPD:** política de privacidade citando o envio das respostas à API da Anthropic; prazo de retenção do histórico.
- **Deploy:** HTTPS para a API e o n8n, backup de `data/`, monitoramento das execuções com falha no n8n.
