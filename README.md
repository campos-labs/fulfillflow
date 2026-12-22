# FulfillFlow

FulfillFlow acompanha pedidos, remessas e eventos de transportadoras, com processamento
assíncrono e notificações simuladas. A arquitetura-alvo da **v2.0** acrescenta uma
central autenticada de ocorrências e está definida no [DESIGN](DESIGN.md).

A linha v2.0 integra acesso OIDC, permissões locais e sessões persistidas às
operações logísticas e ao atendimento de ocorrências.
[RELEASE_PLAN](RELEASE_PLAN.md), tags e evidências 1.x permanecem históricos.
A infraestrutura possui [repositório próprio](https://github.com/campos-labs/fulfillflow-infra).

Core mantém Orders, Shipments e Carriers. Tracking mantém HMAC,
adapters Alpha/Beta, inbox e timeline. Notifications possui os registros e a
simulação de entrega. Cada serviço possui banco, role, API e worker
próprios. Core continua sendo a entrada pública e serve a interface.

Eventos novos recebem **202 após admissão durável**, com inbox, comando e outbox
Tracking gravados juntos. O worker publica `tracking.apply.v1` pelo RabbitMQ.
Core grava recibo, efeitos e outbox `tracking.result.v1` na mesma transação local;
Tracking finaliza a timeline e o inbox ao processar esse resultado. Publicação e
ACK ocorrem fora da transação SQL. Não há atomicidade global nem exactly-once.
O endpoint e o cliente internos de apply HTTP foram removidos; consultas e
encaminhamento autenticados continuam HTTP.

Somente transições Tracking `APPLIED` geram `shipment.status_changed.v1`, com
destinatário congelado, na mesma transação Core do recibo, efeitos e resultado
Tracking. Notifications persiste a inbox antes do ACK e grava simulação + DONE
atomicamente. Não há escritor local ou fallback no Core. Backlog e falhas
controladas do novo publicador não impedem `tracking.result`; processo, banco,
broker e recursos compartilhados ainda têm falhas comuns. Simulação idempotente
no banco não demonstra exactly-once em um provedor externo.

## Atendimento de ocorrências

Entre como `operator`, abra uma remessa e selecione **Abrir ocorrência**. Informe
o motivo e assuma o atendimento. O responsável pode registrar providências e
encerrar o caso com justificativa. A conta `viewer` consulta a mesma jornada.

Na página inicial, filtre as ocorrências por estado, responsável ou remessa.
O detalhe reúne pedido, remessa, rastreamento, progresso das notificações e
histórico do atendimento. A atualização logística preserva os formulários em
edição. Em caso de indisponibilidade, consulte novamente após a recuperação.
O [roteiro da central](docs/DEMO.md) mostra como conferir esse comportamento.

As rotas em `/api/v1/occurrences` usam a sessão e, para escrita, o token CSRF.
A criação recebe `shipment_id`, `reason`, `description` opcional e `operation_id`.
As ações `assume`, `notes` e `close` recebem `operation_id` e `expected_version`.
Providências e encerramentos também exigem `content`. Se a resposta se perder,
repita os mesmos dados com a chave original. Para uma nova ação, consulte a
versão atual e use outra chave. Tratar uma ocorrência preserva o estado da
remessa e do pedido.

Na reatribuição excepcional, use o ID local de outro operador habilitado e a
versão da ocorrência. Em caso de resultado incerto, reutilize o mesmo ID de
operação. O comando exige acesso administrativo ao ambiente do Core.

```powershell
$operationId = [guid]::NewGuid()
docker compose -p fulfillflow-v2-dev exec -T core python -m fulfillflow.occurrences.operations reassign --occurrence-id $occurrenceId --assignee-id $operatorId --expected-version $version --operation-id $operationId --executor "$env:USERNAME" --reason 'Atendimento transferido'
```

## Subida local com Docker Compose

Prepare contas sintéticas e segredos fora do repositório. Use sempre um projeto
exclusivo, sem volumes históricos. O provedor local usa HTTP somente em loopback;
ambientes externos exigem HTTPS e configuração correspondente de callbacks.

```powershell
uv sync --frozen --all-groups
uv run playwright install chromium
$identityRoot = Join-Path $env:LOCALAPPDATA 'FulfillFlow/v2-identity'
uv run python scripts/prepare_identity.py --output $identityRoot
$identity = Get-Content "$identityRoot/credentials.json" -Raw | ConvertFrom-Json
$env:KEYCLOAK_DB_PASSWORD = $identity.database_password
$env:IDENTITY_REALM_FILE = "$identityRoot/realm.json"
docker compose -p fulfillflow-v2-dev -f compose.yaml -f compose.identity.yaml up --build --detach --wait
```

A importação do realm ocorre somente na primeira criação. Reexecutar a preparação
preserva senhas e identidades. Aguarde a descoberta OIDC responder em
`http://localhost:18880/realms/fulfillflow/.well-known/openid-configuration`.
O navegador usa esse issuer público; o Core acessa o mesmo provedor pela rede
interna, mantendo a validação do emissor original.

Habilite explicitamente as duas identidades no Core, com auditoria. O usuário
`disabled` existe apenas no provedor e deve receber recusa na aplicação.

```powershell
$realm = Get-Content $env:IDENTITY_REALM_FILE -Raw | ConvertFrom-Json
foreach ($role in @('operator', 'viewer')) {
    $subject = ($realm.users | Where-Object username -eq $role).id
    docker compose -p fulfillflow-v2-dev exec -T core python -m fulfillflow.access.operations --issuer http://localhost:18880/realms/fulfillflow --subject $subject --name "Synthetic $role" --role $role --enable --executor "$env:USERNAME" --reason 'Preparação sintética explícita'
}
```

Entre em `http://localhost:8000/auth/login` com uma conta preparada. As senhas ficam
no arquivo local protegido. `viewer` consulta; `operator` também executa as operações
logísticas existentes. Os dois podem sair. A sessão expira em oito horas por padrão,
sem renovação por navegação. `ACCESS_SESSION_SECONDS` configura o prazo.

A CLI também aceita `--role`, `--block` e `--revoke-sessions`. Atributos omitidos
permanecem inalterados; habilitar requer `--enable`. `--executor` e `--reason` são
obrigatórios. Bloqueio e revogação aguardam mutações já autorizadas, e a alteração
e sua auditoria são confirmadas juntas. Bloquear no Keycloak não revoga uma sessão
local já emitida.

Para ferramentas, obtenha uma sessão pelo navegador e reutilize o arquivo protegido.
Não versione esse arquivo. Após expiração, faça novo login explicitamente.

```powershell
$env:FULFILLFLOW_SESSION_FILE = Join-Path $env:LOCALAPPDATA 'FulfillFlow/v2-session/session.json'
uv run python scripts/login_operator.py --username operator --credentials-file "$identityRoot/credentials.json" --output $env:FULFILLFLOW_SESSION_FILE
uv run python scripts/prepare_demo_v13.py --base-url http://localhost:8000
```

Se o arquivo estiver ausente ou inválido, ou o preparo retornar HTTP 401,
repita o login de `operator` na mesma origem. Para HTTP 403, confira o papel
e o token CSRF da sessão. Se a resposta de um POST se perder, confira o pedido
`V13-FUNCTIONAL-DEMO-0001` e as remessas antes de executar o preparo novamente.
O preparo consulta as chaves existentes a cada execução e interrompe a tentativa
quando o resultado de uma escrita é incerto.

APIs JSON e HTMX enviam o token de `GET /auth/session` em `X-CSRF-Token`.
Formulários incluem o campo `csrf_token`. O simulador envia webhooks sem cookies,
com HMAC; somente as consultas de conclusão usam `FULFILLFLOW_SESSION_FILE`.
Use `--base-url http://localhost:8000` também no simulador, pois o arquivo está
vinculado à origem da aplicação. O auxiliar nunca repete uma mutação após login.

PostgreSQL inicializa `fulfillflow_core`, `fulfillflow_tracking` e
`fulfillflow_notifications`, com roles sem CONNECT ao banco alheio. Os jobs
`migrate-core`, `migrate-tracking` e `migrate-notifications` aplicam
os heads antes dos processos. Core publica `127.0.0.1:8000` e Keycloak `127.0.0.1:18880`; Tracking,
workers, PostgreSQL e RabbitMQ ficam na rede interna. O broker usa um vhost e
três usuários com permissões separadas para comando, resultado e fato Notifications.
O hostname do broker é estável (`broker` por padrão), pois a identidade do nó
participa do caminho dos dados RabbitMQ. Antes de recriar um broker v1.2 existente
criado sem hostname fixo, siga o README congelado. Para inspecionar a identidade
de um broker do projeto atual, registre o valor em `.env`:

```powershell
$env:RABBITMQ_HOSTNAME = docker inspect (docker compose -p fulfillflow-v2-dev ps -a -q broker) --format '{{.Config.Hostname}}'
```

Use o mesmo projeto (`-p`, quando aplicável) nessa inspeção e na subida. Não troque
essa identidade ao reutilizar um volume. Os CLIs RabbitMQ usam `+S 1:1 +A 1`
para não dimensionar seus processos de diagnóstico pelos CPUs do host; quotas,
imagem e configuração do servidor permanecem as declaradas.

Cada API usa 0,5 CPU, 384 MiB e pool 2/0; cada worker, 0,5 CPU, 384 MiB e pool 3/0.
PostgreSQL usa 2 CPUs/2560 MiB e RabbitMQ, 0,5 CPU/512 MiB. São parâmetros
funcionais: APIs/workers somam 3 CPUs/2304 MiB; com banco/broker, 5,5 CPUs/5376 MiB,
sem jobs e sem alegação de equivalência com versões anteriores. Workers usam
prefetch 8, lote 20, polling 500 ms, lease 30 s e timeout de confirm 5 s.
Heartbeat atualiza a cada 500 ms: arquivo com mais de 5 s ou loop sem atividade
por 45 s invalida a saúde. Dependência indisponível também invalida a saúde.

Health/readiness das APIs não comprovam conclusão do trabalho. Workers têm
heartbeat local e healthcheck sem HTTP: Core exige quatro loops, Tracking três
e Notifications dois (consumo/processamento), além de
dependências disponíveis. Saúde não implica ausência de `BLOCKED`, nem fila
RabbitMQ vazia comprova conclusão. SIGTERM/SIGINT param admissão de trabalho e
aguardam até 15 s; interrupções deixam trabalho durável. Compose reserva 20 s,
incluindo margem de fechamento. Falha inesperada de loop encerra o processo
com erro. Não há alegação de estabilidade prolongada.
Não aponte os serviços a bancos ou volumes históricos.

```powershell
Invoke-WebRequest http://127.0.0.1:8000/health/live
Invoke-WebRequest http://127.0.0.1:8000/health/ready
Start-Process http://localhost:8000/auth/login
```

## Operação local do transporte

Execute no projeto de desenvolvimento descartável `fulfillflow-v2-dev`.
Cada CLI acessa somente o banco do próprio serviço e exige schema atual.
Não há endpoint administrativo público.

```powershell
docker compose -p fulfillflow-v2-dev exec -T core-worker python -m fulfillflow.core.operations healthcheck
docker compose -p fulfillflow-v2-dev exec -T tracking-worker python -m fulfillflow.tracking.operations healthcheck
docker compose -p fulfillflow-v2-dev exec -T core-worker python -m fulfillflow.core.operations diagnose
docker compose -p fulfillflow-v2-dev exec -T tracking-worker python -m fulfillflow.tracking.operations diagnose
docker compose -p fulfillflow-v2-dev exec -T notifications-worker python -m fulfillflow.notifications.operations healthcheck
docker compose -p fulfillflow-v2-dev exec -T notifications-worker python -m fulfillflow.notifications.operations diagnose
docker compose -p fulfillflow-v2-dev exec -T core-worker python -m fulfillflow.core.operations diagnose --flow shipment.status_changed.v1
docker compose -p fulfillflow-v2-dev exec -T broker rabbitmqctl list_queues -p fulfillflow-v13 name messages_ready messages_unacknowledged
```

Use `diagnose --id <UUID>` nos três serviços para correlacionar mensagem,
evento ou correlação; quarentena aceita seu ID local. O relatório apresenta
estado, hash, geração, tentativas, atividade, publicação, decisão e finalização
disponíveis, sem payloads. Contagens são por etapa: não some inbox/outbox/filas
como total de eventos. `accepted_nonterminal` do Tracking conta eventos ainda
pendentes, inclusive bloqueados; `legacy_pending` identifica registros sem outbox,
sem recuperação automática. Banco e broker não formam fotografia global atômica.

Falhas transitórias de item permitem cinco tentativas por geração, com esperas
1/5/15/60 s. Conflitos e erros inesperados bloqueiam; rejeição permanente de negócio
é terminal. Banco/broker indisponível pausa o componente, com espera limitada a
30 s, sem esgotar os demais itens. Confirmação incerta aguarda a lease de 30 s
e pode republicar a mesma identidade. Reiniciar worker não desbloqueia itens.

Corrija a causa e informe o hash técnico, banco e motivo do rearme:

```powershell
$messageId = '<UUID-da-mensagem>'
$expectedHash = '<body_sha256-do-diagnostico>'
docker compose -p fulfillflow-v2-dev exec -T core-worker python -m fulfillflow.core.operations rearm --stage inbox --id $messageId --expected-hash $expectedHash --expected-database fulfillflow_core --reason 'Causa corrigida e verificada'
```

Para Tracking use `tracking-worker`, `fulfillflow.tracking.operations` e
`fulfillflow_tracking`; para publicação use `--stage outbox`. Somente `BLOCKED`
pode ser rearmado: identidade/payload permanecem iguais, geração aumenta e
as tentativas reiniciam junto com a auditoria do motivo e estado anterior.
A CLI não reenfileira `DONE`/`SENT` ou quarentena. Bytes de quarentena ficam no
banco proprietário; comandos não os exibem. Não inclua segredos no motivo.

Notifications aceita somente `--stage inbox`; use seu proprietário e banco:

```powershell
docker compose -p fulfillflow-v2-dev exec -T notifications-worker python -m fulfillflow.notifications.operations diagnose --id $messageId
docker compose -p fulfillflow-v2-dev exec -T notifications-worker python -m fulfillflow.notifications.operations rearm --stage inbox --id $messageId --expected-hash $expectedHash --expected-database fulfillflow_notifications --reason 'Causa corrigida e verificada'
```

O resultado identifica proprietário, banco, ID, hash, motivo e nova geração.
`SIMULATED` e `FAILED` são terminais e nunca autorizam outra simulação, mesmo se
uma inconsistência externa marcar a inbox como `BLOCKED` (`TERMINAL_NOTIFICATION`).
`LEGACY_EVENT_SUPPRESSED` preserva o legado, a quarentena diagnóstica e inbox DONE;
não oferece replay/rearme. Duplicata ASYNC é verificada pelo envelope original;
LEGACY não recebe envelope ou hash histórico inventado.

Core permite `--flow shipment.status_changed.v1` em `diagnose` e `rearm`; filtro
incompatível impede a mutação. Quarentena é explicitamente do proprietário inteiro,
pois envelopes inválidos não permitem filtro seguro por fluxo. Use `--id` para
inspecionar auditorias; o conteúdo da notificação não aparece no diagnóstico.

Separe quatro observações: contagens/idade por etapa são backlog durável;
`worker.stages` com `dependency_unavailable` é pausa de dependência; `reason`,
`attempts` e `BLOCKED` descrevem falha de item; loop obrigatório inesperadamente
encerrado faz o processo sair com erro. O heartbeat pode ficar fresco por até 5 s
após morte abrupta: confira também o estado/exit code do processo. `stale`,
`stopping` ou `unobserved` não comprovam sucesso nem diagnosticam sozinhos a causa.
A observação é local ao arquivo do worker; rodar CLI em outro processo/container
sem esse arquivo não observa sua saúde. `SENT`, fila vazia e saúde positiva não
significam simulação concluída. Falhas comuns de processo, banco ou broker continuam
compartilhadas; somente backlog e falhas controladas específicas dos publishers
são independentes.

Workers emitem JSON INFO em stdout: serviço, etapa, IDs, tentativa, duração,
resultado e categoria controlada, sem bodies, assinaturas ou exceções brutas.
Essa instrumentação difere da v1.1; Prometheus/OTel mais amplos permanecem
pendentes. Não há alegação de paridade de benchmark.

## Contratos HTTP

Além dos health checks, os contratos atuais sob `/api/v1` são:

- `GET /health/live` retorna `200 {"status":"ok"}` sem acessar o banco;
- `GET /health/ready` retorna `200 {"status":"ok"}` quando o schema está no
  head do Alembic e `SELECT 1` responde;
- readiness retorna `503 {"status":"unavailable"}` se o banco ficar
  indisponível depois do startup;
- startup falha se o banco estiver inacessível ou o schema não estiver no head.
- Orders: criação, listagem, detalhe com resumo de remessas, confirmação e
  cancelamento;
- Shipments: criação, listagem, detalhe e cancelamento manual;
- Tracking: ingestão autenticada em
  `POST /api/v1/carriers/{carrier_code}/events`, timeline paginada em
  `GET /api/v1/shipments/{shipment_id}/tracking` e consulta sanitizada do inbox
  em `GET /api/v1/carrier-events` e
  `GET /api/v1/carrier-events/{inbox_event_id}`;
- Notifications: consulta operacional paginada em `GET /api/v1/notifications`,
  com filtros por `status`, `shipment_id`, `created_from` e `created_to`, e
  detalhe em `GET /api/v1/notifications/{notification_id}`;
- `GET /api/v1/notification-status/{tracking_event_id}` separa fato/publicação Core
  da observação Notifications. `SIMULATED`/`FAILED` são terminais; `NOT_RECEIVED`,
  `PENDING` e `BLOCKED` descrevem processamento. Ausência do recibo retorna 404;
  falha de consulta retorna 503, sem transformar indisponibilidade em zero ou FAILED;
- erros públicos, inclusive validação, 404 e 405, usam problem details e todas
  as respostas propagam um `X-Request-ID` válido.

Os webhooks usam `Content-Type: application/json` e os headers
`X-FulfillFlow-Event-Id`, `X-FulfillFlow-Timestamp` e
`X-FulfillFlow-Signature`. A assinatura é `sha256=<hex>` para HMAC-SHA256 de
`timestamp + "." + event_id + "." + raw_body`; Alpha e Beta usam secrets
distintos. O corpo autenticado é preservado byte a byte e só depois é parseado e
normalizado. Cada header autenticado deve ocorrer exatamente uma vez, e o event
ID assinado aceita somente ASCII visível, sem whitespace lateral, com até 128
caracteres.

### Aceite, consulta e duplicatas

A resposta 202 contém `inbox_event_id`, `external_event_id`, `status=RECEIVED`,
`received_at` e `request_id`. `Location` indica
`/api/v1/carrier-events/{inbox_event_id}` e `Retry-After: 1` orienta polling.
A tela do inbox consulta a cada segundo por até 30 segundos por observação.
Falhas de consulta preservam a aceitação e exibem aviso; **Check again** inicia
outra observação sem reenviar o evento. Conclusão/rejeição encerram as consultas,
e o resultado aplicado oferece link para a timeline. Prazo esgotado não é rejeição.
O simulador registra `accepted`, `completed` ou `rejected` conforme o resultado.
Falhas de admissão usam `failed`, com `admission=uncertain` quando o resultado
é incerto. Durante a consulta, `observation_failed` sinaliza uma falha e
`observation_expired` indica que o prazo de observação terminou. HTTP 401 e 403
interrompem a consulta com `observation_authentication_required` e
`observation_forbidden`, respectivamente.
O [modo de somente consulta](#retomar-a-consulta-de-um-evento-aceito) permite
acompanhar o mesmo evento pelo `inbox_event_id`.

O GET expõe `result`, `tracking_event_id`, `completed_at` e progresso local:
`QUEUED`, `AWAITING_RESULT`, `COMPLETED` ou `BLOCKED_LOCAL`.

Mesmo ID/bytes pendente retorna 202; já processado retorna 200 `DUPLICATE` com
resultado original; rejeitado preserva o erro permanente. Bytes divergentes
retornam 409. Erros de normalização autenticada persistem rejeição sem comando
nem outbox. Erros de domínio decididos depois do aceite são consultados no GET.
Broker indisponível não impede admissão se Core/Tracking e PostgreSQL necessários
estiverem disponíveis. 202 e fila vazia **não significam conclusão**.

O ACK confirma a inbox técnica durável. O processador local retoma trabalho após
reinício; falhas transitórias por item têm cinco tentativas por geração, com
esperas de 1/5/15/60 s. Conflitos e esgotamento ficam `BLOCKED`, sem retomada
automática. Use a CLI de rearme auditável descrita na operação local; não altere
esses estados manualmente para simular recuperação. Legado sem transporte tem progresso nulo;
as migrations não criam comandos nem inventam resultados históricos.

Os defaults de secrets no `compose.yaml` são exclusivos do ambiente local
isolado. Para sobrescrevê-los, copie `.env.example` para `.env` e substitua todos
os placeholders. Mantenha `CORE_DB_PASSWORD`/`CORE_DATABASE_URL` e
`TRACKING_DB_PASSWORD`/`TRACKING_DATABASE_URL` e
`NOTIFICATIONS_DB_PASSWORD`/`NOTIFICATIONS_DATABASE_URL` coerentes. `POSTGRES_PASSWORD`
pertence apenas à administração inicial. Alterar o `.env` não altera senhas de
roles já criadas. `INTERNAL_API_SECRET` autentica Core/Tracking;
`NOTIFICATIONS_API_SECRET` é exclusivo das consultas Notifications. HMAC fica
somente no Tracking e `SESSION_SECRET` somente no Core. Ao trocar credenciais AMQP, provisione os usuários correspondentes no broker;
`CORE_AMQP_URL`/`TRACKING_AMQP_URL`/`NOTIFICATIONS_AMQP_URL` não alteram usuários já existentes.
Timeouts HTTP padrão:
10 s para chamadas ao Core, 30 s para encaminhamento ao Tracking e 2 s para
Notifications, sem retry automático. Core obtém lista/detalhe/contagens por HTTP
autenticado, sem SQL entre serviços nem conexão SQL retida durante a chamada.

## Interface operacional

A UI usa Jinja2 com HTML server-rendered, Bootstrap e HTMX locais, sem SPA,
toolchain Node ou dependência de CDN em runtime. A navegação segue Dashboard →
Orders → Shipments → Ocorrências → Inbox → Notifications → Simulator. Requisições
HTMX usam as mesmas rotas e casos de uso das páginas completas.

As rotas HTML são:

- `GET /`: ocorrências, contagens operacionais e eventos recentes do inbox;
- `GET /occurrences`, `GET /occurrences/new` e `GET /occurrences/{id}`: lista,
  abertura e detalhe integrado do atendimento;
- `GET /occurrences/{id}/logistics`: fragmento com os cinco eventos mais recentes
  e suas notificações. **Atualizar** consulta a logística sem alterar o formulário.
  Pendências iniciam uma observação de até 30 segundos;
- `GET /orders`, `GET /orders/new`, `POST /orders` e
  `GET /orders/{order_id}`: lista, criação e detalhe composto com Shipments;
- `POST /orders/{order_id}/confirm` e `POST /orders/{order_id}/cancel`:
  confirmação e cancelamento de Order;
- `GET /shipments`, `GET /shipments/new`, `POST /shipments` e
  `GET /shipments/{shipment_id}`: lista com filtros, criação e detalhe;
- `POST /shipments/{shipment_id}/cancel` e
  `GET /shipments/{shipment_id}/tracking`: cancelamento e timeline sanitizada;
- `GET /carrier-events` e `GET /carrier-events/{inbox_event_id}`: lista, filtros
  e detalhe sanitizado do inbox;
- `GET /notifications` e `GET /notifications/{notification_id}`: lista, filtros
  e detalhe somente leitura das simulações de Notification;
- `GET /notification-status/{tracking_event_id}`: observação manual do progresso
  independente, também acessível após APPLIED no inbox; polling por até 30 s,
  encerrado em terminal/bloqueio/navegação, com renovação somente por GET e
  última observação preservada em erro;
- `GET /simulator`: painel estritamente instrucional para o cliente externo;
- `GET /static/...`: assets versionados empacotados com a aplicação.

`/shipments/new?order_id=<uuid>` permite pré-preencher o Order. Formulários
mutáveis usam sessão opaca persistida, CSRF e Post/Redirect/Get. APIs JSON
operacionais também exigem sessão e CSRF nas mutações. Webhooks mantêm HMAC
independente, sem criar sessão.

Os assets oficiais incluídos no pacote são:

- Bootstrap 5.3.8 (`bootstrap-5.3.8.min.css` e
  `bootstrap-5.3.8.bundle.min.js`), do pacote oficial `bootstrap@5.3.8`
  [distribuído pelo jsDelivr](https://cdn.jsdelivr.net/npm/bootstrap@5.3.8/dist/),
  sob licença MIT registrada em `BOOTSTRAP-LICENSE.txt`;
- HTMX 2.0.10 (`htmx-2.0.10.min.js`), do pacote oficial `htmx.org@2.0.10`
  [distribuído pelo jsDelivr](https://cdn.jsdelivr.net/npm/htmx.org@2.0.10/dist/),
  sob licença 0BSD registrada em `HTMX-LICENSE.txt`.

Os arquivos ficam em `src/fulfillflow/web/static/vendor`, são referenciados por
versão e integridade e são servidos somente pela própria aplicação.

## Simulador externo de Carriers

O simulador roda no terminal. A página **Simulator** (`/simulator`) reúne os
comandos de preparo, envio e retomada. Com o Compose saudável, siga a
[subida local](#subida-local-com-docker-compose) para habilitar `operator` e
`viewer`, obter a sessão do operador no navegador e preparar as duas remessas.
Execute o simulador na mesma sessão do PowerShell, com
`FULFILLFLOW_SESSION_FILE` apontando para o arquivo protegido. Use a mesma
origem nos comandos de login, preparo e consulta. Na configuração local, ela
é `http://localhost:8000`.

Defina `CARRIER_ALPHA_WEBHOOK_SECRET` ou `CARRIER_BETA_WEBHOOK_SECRET` no ambiente
do terminal com o valor local da transportadora escolhida. O comando usa HMAC
no envio e a sessão no polling. Substitua o valor abaixo pelo secret local e
use o código informado no preparo:

```powershell
$env:CARRIER_ALPHA_WEBHOOK_SECRET = "<mesmo-secret-local-da-aplicacao>"
uv run python scripts/simulate_carrier_events.py `
  --base-url http://localhost:8000 `
  --carrier carrier-alpha `
  --tracking-code V13ALPHA0001 `
  --scenario valid
```

Para Beta, use `--carrier carrier-beta`, `--tracking-code V13BETA0001` e o
secret de Beta. Use uma remessa pendente para demonstrar o cenário `valid`.
Repetir o preparo recupera as mesmas remessas com os estados já gravados.

`accepted` registra o HTTP 202 e o `inbox_event_id`. A consulta valida o
`Location` e aguarda o resultado do Tracking por até 30 s por evento,
ajustáveis com `--completion-timeout-seconds`. `completed` indica que o
resultado foi observado. Para uma transição `APPLIED`, abra o evento no **Inbox**
e selecione **Check notification progress** para verificar a simulação
`SIMULATED` vinculada ao mesmo `tracking_event_id`.
`--mode synchronous` permite usar a referência congelada v1.1.

Os cinco cenários existem para `carrier-alpha` e `carrier-beta`:

- `valid`: envia POSTED → IN_TRANSIT → OUT_FOR_DELIVERY → DELIVERED e
  exige `APPLIED` em cada resposta;
- `duplicate`: repete integralmente o primeiro artefato assinado e exige
  `DUPLICATE` na segunda resposta;
- `out-of-order`: envia um evento mais recente seguido de um anterior e exige
  `IGNORED_STALE` no segundo;
- `unknown-status`: exige HTTP 422 e o problem code de status externo
  desconhecido;
- `invalid-signature`: exige HTTP 401 e o problem code de assinatura inválida.

O exit code é `0` somente quando todas as respostas coincidem exatamente com o
contrato do cenário, inclusive os erros 422 e 401 intencionais. Divergência de
status/result/problem code, resposta inválida, timeout ou erro de rede retorna
exit code diferente de zero. `--seed`, `--event-id-prefix` e `--start-at` tornam
determinísticos os IDs e a sequência de payloads; o timestamp HMAC continua usando
o relógio atual para respeitar a janela anti-replay. `--timeout-seconds` limita a
espera; sem prefixo explícito e sem seed, IDs únicos são gerados para o uso manual.

### Retomar a consulta de um evento aceito

Guarde o `inbox_event_id` da linha `accepted`. Se a sessão expirar ou for
revogada (HTTP 401), faça novo login explícito. HTTP 403 indica falta de
permissão para consultar. Um prazo esgotado (`RESULT_NOT_OBSERVED`) indica que
o simulador deixou de observar antes de obter o resultado terminal. Em cada
caso, o último estado conhecido é o aceite.

Depois de obter uma sessão autorizada, acompanhe apenas o evento aceito.
O `viewer` tem permissão de leitura e pode assumir a consulta:

```powershell
$inboxEventId = Read-Host 'inbox_event_id da linha accepted'
uv run python scripts/login_operator.py --base-url http://localhost:8000 --username viewer --credentials-file "$identityRoot/credentials.json" --output $env:FULFILLFLOW_SESSION_FILE
uv run python scripts/simulate_carrier_events.py --base-url http://localhost:8000 --observe-only $inboxEventId
```

O modo usa apenas GET para esse ID. Cenário, código de rastreio, CSRF e secret
HMAC são dispensáveis. A consulta não envia as etapas restantes do cenário.
Se a resposta ao POST original se perder antes de receber o 202, procure o
`event_id` informado na [tela do inbox](http://localhost:8000/carrier-events)
para investigar o resultado antes de decidir sobre um novo envio.

Para encerrar e remover o volume local deste projeto:

```powershell
docker compose -p fulfillflow-v2-dev down --volumes
```

## Preparação funcional e execução por processos

Com o Compose saudável, este comando cria um Order confirmado e duas Shipments
pendentes, Alpha `V13ALPHA0001` e Beta `V13BETA0001`, pela API pública:

```powershell
uv sync --frozen
uv run python scripts/prepare_demo_v13.py --base-url http://localhost:8000
```

Referências e dados sintéticos são fixos; UUIDs e timestamps são atribuídos pela
aplicação. Repetir preserva os mesmos registros, inclusive após eventos, e uma
divergência nos dados esperados falha sem sobrescrevê-los. Uma preparação parcial
pode ser retomada; ela não é uma transação entre bancos nem o seed do benchmark.
Use o simulador acima com cada tracking code para preencher timeline e concluir
o Order após entregar ambas as Shipments. A conclusão Tracking/Order não espera
Notifications; consulte as simulações separadamente. O dashboard mantém contagens
locais e mostra indisponibilidade explícita se a consulta Notifications falhar.

Para executar aplicações no host, provisione os três bancos PostgreSQL 18 com as
roles segregadas dos scripts `infrastructure/init-databases.sh` e
`infrastructure/init-notifications-db.sh`. Em terminais separados,
configure os secrets próprios, os tokens internos e as URLs:

```powershell
# Terminal Core; DATABASE_URL aponta exclusivamente ao banco Core no host.
$env:SERVICE_ROLE = "core"
$env:DATABASE_URL = "postgresql+psycopg://<core-role>:<password>@127.0.0.1:5432/fulfillflow_core"
$env:APP_PORT = "8000"
$env:TRACKING_BASE_URL = "http://127.0.0.1:8001"
$env:NOTIFICATIONS_BASE_URL = "http://127.0.0.1:8002"
# Configure também NOTIFICATIONS_API_SECRET com o token independente de Notifications.
uv run alembic -c alembic_core.ini upgrade head
uv run alembic -c alembic_core.ini current --check-heads
uv run alembic -c alembic_core.ini check
uv run python -m fulfillflow
```

```powershell
# Terminal Tracking; HMAC configurado aqui, além do mesmo INTERNAL_API_SECRET.
$env:SERVICE_ROLE = "tracking"
$env:DATABASE_URL = "postgresql+psycopg://<tracking-role>:<password>@127.0.0.1:5432/fulfillflow_tracking"
$env:APP_PORT = "8001"
$env:CORE_BASE_URL = "http://127.0.0.1:8000"
uv run alembic -c alembic_tracking.ini upgrade head
uv run alembic -c alembic_tracking.ini current --check-heads
uv run alembic -c alembic_tracking.ini check
uv run python -m fulfillflow.tracking
```

```powershell
# Terminal Notifications; use o token independente também configurado no Core.
$env:SERVICE_ROLE = "notifications"
$env:DATABASE_URL = "postgresql+psycopg://<notifications-role>:<password>@127.0.0.1:5432/fulfillflow_notifications"
$env:APP_PORT = "8002"
$env:INTERNAL_API_SECRET = $env:NOTIFICATIONS_API_SECRET
uv run alembic -c alembic_notifications.ini upgrade head
uv run alembic -c alembic_notifications.ini current --check-heads
uv run alembic -c alembic_notifications.ini check
uv run python -m fulfillflow.notifications
```

Os workers são processos adicionais, com a mesma configuração do serviço
proprietário e `AMQP_URL` apontando ao vhost provisionado. Em terminais próprios:

```powershell
# Ambiente Core, DATABASE_URL Core e AMQP_URL do usuário Core.
uv run python -m fulfillflow.core.worker
# Ambiente Tracking, DATABASE_URL Tracking e AMQP_URL do usuário Tracking.
uv run python -m fulfillflow.tracking.worker
# Ambiente Notifications, banco e usuário AMQP exclusivos de Notifications.
uv run python -m fulfillflow.notifications.worker
```

## Testes e qualidade

Os testes unitários do simulador, arquiteturais, de health e de problem details
não dependem de banco. Testes de repository/service, APIs persistentes, UI e E2E
usam PostgreSQL 18 real. Use o projeto exclusivo `fulfillflow-v2-tests` e confirme que as portas 18541/18542 estão livres, sem remover recursos históricos. Configure os três bancos proprietários e o legado isolados abaixo; fixtures
ausentes são explicitamente ignoradas e não constituem validação completa.
O E2E sobe as três APIs em portas TCP distintas e chama o webhook público
por processo externo. Os testes limpam apenas os bancos dedicados informados.

O Keycloak da demonstração e o dos testes publicam a mesma porta `18880`.
Se a demonstração estiver ativa, use o mesmo PowerShell da subida local e pare
esse projeto antes de iniciar os testes. O comando preserva os volumes.

```powershell
docker compose -p fulfillflow-v2-dev -f compose.yaml -f compose.identity.yaml stop
```

Use as variáveis de identidade da [subida local](#subida-local-com-docker-compose)
e reserve também a porta `19800` para o callback do navegador.

```powershell
$env:TEST_IDENTITY_CREDENTIALS = "$identityRoot/credentials.json"
docker compose -p fulfillflow-v2-tests -f compose.test.yaml -f compose.identity.yaml up -d --wait
docker exec --user rabbitmq fulfillflow-v2-tests-broker-1 rabbitmqctl import_definitions /etc/rabbitmq/v13-definitions.json
$env:TEST_DATABASE_URL = "postgresql+psycopg://fulfillflow_core:v11-isolated-core-test@127.0.0.1:18541/fulfillflow_core"
$env:TEST_TRACKING_DATABASE_URL = "postgresql+psycopg://fulfillflow_tracking:v11-isolated-tracking-test@127.0.0.1:18541/fulfillflow_tracking"
$env:TEST_NOTIFICATIONS_DATABASE_URL = "postgresql+psycopg://fulfillflow_notifications:v13-isolated-notifications-test@127.0.0.1:18541/fulfillflow_notifications"
$env:TEST_AMQP_URL = 'amqp://v12_test:v12-isolated-broker-test@127.0.0.1:18542/fulfillflow-v12-test'
$env:TEST_V11_POSTGRES_CONTAINER = 'fulfillflow-v2-tests-db-1'
$env:TEST_V12_RABBITMQ_CONTAINER = 'fulfillflow-v2-tests-broker-1'
$env:TEST_LEGACY_DATABASE_URL = "postgresql+psycopg://fulfillflow_legacy:v11-isolated-legacy-test@127.0.0.1:18541/fulfillflow_legacy"
```

Aguarde a [descoberta OIDC](http://localhost:18880/realms/fulfillflow/.well-known/openid-configuration)
responder antes de executar a regressão. Ela expira a sessão após o primeiro
aceite e verifica um único envio. Na demonstração manual, o cenário `valid`
completo envia quatro eventos.

```powershell
uv run pytest tests/e2e/test_external_simulator_journey.py -k viewer_resumes -q
```

Para executar as demais verificações, mantenha o ambiente de testes ativo.

```powershell
uv sync --frozen --all-groups
uv run pytest tests/unit tests/api -q
uv run pytest tests/unit/test_carrier_simulator.py -q
uv run pytest tests/ui -q
uv run pytest tests/e2e -q
uv run pytest
uv run pytest --cov=fulfillflow --cov-report=term-missing
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run lint-imports
docker compose -p fulfillflow-v2-dev config --quiet
```

Depois dos testes, pare o projeto isolado. Para retomar a demonstração já
preparada, execute também o segundo comando e aguarde a descoberta OIDC.

```powershell
docker compose -p fulfillflow-v2-tests -f compose.test.yaml -f compose.identity.yaml stop
docker compose -p fulfillflow-v2-dev -f compose.yaml -f compose.identity.yaml up -d --wait
```

A v1.3 usa `1301_core`, `1203_tracking` e `1301_notifications`, com metadados e
graphs separados. Notifications tem inbox/quarentena/auditoria e terminais;
não possui outbox. As migrations anteriores permanecem preservadas. Os testes
verificam upgrade/check/downgrade/upgrade, FKs somente locais e isolamento das roles.

### Corte offline em cópia descartável

O procedimento não é migração online. Trabalhe somente em cópias novas dos bancos
Core/Tracking congelados e um banco Notifications vazio, com roles próprias.
Não reutilize volumes históricos. Antes de exportar, pare admissão de webhooks e
APIs antigas, drene os workers antigos e confira pelo CLI de cada proprietário:
Tracking `accepted_nonterminal = 0`, `legacy_pending = 0`; inbox somente DONE e
outbox somente SENT em ambos. BLOCKED e quarentena não se resolvem por apagar
história. Resolva pendências antes do corte; em seguida pare todos os escritores.
Nenhum processo antigo pode continuar escrevendo ou lendo Notifications no Core.

Com as URLs dos bancos **descartáveis** já configuradas como na seção de testes,
execute pelo checkout v1.3. O exportador aceita Core `1202_core`/`1301_core`, verifica
seu transporte drenado e correspondência entre recibos APPLIED e registros antigos.
Notifications exige `1301_notifications` e inbox vazia. Os comandos abortam se as
pré-condições falharem; não altere SQL para contorná-las.

```powershell
$archive = Join-Path $env:TEMP ('fulfillflow-legacy-' + [guid]::NewGuid() + '.json')
$env:DATABASE_URL = $env:TEST_DATABASE_URL
uv run python -m fulfillflow.core.notification_legacy --output $archive --expected-database fulfillflow_core
if ($LASTEXITCODE -ne 0) { throw 'Exportação offline recusada' }
$archiveHash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
uv run alembic -c alembic_core.ini upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Migration Core falhou' }
$env:DATABASE_URL = $env:TEST_NOTIFICATIONS_DATABASE_URL
uv run alembic -c alembic_notifications.ini upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Migration Notifications falhou' }
uv run python -m fulfillflow.notifications.cutover --input $archive --expected-database fulfillflow_notifications
if ($LASTEXITCODE -ne 0) { throw 'Importação offline recusada' }
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $archiveHash) { throw 'Arquivo alterado' }
```

O arquivo contém os dados sintéticos originais: preserve-o localmente, sem incluí-lo
no Git. Importar novamente o mesmo arquivo antes de iniciar consumo é idempotente;
conteúdo, contagem ou IDs divergentes recusam a transação inteira. A tabela antiga
fica arquivada, sem acesso pelo runtime Core. Só depois de conferir o inventário
inicie os processos v1.3 apontando exclusivamente às cópias e consulte cada ID antigo
por `GET /api/v1/notifications/{id}` no Core (HTTP interno autenticado). Confira
conteúdo/datas originais e `origin=LEGACY` na consulta de progresso, sem publicação
ou processamento fabricados. Replay do mesmo tracking_event_id produz somente
`LEGACY_EVENT_SUPPRESSED` + inbox DONE, sem nova simulação.

O ensaio automatizado completo usa os mesmos CLIs em processos reais, consulta HTTP
e RabbitMQ, inclui reimportação e replay e não toca o histórico:

```powershell
uv run pytest tests/e2e/test_notification_cutover_cli.py -q
```

## Documentação

- [Demonstração da central v2.0](docs/DEMO.md), com roteiro de recuperação e referências históricas da linha 1.x.
- [DESIGN](DESIGN.md): arquitetura-alvo aprovada da v2.0.
- [RELEASE_PLAN](RELEASE_PLAN.md): registro histórico congelado da v1.3; não orienta incrementos da v2.0.
- [Ferramenta de benchmark](benchmarks/README.md): datasets, validação e artefatos.
- [Revisão da v1.1](benchmarks/V11_REVIEW.md): síntese e índice das evidências.
- [Baseline v1.0 publicada](benchmarks/baselines/v1.0/README.md): referência histórica.

## Transporte durável

Core/Tracking possuem `message_outbox`, `message_inbox` e `message_quarantine`;
Notifications tem somente os mecanismos de recepção/recuperação. ACK confirma persistência
técnica; não representa conclusão de negócio. Itens `BLOCKED` não retomam sozinhos;
o rearme por proprietário e o filtro do novo fluxo Core estão descritos na operação local.

Os testes de transporte exigem RabbitMQ real, além dos bancos já documentados:

```powershell
docker compose -p fulfillflow-v2-tests -f compose.test.yaml -f compose.identity.yaml up -d --wait
$env:TEST_AMQP_URL = 'amqp://v12_test:v12-isolated-broker-test@127.0.0.1:18542/fulfillflow-v12-test'
uv run pytest tests/integration/test_message_transport.py tests/integration/test_notification_transport.py tests/integration/test_notifications_worker.py -q
```

Configure também os três `TEST_*DATABASE_URL` proprietários conforme a
seção de testes. Use projeto e volumes novos; não reutilize recursos históricos.
A imagem de teste é RabbitMQ 4.2.4 Alpine, fixada por digest no Compose; o cliente
é `aio-pika==9.5.8`. Os testes verificam confirmação, retorno, commit/ACK incerto,
duplicação, lease, esgotamento e recuperação local com a fila vazia.

### Diagnóstico HTTP opt-in (branch isolada)

Nesta referência derivada da v1.3.0-rc.1, `OTEL_ENABLED=true` em Core e Tracking
instrumenta apenas GET de listagem de carrier-events e sua consulta interna.
Configure `OTEL_SERVICE_NAME` distinto por serviço e `OTEL_EXPORTER_OTLP_ENDPOINT`
como URL base do receptor OTLP HTTP (sem `/v1/traces`). O sampler suportado é
`parentbased_traceidratio`; `OTEL_TRACES_SAMPLER_ARG=1` captura o diagnóstico integral.
Desabilitado por padrão. Não há spans SQL, AMQP, workers ou Notifications.
Não alterar referências históricas para habilitá-lo. Veja [o contrato](https://github.com/campos-labs/fulfillflow/blob/045e1ca8629409b6abdf2829ef5c93d14cfb60d9/DESIGN.md#81-exploração-http-isolada-após-a-referência-funcional).

## Verificação do acesso v2.0

Além das variáveis `TEST_DATABASE_URL`, `TEST_TRACKING_DATABASE_URL`,
`TEST_NOTIFICATIONS_DATABASE_URL`, `TEST_LEGACY_DATABASE_URL` e `TEST_AMQP_URL`
dos testes existentes, configure `TEST_IDENTITY_CREDENTIALS` com o caminho absoluto
do arquivo sintético preparado. Combine `compose.test.yaml` e
`compose.identity.yaml` sob um projeto exclusivo. A CI demonstra essa preparação.
O provedor deve estar acessível em `localhost:18880`; os testes de navegador
reservam `localhost:19800` para callbacks e não devem executar em paralelo.

```powershell
$env:TEST_IDENTITY_CREDENTIALS = "$identityRoot/credentials.json"
uv run pytest tests/ui/test_access.py tests/integration/test_access.py -q
uv run pytest --cov=fulfillflow --cov-report=term-missing
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run lint-imports
```

A suíte exercita login real, recusa de identidade não habilitada, CSRF, logout,
expiração, preservação dos atributos administrativos e revogação concorrente
com uma alteração de negócio. Cookies e tokens não entram nas evidências.
O Keycloak e o PostgreSQL não são substituídos por memória ou SQLite.
