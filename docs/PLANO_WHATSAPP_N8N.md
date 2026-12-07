# Integração WhatsApp Cloud API + n8n — análise e plano

## 1. O que já existe no projeto

| Item pedido | Situação atual | Onde |
|---|---|---|
| Backend | FastAPI, rotas protegidas por `X-API-Key` | `app/main.py`, `app/routers/` |
| Banco de dados | SQLite via SQLAlchemy 2 (`data/merva.db`) | `app/db.py`, `app/models.py` |
| Contatos | Tabela `contacts`: telefone E.164, prioridade, status, tentativas, retorno combinado | `Contact` |
| Autorização (opt-in) | `whatsapp_opt_in`, `whatsapp_opt_in_at`, `whatsapp_opt_in_source`; rota de registro | `Contact`, `POST /api/contacts/{id}/whatsapp-consent` |
| Descadastro e recusa | `do_not_contact`, status `recusou`/`descadastrado`, lista de supressão por hash, detecção por regra fixa (sem IA) | `policy.py`, `suppression.py`, `outreach.mark_opted_out` |
| Histórico de mensagens | Tabela `interactions` (canal, direção, status, conteúdo, `external_id`, análise da IA) | `Interaction` |
| Templates | Tabela `templates` com nome do template da Meta, idioma e parâmetros | `MessageTemplate` |
| Regras de envio | horário comercial, limite diário, tentativas, janela de 24h | `policy.check_can_send` |
| Envio de WhatsApp | **direto do backend** para a Graph API | `services/whatsapp.py` |
| Recebimento da Meta | **direto no backend** (`/webhooks/whatsapp`), com assinatura validada | `routers/inbound.py` |
| IA | Claude classifica e sugere; nunca envia | `services/ai.py` |
| Campanhas | **não existe** | — |
| Pausa/retomada | **não existe** | — |
| Status entregue/lido | **não existe** (só marca falha) | — |
| Status da conexão e dos templates na Meta | **não existe** | — |
| Histórico de execução dos workflows | **não existe** | — |
| Infra do n8n | Contêiner no `docker-compose.yml`, só com fluxos de e-mail | `docker-compose.yml`, `n8n/` |

## 2. Divisão de responsabilidades

- **Backend (fonte da verdade):** contatos, autorização, descadastro, regras, campanhas, histórico, IA e painel. Decide **se** uma mensagem pode sair.
- **n8n (execução):** fala com a Meta. Recebe a ordem de envio, confere o template na Meta, envia, captura o `wamid`, recebe os webhooks e repassa tudo ao backend.
- **Credenciais da Meta ficam só no n8n:** o token vai numa credencial criptografada do n8n; IDs e versão da API em variáveis de ambiente do contêiner. O backend só guarda o *App Secret* para conferir a assinatura dos eventos uma segunda vez.

## 3. Fluxos

### Envio

```
Backend: POST /api/whatsapp/requests (ou campanha)
   │  valida regras → cria Interaction status=pending com request_key (UUID)
   ▼
n8n [MERVA - WhatsApp envio]  ◄── webhook com token
   1. POST /api/whatsapp/requests/{key}/preflight
        backend revalida tudo: autorização, bloqueio, pausa (global e campanha),
        template ativo, horário, limite diário, tentativas, duplicidade
        → devolve número, template e parâmetros já preenchidos
   2. dry-run (backend OU n8n)? → não chama a Meta, informa "simulated"
   3. GET  Graph API /{WABA_ID}/message_templates  → template APPROVED? (senão "blocked")
   4. POST Graph API /{PHONE_NUMBER_ID}/messages
        HTTP 429, 5xx ou erro 130429 → espera 15s, 30s e tenta de novo (máx. 3 tentativas)
        limites antispam (131048, 131056), bloqueio (368), janela de 24h (131047) → falha, nunca repete
        sem resposta (timeout/rede) → falha sem repetir: não dá para saber se a Meta aceitou
        outros erros → falha definitiva
   5. POST /api/whatsapp/requests/{key}/result  (sent + wamid | failed | blocked | simulated)
```

As novas tentativas existem só para falhas temporárias da própria Meta. Não há lotes nem intervalos pensados para driblar limites: o ritmo é dado pelo limite diário, pelo horário comercial e pela autorização de cada contato.

- **Duplicidade:** o preflight só libera um `request_key` uma vez (`pending → processing`); um segundo disparo recebe "duplicado". O backend também não cria um novo pedido para o mesmo contato e template enquanto houver um pendente.
- **Pausa:** com a automação ou a campanha pausada, o preflight devolve `deferred` e o pedido continua `pending`. Ao retomar, o backend reenvia os pendentes ao n8n.
- **Cancelamento:** os pedidos pendentes da campanha viram `cancelled`.

### Recebimento

```
Meta ──► n8n [MERVA - WhatsApp webhook]
   GET  → confere hub.verify_token e devolve hub.challenge
   POST → valida X-Hub-Signature-256 (HMAC-SHA256 do corpo bruto com o App Secret)
          inválida → 401, nada é repassado
          válida   → 200 imediato para a Meta
                   → repassa o corpo bruto + assinatura para POST /api/whatsapp/events
Backend /api/whatsapp/events
   → valida a assinatura de novo (API key + HMAC)
   → status: sent < delivered < read (nunca regride); failed registra o erro
   → mensagens: associa pelo telefone, ignora duplicadas (wamid),
     descadastro/recusa por regra fixa → bloqueia na hora e cancela pendentes,
     depois a IA classifica e sugere (sem enviar)
```

### Sincronização (de hora em hora)

n8n consulta a Meta (dados do número e lista de templates) e envia ao backend, que mostra no painel o status da conexão e de cada template. Um template que deixar de estar `APPROVED` bloqueia novos pedidos.

## 4. Mudanças no banco (sem duplicar estruturas)

- `interactions`: + `request_key`, `template_id`, `campaign_id`, `status_updated_at`. Novos status: `pending`, `processing`, `simulated`, `delivered`, `read`, `blocked`, `cancelled`.
- `templates`: + `whatsapp_status`, `whatsapp_category`, `whatsapp_status_checked_at`.
- Novas tabelas, porque não havia equivalente: `campaigns`, `app_settings` (pausa global, status da conexão) e `automation_events` (histórico dos workflows).
- Migração automática simples no SQLite: colunas novas são adicionadas sem apagar dados.

## 5. Etapas

1. Análise e plano (este documento).
2. Workflows de envio, webhook e sincronização no n8n (`n8n/03_*`, `04_*`, `05_*`).
3. Integração com o backend: rotas `/api/whatsapp/*` e `/api/campaigns/*`.
4. Autorização, descadastro e segurança: preflight, assinatura dupla, pausa, deduplicação.
5. Testes com números de teste da Meta e contatos que autorizaram (**manual, depende da conta Meta**).
6. Produção após validação: trocar `WHATSAPP_DRY_RUN` para `false` nos dois lados.

O padrão é simulação: `WHATSAPP_DRY_RUN=true` no backend **e** no n8n. Basta um dos dois estar ligado para nada ser enviado.

## 6. O que foi implementado e como foi validado

| Etapa | Arquivos | Validação |
|---|---|---|
| Modelos e migração | `app/models.py`, `app/db.py` | testes com banco novo |
| Pedidos, preflight, resultado, pausa, campanhas | `app/services/whatsapp_n8n.py`, `app/routers/whatsapp.py`, `app/routers/campaigns.py` | `tests/test_whatsapp_n8n.py` (23 testes) |
| Eventos da Meta unificados | `/api/whatsapp/events` e `/webhooks/whatsapp` usam `process_meta_payload` | testes de assinatura, status fora de ordem, descadastro |
| Workflows do n8n | `n8n/03_whatsapp_envio.json`, `04_whatsapp_webhook.json`, `05_whatsapp_sync.json` | `tests/test_n8n_workflows.py`: ligações entre nós, nenhum segredo no JSON, dry-run antes da Meta, retentativa limitada, assinatura |
| Painel | `app/static/painel.html` (seção "WhatsApp via n8n") | aberto no navegador com dados de teste; botão de pausa testado |
| Comunicação backend ↔ n8n | — | API real (uvicorn) + n8n simulado por HTTP: pedido → n8n recebe com token → preflight → `simulated`; webhook com assinatura errada → 401; descadastro bloqueia o contato e recusa novos pedidos |

Correção feita durante os testes: frases comuns de descadastro ("pare de me mandar mensagem", "não quero mais receber", "exclua meu número") não eram reconhecidas pela regra fixa. A detecção agora usa padrões (`policy.OPT_OUT_PATTERNS`) e tem casos de teste positivos e negativos.

**Ainda não validado:** a execução dos workflows dentro de um n8n de verdade e as chamadas reais à Meta. Nesta máquina não há Node.js nem Docker. Isso é a etapa 5.

## 7. Configuração manual (fora do código)

### Na Meta

1. **App Business** em developers.facebook.com com o produto WhatsApp, ligado ao Business Manager verificado da empresa.
2. **WABA ID e Phone Number ID**: WhatsApp > Configuração da API. Vão para `WHATSAPP_WABA_ID` e `WHATSAPP_PHONE_NUMBER_ID` em `.env.n8n`.
3. **App Secret**: Configurações do app > Básico. Vai para `WHATSAPP_APP_SECRET` em `.env.n8n` **e** em `.env` (a API confere a assinatura de novo).
4. **Token permanente**: Business Manager > Usuários do sistema > criar usuário do sistema com acesso ao app e à WABA, permissões `whatsapp_business_messaging` e `whatsapp_business_management`. O token vai **somente** na credencial do n8n (abaixo).
5. **Template** do primeiro contato enviado para aprovação, com o mesmo nome e idioma cadastrados em `POST /api/templates` (`whatsapp_template_name`, `whatsapp_language`) e as variáveis na ordem de `whatsapp_params`. Ele precisa identificar a MERVA e o motivo do contato.
6. **Webhook**: WhatsApp > Configuração > URL de retorno = `https://SEU-N8N/webhook/merva/whatsapp/webhook`, token de verificação = `WHATSAPP_VERIFY_TOKEN`. Assine o campo `messages` (traz mensagens e status).
7. **Números de teste**: na etapa 5, use o número de teste da Meta e cadastre até 5 destinatários de teste (pessoas que autorizaram).

### No n8n

1. `Copy-Item .env.n8n.example .env.n8n` e preencha. `WEBHOOK_URL` precisa ser a URL pública HTTPS do n8n.
2. Credenciais (*Credentials* > *New*):
   - **MERVA API** (*Header Auth*): `X-API-Key` = `API_KEY` da API.
   - **WhatsApp Cloud API** (*Header Auth*): `Authorization` = `Bearer <token do usuário do sistema>`.
   - **MERVA -> n8n (webhook)** (*Header Auth*): `X-MERVA-Token` = o mesmo valor de `N8N_WEBHOOK_TOKEN` no `.env` da API.
3. Importe `03`, `04` e `05`, escolha as credenciais nos nós e ative os três.
4. No `.env` da API: `N8N_WEBHOOK_TOKEN` preenchido e `N8N_WHATSAPP_SEND_URL=http://n8n:5678/webhook/merva/whatsapp/enviar`.

### Roteiro da etapa 5 (testes com números de teste)

1. Com tudo em `WHATSAPP_DRY_RUN=true`: rode o 05 manualmente e confira no painel "Conectado" e o template `APPROVED`.
2. Peça um envio (`POST /api/whatsapp/requests`) para um destinatário de teste. O pedido precisa terminar `simulated` e o histórico mostrar `preflight/ok` e `simulado`.
3. Troque `WHATSAPP_DRY_RUN=false` **só no `.env.n8n`** e reinicie o n8n (o backend ainda simula, então nada sai). Confirme que continua `simulated`.
4. Troque também no `.env` da API e peça um envio para o número de teste. Confira `sent`, depois `delivered`/`read` vindos do webhook.
5. Responda "SAIR" do número de teste: o contato deve virar `descadastrado` e novos pedidos devem ser recusados.
6. Envie um POST ao webhook do n8n sem assinatura: deve receber 401 e aparecer `assinatura_invalida` no histórico.

### Produção (etapa 6)

Só depois do roteiro acima: importe os contatos reais com autorização registrada, crie a campanha (`POST /api/campaigns`, começa com `dry_run: true`), rode com `limit` pequeno e acompanhe o painel. Para parar tudo na hora: botão **Pausar automação** no painel ou `POST /api/whatsapp/automation/pause`.

## 8. Limitações conhecidas

- Pedido que fica em `processing` porque o n8n caiu no meio da execução não volta sozinho: confira no WhatsApp Manager e trate manualmente.
- Em dry-run o n8n não consulta a Meta; a checagem de aprovação nesse modo usa o status sincronizado pelo workflow 05.
- O caminho direto (`WHATSAPP_DISPATCH=direct`) continua disponível, mas não tem pausa, preflight nem retentativas: use o n8n.
