# FulfillFlow v2.0 · Demonstração da central operacional

Acompanhe uma remessa enquanto uma ocorrência permanece em atendimento.
A demonstração usa contas e dados sintéticos, Keycloak, PostgreSQL e RabbitMQ.
Notifications simula o envio ao destinatário.

## 1. Preparar a demonstração

Na raiz do projeto, use PowerShell, Docker Compose, Python 3.13 e uv. Reserve
as portas locais 8000 e 18880. Se o ambiente de testes estiver ativo, siga as
[instruções para liberar a porta do Keycloak](../README.md#testes-e-qualidade).

Para uma demonstração nova, use um projeto Compose exclusivo com volumes próprios.
Defina o segredo sintético de Alpha **antes** de subir a aplicação e mantenha
o mesmo terminal durante o roteiro.

```powershell
$env:CARRIER_ALPHA_WEBHOOK_SECRET = -join (1..2 | ForEach-Object { [guid]::NewGuid().ToString('N') })
$stack = @('-p', 'fulfillflow-v2-dev', '-f', 'compose.yaml', '-f', 'compose.identity.yaml')
```

Siga a [subida local](../README.md#subida-local-com-docker-compose) até executar
`prepare_demo_v13.py`. O roteiro habilita `operator` e `viewer` no Core e
obtém uma sessão de operador para as ferramentas. Confira o pedido
`V13-FUNCTIONAL-DEMO-0001` e as remessas `V13ALPHA0001` e `V13BETA0001`.
Repetir o preparo recupera os registros existentes e preserva seus estados.
Para o cenário abaixo, Alpha deve estar em `PENDING`.

## 2. Assumir o atendimento

1. [Entre na central](http://localhost:8000/auth/login) como `operator`.
   Em **Shipments**, abra `V13ALPHA0001` e selecione **Abrir ocorrência**.
2. Informe o motivo “Conferir comprovante de entrega”. Após a abertura, confira
   o vínculo com o pedido e a remessa. Selecione **Assumir atendimento**.
3. Na página inicial, filtre por **Em atendimento** e confira o responsável e a
   remessa. Abra a ocorrência e mantenha o detalhe visível.

## 3. Acompanhar a entrega com a simulação pendente

Pare somente o worker de Notifications. Mantenha a API disponível para consultas.

```powershell
docker compose @stack stop notifications-worker
uv run python scripts/simulate_carrier_events.py --base-url http://localhost:8000 `
  --carrier carrier-alpha --tracking-code V13ALPHA0001 --scenario valid
```

Confira os quatro eventos. Cada `accepted` indica admissão HTTP 202.
Para o mesmo `inbox_event_id`, `completed` com resultado `APPLIED` indica
que o Tracking registrou a transição. Se a sessão expirar após o aceite,
[retome a consulta pelo ID](../README.md#retomar-a-consulta-de-um-evento-aceito).

No detalhe, atualize o acompanhamento logístico. Confira as transições até
`DELIVERED` e a ocorrência ainda **Em atendimento**. A segunda remessa continua
pendente. Digite “Comprovante conferido com o destinatário” em **Providência**
e mantenha o rascunho durante as atualizações.

## 4. Verificar falhas parciais e recuperação

Com uma observação já disponível, interrompa uma API por vez. Após cada parada,
atualize o acompanhamento no detalhe. A região afetada deve indicar indisponibilidade
e preservar a última informação obtida. Confira se o histórico e o rascunho
continuam acessíveis. Em outra aba, confira as contagens disponíveis na central.

```powershell
docker compose @stack stop notifications
# Confira o detalhe e a central antes de prosseguir.
docker compose @stack start notifications
```

Aguarde a API responder e atualize o detalhe. Repita a verificação com Tracking.

```powershell
docker compose @stack stop tracking
# Confira o detalhe e a central antes de prosseguir.
docker compose @stack start tracking
docker compose @stack start notifications-worker
```

Após a recuperação, atualize a consulta se o prazo de observação tiver terminado.
Em **Inbox**, abra um evento aplicado e use **Check notification progress**.
Confira o mesmo `tracking_event_id` em **Notifications**. Em uma base nova,
espere quatro registros `SIMULATED` para Alpha, um por transição. A recuperação
usa o trabalho já persistido e dispensa repetir o cenário.

## 5. Encerrar e consultar

Registre a providência. Em **Justificativa**, informe “Comprovante validado” e
encerre a ocorrência. Confira autoria, horários e histórico. O encerramento
preserva os estados logísticos e a quantidade de notificações. A providência
é opcional e o encerramento exige justificativa.

Em uma janela privada, entre como `viewer`. Localize o caso encerrado, consulte
o histórico e confira que as ações de atendimento estão ocultas. Saia das duas
sessões. Para parar apenas a demonstração e preservar seus volumes, execute
`docker compose @stack stop`.

## Referências históricas

- [Demonstração da v1.3, capturas e teste de duplicata](https://github.com/campos-labs/fulfillflow/blob/045e1ca8629409b6abdf2829ef5c93d14cfb60d9/docs/DEMO.md)
- [Demonstração da v1.2 e capturas da v1.0](https://github.com/campos-labs/fulfillflow/blob/9b445f9b5466cd302c89f1deed7a9c051cb397ae/docs/DEMO.md)
- [Avaliação da v1.1](../benchmarks/V11_REVIEW.md) e [matriz de evidências da linha 1.x](../RELEASE_PLAN.md)
