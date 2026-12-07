# MERVA · Automação de prospecção

API em Python/FastAPI com uma fila de prospecção, envio de e-mails e WhatsApp oficial (Cloud API), registro de respostas, análise de respostas com Claude e um painel. O n8n agenda os envios e lê a caixa de e-mail.

## Arquitetura

```
Planilha (.csv/.xlsx) ──► FastAPI ──► SQLite (data/merva.db)
                            │   ▲
           SMTP ◄── e-mail ─┤   ├── webhook ◄── WhatsApp Cloud API (Meta)
 WhatsApp Cloud API ◄─ tpl ─┤   ├── /api/inbound/email ◄── n8n (IMAP)
                            │   └── /api/send-batch    ◄── n8n (agenda)
                            └──► Claude (classifica respostas e sugere texto)
                 Painel: /painel   ·   Documentação da API: /docs
```

- **Baixo custo:** um contêiner da API com SQLite e um contêiner do n8n. Cabem em uma VPS pequena.
- **Sem WhatsApp não oficial:** nada de sessões pessoais, QR Code ou bibliotecas não oficiais. Só a Graph API da Meta com o token do app da empresa.

## Regras de envio (em `app/services/policy.py`)

Toda mensagem de prospecção passa por estas verificações. Se alguma falhar, nada é enviado e a resposta da API diz o motivo:

| Regra | Detalhe |
|---|---|
| Não contatar quem saiu | `do_not_contact`, status `recusou`, `descadastrado` ou `invalido` bloqueiam tudo. |
| WhatsApp só com autorização | O contato precisa de `whatsapp_opt_in` registrado, com a origem (`POST /api/contacts/{id}/whatsapp-consent`). A importação não marca autorização, a menos que a planilha tenha a coluna "Autorizou WhatsApp" = sim. |
| Primeiro contato no WhatsApp | Só por template aprovado pela Meta. Texto livre só dentro de 24h após a última mensagem do contato. |
| Horário comercial | Segunda a sexta, das 9h às 18h (configurável). |
| Limite diário | `DAILY_LIMIT_EMAIL` e `DAILY_LIMIT_WHATSAPP` (padrão 20 e 10). |
| Tentativas | No máximo `MAX_ATTEMPTS_PER_CONTACT` mensagens de prospecção por contato. |
| Retorno combinado | Quem pediu "contato posterior" só volta para a fila na data pedida. |
| Descadastro | Todo e-mail tem identificação e link de descadastro (também via `List-Unsubscribe`). Respostas como "sair", "pare de enviar" ou "não tenho interesse" marcam o contato como bloqueado **por regra fixa**, sem depender da IA. |
| Lista de supressão | Quem sai ou é apagado fica só como hash. Uma nova importação não o adiciona de volta. |

Os envios usam `dry_run: true` por padrão: a API devolve a prévia da mensagem e não envia nada. Envie com `dry_run: false` só depois de conferir a prévia.

## O que a IA faz (e não faz)

`app/services/ai.py` usa o Claude (`claude-opus-5-5`, esforço `low`, saída em JSON validado por schema) para:

- classificar a resposta: interessado, agendar reunião, contato posterior, pedido de informação, recusa, descadastro ou fora do contexto;
- resumir a resposta e extrair a data de retorno ou o horário proposto;
- sugerir um texto de resposta, oferecendo os próximos horários livres da agenda.

A IA **não envia mensagens e não confirma reuniões**. A resposta sugerida aparece em `/api/inbox`. Uma pessoa revisa e envia por `POST /api/contacts/{id}/reply`, e confirma a reunião por `POST /api/meetings`. Se a IA estiver desligada (`AI_ENABLED=false`), fora do ar ou recusar, a resposta fica marcada para revisão manual.

O texto das respostas é enviado à API da Anthropic para análise. Considere isso na sua política de privacidade (LGPD). Para reduzir custo, troque `CLAUDE_MODEL` por `claude-haiku-5-5`.

## Como rodar

### Com Docker (recomendado)

```powershell
Copy-Item .env.example .env          # API_KEY, UNSUBSCRIBE_SECRET, SMTP, N8N_WEBHOOK_TOKEN e (se usar) Anthropic
Copy-Item .env.n8n.example .env.n8n  # IDs da conta da Meta e App Secret (o token vai na credencial do n8n)
docker compose up -d --build
```

- API e documentação interativa: http://localhost:8000/docs
- Painel: http://localhost:8000/painel (pede a `API_KEY`)
- n8n: http://localhost:5678

As portas ficam presas a `127.0.0.1`. Para receber o webhook do WhatsApp e servir o link de descadastro, publique a API em HTTPS (por exemplo, com Caddy ou Cloudflare Tunnel) e ajuste `PUBLIC_BASE_URL`.

### Sem Docker

Requer Python 3.11 ou mais novo.

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1; pip install -r requirements.txt
uvicorn app.main:app --reload
```

### Testes

```powershell
pytest -q
```

Os testes não enviam e-mail nem WhatsApp e não chamam a IA (usam substitutos).

## Fluxo de uso

1. **Importar contatos:** `POST /api/contacts/import` com um `.csv` ou `.xlsx`. As colunas são reconhecidas pelo nome (escritório, telefone, e-mail, responsável, segmento, prioridade, autorizou WhatsApp). Veja `exemplos/contatos_exemplo.csv`. Telefones com várias opções viram um número E.164, de preferência o celular.
2. **Cadastrar a mensagem padrão:** `POST /api/templates`. Campos disponíveis: `{{nome_escritorio}}`, `{{responsavel}}`, `{{saudacao}}`, `{{remetente}}`, `{{organizacao}}`, `{{link_descadastro}}`. Para WhatsApp, informe `whatsapp_template_name` (o nome do template aprovado na Meta) e `whatsapp_params` (os campos, na ordem das variáveis do template).
3. **Conferir a fila:** `GET /api/queue?channel=email`.
4. **Testar:** `POST /api/send-batch` com `{"template_id": 1, "limit": 3, "dry_run": true}`.
5. **Ligar o n8n:** importe os fluxos de `n8n/` (veja abaixo) e troque `dry_run` para `false` quando estiver satisfeito.
6. **Acompanhar:** `GET /api/inbox` (respostas e sugestões), `/painel` (números) e `GET /api/contacts/{id}` (histórico).

## n8n

Em n8n > *Workflows* > *Import from file*:

- `n8n/01_envio_em_lotes.json`: dias úteis às 10h, 14h e 16h chama `/api/send-batch` (3 por vez). Ajuste `template_id` e troque `dry_run` para `false` quando for para valer.
- `n8n/02_respostas_email.json`: lê a caixa de e-mail por IMAP e envia cada resposta para `/api/inbound/email`.

Crie duas credenciais no n8n e selecione-as nos nós depois de importar:

- **MERVA API** (tipo *Header Auth*): nome `X-API-Key`, valor = sua `API_KEY`.
- **Caixa de prospecção (IMAP)**: a caixa que recebe as respostas.

No fluxo de e-mail, confira na primeira execução se os campos `from.value[0].address`, `text` e `messageId` aparecem com esses nomes na sua versão do n8n.

Fluxos de WhatsApp (executados pelo n8n, ver abaixo):

- `n8n/03_whatsapp_envio.json`: recebe o pedido do backend, faz o preflight, confere o template na Meta, envia, tenta de novo só em falha temporária e devolve o resultado.
- `n8n/04_whatsapp_webhook.json`: webhook da Meta. Valida a assinatura e repassa o corpo original ao backend.
- `n8n/05_whatsapp_sync.json`: de hora em hora, atualiza no backend o status da conexão e dos templates.

## WhatsApp Business Cloud API (oficial) via n8n

O backend decide **se** uma mensagem pode sair e guarda tudo. O n8n fala com a Meta. O token da Meta fica só na credencial do n8n.

```
Backend ──pedido (request_key)──► n8n 03 ──preflight──► Backend
                                     │◄── número, template, parâmetros, dry_run
                                     ├── dry-run? → "simulated"
                                     ├── template APPROVED na Meta? senão "blocked"
                                     └── envia → wamid ──resultado──► Backend
Meta ──webhook──► n8n 04 (assinatura) ──corpo original──► Backend /api/whatsapp/events
```

- **Começa em simulação:** `WHATSAPP_DRY_RUN=true` no `.env` e no `.env.n8n`. Basta um dos dois para nada sair.
- **Nada de resposta automática:** a IA sugere; uma pessoa aprova e envia por `POST /api/contacts/{id}/reply` (texto livre só dentro de 24h da última mensagem do contato).
- **Pausa geral:** botão no painel ou `POST /api/whatsapp/automation/pause` / `resume`. Campanhas têm `pause`, `resume` e `cancel` próprios.
- **Passo a passo da configuração na Meta e no n8n, roteiro de testes e limitações:** [docs/PLANO_WHATSAPP_N8N.md](docs/PLANO_WHATSAPP_N8N.md).

Só envie WhatsApp para quem autorizou. Registre a autorização com a origem (por exemplo, "respondeu ao e-mail de 07/12 pedindo contato por WhatsApp").

## Principais rotas

| Método | Rota | Para quê |
|---|---|---|
| POST | `/api/contacts/import` | Importar planilha |
| GET/PATCH/DELETE | `/api/contacts`, `/api/contacts/{id}` | Listar, ver histórico, mudar status, apagar (LGPD) |
| POST | `/api/contacts/{id}/whatsapp-consent` | Registrar autorização de WhatsApp |
| POST/GET/PUT | `/api/templates` | Mensagens padrão |
| GET | `/api/queue?channel=` | Fila de prospecção |
| POST | `/api/send/{id}`, `/api/send-batch` | Enviar (padrão: só prévia) |
| GET | `/api/inbox` | Respostas recebidas e análise da IA |
| POST | `/api/contacts/{id}/reply` | Enviar resposta revisada |
| GET/POST/PATCH | `/api/meetings`, `/api/meetings/slots` | Horários livres e reuniões |
| GET | `/api/metrics`, `/painel` | Números e painel |
| POST/GET | `/api/whatsapp/requests`, `/api/whatsapp/requests/{key}` | Pedir envio de WhatsApp e consultar o resultado |
| GET | `/api/whatsapp/conversations/{contact_id}` | Histórico da conversa no WhatsApp |
| GET | `/api/whatsapp/status` | Conexão, templates, contadores e histórico da automação |
| POST | `/api/whatsapp/automation/pause`, `/resume` | Pausar e retomar todos os envios |
| POST/GET | `/api/campaigns`, `/api/campaigns/{id}/run`, `/pause`, `/resume`, `/cancel` | Campanhas |
| POST | `/api/whatsapp/requests/{key}/preflight`, `/result`, `/api/whatsapp/events`, `/templates/sync`, `/connection`, `/api/automation/events` | Usadas pelo n8n |
| GET/POST | `/webhooks/whatsapp` | Webhook da Meta no modo `direct` (assinatura verificada) |
| POST | `/api/inbound/email` | Respostas por e-mail (via n8n) |
| GET/POST | `/descadastro/{token}` | Link público de descadastro |

Todas as rotas `/api` exigem o header `X-API-Key`.
