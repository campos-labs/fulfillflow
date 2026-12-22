"""Complete public-HTTP journey driven by the independent Carrier simulator."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError as UrllibHTTPError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import NAMESPACE_URL, uuid5

import pytest
from httpx import AsyncClient, HTTPError, HTTPStatusError
from playwright.sync_api import Page, expect
from scripts import simulate_carrier_events as simulator
from scripts.prepare_demo_v13 import prepare
from sqlalchemy import update

from fulfillflow.access.browser import browser_login, logged_in_page
from fulfillflow.access.client import save_session, session_headers
from fulfillflow.access.service import AccessService, token_hash
from fulfillflow.access.tables import sessions
from fulfillflow.config import Settings
from fulfillflow.db import Database
from fulfillflow.shared import SystemClock


@pytest.mark.integration
@pytest.mark.parametrize(
    "carrier_code,tracking_code,prefix,secret_setting,secret_variable",
    [
        (
            "carrier-alpha",
            "E2EALPHA0001",
            "e2e-alpha",
            "carrier_alpha_webhook_secret",
            "CARRIER_ALPHA_WEBHOOK_SECRET",
        ),
        (
            "carrier-beta",
            "E2EBETA0001",
            "e2e-beta",
            "carrier_beta_webhook_secret",
            "CARRIER_BETA_WEBHOOK_SECRET",
        ),
    ],
)
async def test_external_simulator_updates_the_complete_operational_ui(
    postgres_settings: Settings,
    postgres_database: Database,
    postgres_tracking_settings: Settings,
    postgres_notifications_settings: Settings,
    postgres_notifications_database: Database,
    carrier_code: str,
    tracking_code: str,
    prefix: str,
    secret_setting: str,
    secret_variable: str,
    tmp_path: Path,
) -> None:
    async with postgres_database.session() as session, session.begin():
        await AccessService(session, SystemClock()).administer(
            issuer=str(postgres_settings.oidc_issuer).rstrip("/"),
            subject=str(uuid5(NAMESPACE_URL, "fulfillflow:v2:operator")),
            display_name="Synthetic operator",
            role="operator",
            enabled=True,
            executor="e2e",
            reason="Explicit synthetic enablement",
        )
    del postgres_notifications_database
    async with _live_application(
        postgres_settings, postgres_tracking_settings, postgres_notifications_settings
    ) as (base_url, _):
        credentials = json.loads(
            await asyncio.to_thread(Path(os.environ["TEST_IDENTITY_CREDENTIALS"]).read_text)
        )
        result = await asyncio.to_thread(
            browser_login, base_url, "operator", credentials["users"]["operator"]
        )
        jar = tmp_path / "session.json"
        await asyncio.to_thread(save_session, jar, base_url, result)
        headers = await asyncio.to_thread(session_headers, jar, base_url)
        async with AsyncClient(base_url=base_url, timeout=10, headers=headers) as client:
            first_demo = await prepare(client)
            assert await prepare(client) == first_demo
            assert len(first_demo["shipments"]) == 2
            order_response = await client.post(
                "/api/v1/orders",
                json={
                    "external_reference": "E2E-SIMULATOR-0001",
                    "recipient": {
                        "name": "External Simulator Recipient",
                        "email": "e2e-simulator@example.test",
                        "postal_code": "09700-000",
                        "city": "São Bernardo do Campo",
                        "state": "SP",
                    },
                },
            )
            assert order_response.status_code == 201, order_response.text
            order = order_response.json()
            confirm = await client.post(f"/api/v1/orders/{order['id']}/confirm")
            assert confirm.status_code == 200, confirm.text
            shipment_response = await client.post(
                "/api/v1/shipments",
                json={
                    "order_id": order["id"],
                    "carrier_code": carrier_code,
                    "tracking_code": tracking_code,
                    "estimated_delivery_date": "2026-09-05",
                },
            )
            assert shipment_response.status_code == 201, shipment_response.text
            shipment = shipment_response.json()

        simulator_environment = {
            key: value
            for key, value in os.environ.items()
            if not key.endswith("DATABASE_URL")
            and key not in ("CARRIER_ALPHA_WEBHOOK_SECRET", "CARRIER_BETA_WEBHOOK_SECRET")
        }
        carrier_secret = getattr(postgres_tracking_settings, secret_setting).get_secret_value()
        simulator_environment[secret_variable] = carrier_secret
        simulator_environment["FULFILLFLOW_SESSION_FILE"] = str(jar)
        completed = await asyncio.to_thread(
            subprocess.run,
            [
                sys.executable,
                "scripts/simulate_carrier_events.py",
                "--base-url",
                base_url,
                "--carrier",
                carrier_code,
                "--tracking-code",
                shipment["tracking_code"],
                "--scenario",
                "valid",
                "--seed",
                "20260831",
                "--event-id-prefix",
                prefix,
                "--start-at",
                "2026-08-31T12:00:00Z",
                "--timeout-seconds",
                "5",
                "--completion-timeout-seconds",
                "10",
            ],
            cwd=Path.cwd(),
            env=simulator_environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout
        records = [json.loads(line) for line in completed.stdout.splitlines()]
        accepted = [item for item in records if item.get("phase") == "accepted"]
        assert len(accepted) == 4
        observations = [item for item in records if item.get("phase") != "accepted"]
        assert len(observations) == 4
        assert [item["result"] for item in observations] == ["APPLIED"] * 4
        assert all(item["success"] is True for item in observations)
        assert observations[-1]["current_status"] == "DELIVERED"
        assert "sha256=" not in completed.stdout
        assert carrier_secret not in completed.stdout

        async with AsyncClient(base_url=base_url, timeout=10, headers=headers) as client:
            # Tracking completion does not imply that Notifications has consumed its fact yet.
            async with asyncio.timeout(15):
                while True:
                    notification_response = await client.get(
                        "/api/v1/notifications", params={"shipment_id": shipment["id"]}
                    )
                    assert notification_response.status_code == 200, notification_response.text
                    notification_records = notification_response.json()["items"]
                    if len(notification_records) == 4:
                        break
                    await asyncio.sleep(0.1)
            assert all(item["status"] == "SIMULATED" for item in notification_records)
            assert len({item["tracking_event_id"] for item in notification_records}) == 4
            assert all(
                item["recipient"] == "e2e-simulator@example.test" for item in notification_records
            )
            (
                order_page,
                shipment_page,
                timeline,
                inbox,
                notifications,
                dashboard,
            ) = await asyncio.gather(
                client.get(f"/orders/{order['id']}"),
                client.get(f"/shipments/{shipment['id']}"),
                client.get(f"/shipments/{shipment['id']}/tracking"),
                client.get("/carrier-events"),
                client.get("/notifications"),
                client.get("/"),
            )

        assert order_page.status_code == 200
        assert shipment_page.status_code == 200
        assert timeline.status_code == 200
        assert inbox.status_code == 200
        assert notifications.status_code == 200
        assert dashboard.status_code == 200
        assert "FULFILLED" in order_page.text
        assert "DELIVERED" in shipment_page.text
        assert timeline.text.count("APPLIED") >= 4
        for suffix in ("valid-01", "valid-02", "valid-03", "valid-04"):
            assert f"{prefix}-{suffix}" in inbox.text
        assert notifications.text.count("SIMULATED") >= 4
        assert "Simulation recorded" in notifications.text
        assert "Recent carrier inbox events" in dashboard.text
        assert f"{prefix}-valid-04" in dashboard.text


@pytest.mark.integration
async def test_viewer_resumes_accepted_event_after_operator_session_expires(
    postgres_settings: Settings,
    postgres_database: Database,
    postgres_tracking_settings: Settings,
    postgres_notifications_settings: Settings,
    postgres_notifications_database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    del postgres_notifications_database
    async with postgres_database.session() as session, session.begin():
        access = AccessService(session, SystemClock())
        for role in ("operator", "viewer"):
            await access.administer(
                issuer=str(postgres_settings.oidc_issuer).rstrip("/"),
                subject=str(uuid5(NAMESPACE_URL, f"fulfillflow:v2:{role}")),
                display_name=f"Synthetic {role}",
                role=role,
                enabled=True,
                executor="e2e",
                reason="Explicit synthetic enablement",
            )

    credentials_path = Path(os.environ["TEST_IDENTITY_CREDENTIALS"])
    credentials = json.loads(await asyncio.to_thread(credentials_path.read_text, encoding="utf-8"))[
        "users"
    ]
    carrier_secret = postgres_tracking_settings.carrier_alpha_webhook_secret.get_secret_value()
    jar = tmp_path / "session.json"
    monkeypatch.setenv("FULFILLFLOW_SESSION_FILE", str(jar))
    monkeypatch.setenv("CARRIER_ALPHA_WEBHOOK_SECRET", carrier_secret)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")

    async with _live_application(
        postgres_settings, postgres_tracking_settings, postgres_notifications_settings
    ) as (base_url, _):
        # An empty demo forces a real write, even though the first lookup is allowed.
        reader = await asyncio.to_thread(browser_login, base_url, "viewer", credentials["viewer"])
        await asyncio.to_thread(save_session, jar, base_url, reader)
        reader_headers = await asyncio.to_thread(session_headers, jar, base_url)
        async with AsyncClient(base_url=base_url, headers=reader_headers) as client:
            with pytest.raises(HTTPStatusError) as denied_write:
                await prepare(client)
            assert denied_write.value.request.method == "POST"
            assert denied_write.value.response.status_code == 403

        operator = await asyncio.to_thread(
            browser_login, base_url, "operator", credentials["operator"]
        )
        await asyncio.to_thread(save_session, jar, base_url, operator)
        operator_headers = await asyncio.to_thread(session_headers, jar, base_url)
        async with AsyncClient(base_url=base_url, timeout=10, headers=operator_headers) as client:
            prepared = await prepare(client)
            assert await prepare(client) == prepared
        shipment = next(
            item for item in prepared["shipments"] if item["carrier_code"] == "carrier-alpha"
        )

        async def expire_operator_session() -> None:
            # Move the window into the past at the HTTP 202 boundary, without a timed sleep.
            cookie = operator_headers["Cookie"].removeprefix("fulfillflow_session=")
            async with postgres_database.session() as session, session.begin():
                expired = await session.scalar(
                    update(sessions)
                    .where(sessions.c.token_hash == token_hash(cookie))
                    .values(
                        created_at=sessions.c.created_at - timedelta(seconds=2),
                        expires_at=sessions.c.created_at - timedelta(seconds=1),
                    )
                    .returning(sessions.c.expires_at)
                )
                assert expired is not None

        loop = asyncio.get_running_loop()
        open_request = simulator._open_without_redirects
        requests: list[tuple[str, str, int]] = []

        def capture_request(request: Request, *, timeout: float) -> Any:
            method = request.get_method()
            path = urlsplit(request.full_url).path
            if method == "POST":
                assert not request.has_header("Cookie")
                assert not request.has_header("X-csrf-token")
                assert request.has_header("X-fulfillflow-signature")
            assert not request.has_header("X-fulfillflow-internal-token")
            try:
                response = open_request(request, timeout=timeout)
            except UrllibHTTPError as error:
                requests.append((method, path, error.code))
                raise
            requests.append((method, path, response.status))
            if method == "POST" and response.status == 202:
                try:
                    asyncio.run_coroutine_threadsafe(expire_operator_session(), loop).result(
                        timeout=8
                    )
                except BaseException:
                    response.close()
                    raise
            if method == "GET":
                assert not request.has_header("X-csrf-token")
            return response

        monkeypatch.setattr(simulator, "_open_without_redirects", capture_request)
        options = ["--base-url", base_url, "--completion-timeout-seconds", "15"]
        assert (
            await asyncio.to_thread(
                simulator.main,
                [
                    *options,
                    "--carrier",
                    "carrier-alpha",
                    "--tracking-code",
                    shipment["tracking_code"],
                    "--scenario",
                    "valid",
                    "--event-id-prefix",
                    "e2e-resume",
                    "--start-at",
                    "2026-08-31T12:00:00Z",
                ],
            )
            == 1
        )
        interrupted = capsys.readouterr()
        accepted, denied = [json.loads(line) for line in interrupted.out.splitlines()]
        inbox_id = accepted["inbox_event_id"]
        inbox_path = f"/api/v1/carrier-events/{inbox_id}"
        assert accepted["phase"] == "accepted"
        assert denied["phase"] == "observation_authentication_required"
        assert denied["inbox_event_id"] == inbox_id
        assert requests == [
            ("POST", "/api/v1/carriers/carrier-alpha/events", 202),
            ("GET", inbox_path, 401),
        ]

        viewer = await asyncio.to_thread(browser_login, base_url, "viewer", credentials["viewer"])
        await asyncio.to_thread(save_session, jar, base_url, viewer)
        for variable in ("CARRIER_ALPHA_WEBHOOK_SECRET", "CARRIER_BETA_WEBHOOK_SECRET"):
            monkeypatch.delenv(variable, raising=False)
        assert await asyncio.to_thread(simulator.main, [*options, "--observe-only", inbox_id]) == 0
        resumed = capsys.readouterr()
        completed = json.loads(resumed.out.splitlines()[-1])
        assert completed["phase"] == "completed"
        assert completed["inbox_event_id"] == inbox_id
        assert completed["result"] == "APPLIED"
        assert completed["current_status"] == "POSTED"
        assert len(requests) >= 3
        assert all(item == ("GET", inbox_path, 200) for item in requests[2:])

        viewer_headers = await asyncio.to_thread(session_headers, jar, base_url)
        secrets = (
            carrier_secret,
            operator_headers["Cookie"].removeprefix("fulfillflow_session="),
            viewer_headers["Cookie"].removeprefix("fulfillflow_session="),
            operator_headers["X-CSRF-Token"],
            viewer_headers["X-CSRF-Token"],
            *credentials.values(),
            "sha256=",
        )
        cli_output = interrupted.out + interrupted.err + resumed.out + resumed.err
        if any(secret in cli_output for secret in secrets):
            pytest.fail("Simulator leaked credential material")

        async with AsyncClient(
            base_url=base_url, timeout=10, headers={"Cookie": viewer_headers["Cookie"]}
        ) as client:
            inbox = (await client.get(inbox_path)).raise_for_status().json()
            tracking_id = inbox["tracking_event_id"]
            assert inbox["external_event_id"] == accepted["event_id"]
            assert inbox["status"] == "PROCESSED"
            inbox_list = (
                (
                    await client.get(
                        "/api/v1/carrier-events", params={"carrier_code": "carrier-alpha"}
                    )
                )
                .raise_for_status()
                .json()
            )
            assert inbox_list["total"] == 1
            timeline = (
                (await client.get(f"/api/v1/shipments/{shipment['id']}/tracking"))
                .raise_for_status()
                .json()
            )
            assert timeline["total"] == 1
            assert timeline["items"][0]["id"] == tracking_id
            assert timeline["items"][0]["inbox_event_id"] == inbox_id
            assert timeline["items"][0]["application_result"] == "APPLIED"
            async with asyncio.timeout(15):
                while True:
                    notifications = (
                        (
                            await client.get(
                                "/api/v1/notifications", params={"shipment_id": shipment["id"]}
                            )
                        )
                        .raise_for_status()
                        .json()
                    )
                    if notifications["items"]:
                        break
                    await asyncio.sleep(0.1)
        assert notifications["total"] == 1
        notification = notifications["items"][0]
        assert notification["status"] == "SIMULATED"
        assert notification["tracking_event_id"] == tracking_id
        for step in (
            {"phase": "accepted", "http_status": 202},
            {"phase": denied["phase"], "http_status": 401},
            {"phase": "viewer_login", "http_status": viewer["session_status"]},
            {
                "phase": completed["phase"],
                "result": completed["result"],
                "webhook_posts": sum(method == "POST" for method, _, _ in requests),
                "notifications": notifications["total"],
                "notification_status": notification["status"],
                "notification_id": notification["id"],
                "tracking_event_id": tracking_id,
                "shipment_id": shipment["id"],
            },
        ):
            print(json.dumps({"inbox_event_id": inbox_id, **step}, sort_keys=True))


def _capture(page: Page, filename: str) -> None:
    if directory := os.environ.get("FULFILLFLOW_EVIDENCE_DIR"):
        page.screenshot(path=Path(directory) / filename, full_page=True)


@pytest.mark.integration
async def test_integrated_occurrence_during_delivery(
    postgres_settings: Settings,
    postgres_database: Database,
    postgres_tracking_settings: Settings,
    postgres_notifications_settings: Settings,
    postgres_notifications_database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del postgres_notifications_database
    async with postgres_database.session() as session, session.begin():
        await AccessService(session, SystemClock()).administer(
            issuer=str(postgres_settings.oidc_issuer).rstrip("/"),
            subject=str(uuid5(NAMESPACE_URL, "fulfillflow:v2:operator")),
            display_name="Marina Lima",
            role="operator",
            enabled=True,
            executor="e2e",
            reason="Explicit synthetic enablement",
        )
        await AccessService(session, SystemClock()).administer(
            issuer=str(postgres_settings.oidc_issuer).rstrip("/"),
            subject=str(uuid5(NAMESPACE_URL, "fulfillflow:v2:viewer")),
            display_name="Synthetic viewer",
            role="viewer",
            enabled=True,
            executor="e2e",
            reason="Verify identity changes during editing",
        )
    credentials = Path(os.environ["TEST_IDENTITY_CREDENTIALS"])
    users = json.loads(await asyncio.to_thread(credentials.read_text))["users"]
    password = users["operator"]
    jar = tmp_path / "session.json"
    monkeypatch.setenv("FULFILLFLOW_SESSION_FILE", str(jar))
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv(
        "CARRIER_ALPHA_WEBHOOK_SECRET",
        postgres_tracking_settings.carrier_alpha_webhook_secret.get_secret_value(),
    )
    async with _live_application(
        postgres_settings,
        postgres_tracking_settings,
        postgres_notifications_settings,
        defer_notifications=True,
    ) as (origin, start_notifications):
        operator = await asyncio.to_thread(browser_login, origin, "operator", password)
        await asyncio.to_thread(save_session, jar, origin, operator)
        headers = await asyncio.to_thread(session_headers, jar, origin)
        async with AsyncClient(base_url=origin, headers=headers) as client:
            demo = await prepare(client)
        shipment = next(s for s in demo["shipments"] if s["carrier_code"] == "carrier-alpha")

        def exercise() -> None:
            with logged_in_page(origin, "operator", password) as (page, status):
                assert status == 200
                page.goto(origin + "/shipments/" + shipment["id"])
                page.get_by_role("link", name="Abrir ocorrência").click()
                reason = "Confirmação de entrega na portaria"
                page.get_by_label("Motivo").fill(reason)
                page.get_by_label("Descrição").fill(
                    "Destinatário solicitou a confirmação do recebimento."
                )
                page.get_by_role("button", name="Abrir ocorrência").click()
                page.get_by_role("button", name="Assumir atendimento").click()
                page.get_by_text("Atendimento assumido.", exact=True).wait_for()
                page.goto(origin + "/")
                case = page.get_by_role("link", name=reason)
                case.wait_for()
                _capture(page, "01-central.png")
                page.clock.install()
                case.click()
                logistics = page.locator("#occurrence-logistics")
                refresh = logistics.get_by_role("button", name="Atualizar")
                expect(logistics).to_contain_text("Nenhum evento registrado")
                note = page.get_by_label("Providência")
                draft = "A portaria confirmou o recebimento da encomenda."
                note.fill(draft)
                operation = page.locator('[data-occurrence-action="notes"] [name="operation_id"]')
                original_id = operation.input_value()
                assert (
                    simulator.main(
                        [
                            "--base-url",
                            origin,
                            "--carrier",
                            "carrier-alpha",
                            "--tracking-code",
                            shipment["tracking_code"],
                            "--scenario",
                            "valid",
                            "--event-id-prefix",
                            "central",
                            "--start-at",
                            "2026-08-31T12:00:00Z",
                        ]
                    )
                    == 0
                )
                refresh.click()
                expect(logistics).to_contain_text("Pendente")
                message = logistics.locator("[data-observation-message]")
                expect(message).to_contain_text("Acompanhando")
                page.clock.fast_forward(31_000)
                expect(message).to_contain_text("Prazo de consulta encerrado")
                page.route(
                    "**/occurrences/*/logistics*", lambda route: route.fulfill(status=403), times=1
                )
                refresh.click()
                expect(message).to_contain_text("Acesso negado")
                expect(refresh).to_be_enabled()
                expect(note).to_have_value(draft)
                expect(operation).to_have_value(original_id)
                refresh.click()
                expect(message).to_contain_text("Acompanhando")
                note.focus()
                start_notifications()
                expect(logistics.get_by_text("SIMULATED", exact=True)).to_have_count(
                    4, timeout=25000
                )
                expect(note).to_be_focused()
                expect(note).to_have_value(draft)
                expect(operation).to_have_value(original_id)
                expect(page.get_by_text("Em atendimento", exact=True)).to_be_visible()

                page.route(
                    "**/occurrences/*/logistics*", lambda route: route.fulfill(status=503), times=1
                )
                refresh.click()
                expect(message).to_contain_text("Consulta indisponível")
                expect(logistics.get_by_text("SIMULATED", exact=True)).to_have_count(4)
                expect(note).to_have_value(draft)
                refresh.click()
                expect(message).not_to_contain_text("Consulta indisponível")
                expect(operation).to_have_value(original_id)
                api = page.context.request
                original = api.get(origin + "/auth/session").json()["csrf_token"]
                assert api.post(origin + "/auth/logout", headers={"X-CSRF-Token": original}).ok
                refresh.click()
                expect(message).to_contain_text("Sessão expirada")
                expect(note).to_have_value(draft)
                save = page.get_by_role("button", name="Registrar providência")
                expect(save).to_be_disabled()

                def sign_in_again(username: str) -> None:
                    page.context.clear_cookies()
                    other = page.context.new_page()
                    other.goto(origin + "/auth/login")
                    other.locator('input[name="username"]').fill(username)
                    other.locator('input[name="password"]').fill(users[username])
                    other.locator('[type="submit"]').click()
                    other.wait_for_url(origin + "/")
                    other.close()

                sign_in_again("viewer")
                refresh.click()
                expect(message).to_contain_text("Usuário diferente")
                expect(save).to_be_disabled()
                expect(note).to_have_value(draft)
                sign_in_again("operator")
                assert api.get(origin + "/auth/session").json()["csrf_token"] != original
                refresh.click()
                expect(message).to_have_text("")
                expect(note).to_have_value(draft)
                expect(operation).to_have_value(original_id)
                with page.expect_response(
                    lambda r: r.url.endswith("/notes") and r.request.method == "POST"
                ) as saved:
                    page.get_by_role("button", name="Registrar providência").click()
                assert saved.value.status < 400
                page.get_by_text("Providência registrada.", exact=True).wait_for()
                page.get_by_label("Justificativa").fill(
                    "Recebimento confirmado com o destinatário."
                )
                page.get_by_role("button", name="Encerrar ocorrência").click()
                page.get_by_text("Ocorrência encerrada.", exact=True).wait_for()
                expect(page.get_by_text(draft, exact=True)).to_have_count(1)
                expect(logistics.get_by_text("SIMULATED", exact=True)).to_have_count(4)
                api = page.context.request
                assert (
                    api.get(origin + "/api/v1/shipments/" + shipment["id"]).json()["status"]
                    == "DELIVERED"
                )
                assert (
                    api.get(origin + "/api/v1/orders/" + demo["order_id"]).json()["status"]
                    == "CONFIRMED"
                )
                notifications = api.get(
                    origin + "/api/v1/notifications", params={"shipment_id": shipment["id"]}
                ).json()
                assert notifications["total"] == 4
                for record in notifications["items"]:
                    row = logistics.get_by_role("row").filter(has_text=record["tracking_event_id"])
                    expect(row.get_by_role("link", name="SIMULATED")).to_have_attribute(
                        "href", f"/notifications/{record['id']}"
                    )
                _capture(page, "02-detalhe.png")

        await asyncio.to_thread(exercise)


@asynccontextmanager
async def _live_application(
    settings: Settings,
    tracking: Settings,
    notifications: Settings,
    *,
    defer_notifications: bool = False,
) -> AsyncIterator[tuple[str, Callable[[], None]]]:
    port = 19800
    tracking_port = _available_port()
    while tracking_port == port:
        tracking_port = _available_port()
    notifications_port = _available_port()
    while notifications_port in (port, tracking_port):
        notifications_port = _available_port()
    environment = {
        key: value for key, value in os.environ.items() if not key.endswith("DATABASE_URL")
    }
    environment.update(
        {
            "APP_ENV": "test",
            "APP_HOST": "127.0.0.1",
            "APP_PORT": str(port),
            "OIDC_CALLBACK_URL": "http://localhost:19800/auth/callback",
            "DATABASE_URL": settings.database_dsn,
            "SERVICE_ROLE": "core",
            "INTERNAL_API_SECRET": settings.internal_api_secret.get_secret_value(),
            "CORE_BASE_URL": f"http://127.0.0.1:{port}",
            "TRACKING_BASE_URL": f"http://127.0.0.1:{tracking_port}",
            "NOTIFICATIONS_BASE_URL": f"http://127.0.0.1:{notifications_port}",
            "NOTIFICATIONS_API_SECRET": settings.notifications_api_secret.get_secret_value(),
            "SESSION_SECRET": settings.session_secret.get_secret_value(),
            "CARRIER_ALPHA_WEBHOOK_SECRET": (
                settings.carrier_alpha_webhook_secret.get_secret_value()
            ),
            "CARRIER_BETA_WEBHOOK_SECRET": (
                settings.carrier_beta_webhook_secret.get_secret_value()
            ),
            "PYTHONUNBUFFERED": "1",
            "AMQP_URL": os.environ["TEST_AMQP_URL"],
        }
    )
    tracking_environment = dict(environment)
    tracking_environment.update(
        SERVICE_ROLE="tracking",
        APP_PORT=str(tracking_port),
        DATABASE_URL=tracking.database_dsn,
        CARRIER_ALPHA_WEBHOOK_SECRET=tracking.carrier_alpha_webhook_secret.get_secret_value(),
        CARRIER_BETA_WEBHOOK_SECRET=tracking.carrier_beta_webhook_secret.get_secret_value(),
    )
    tracking_environment.pop("SESSION_SECRET", None)
    environment.pop("CARRIER_ALPHA_WEBHOOK_SECRET", None)
    environment.pop("CARRIER_BETA_WEBHOOK_SECRET", None)
    notifications_environment = dict(environment)
    notifications_environment.update(
        SERVICE_ROLE="notifications",
        APP_PORT=str(notifications_port),
        DATABASE_URL=notifications.database_dsn,
        INTERNAL_API_SECRET=settings.notifications_api_secret.get_secret_value(),
    )
    notifications_environment.pop("SESSION_SECRET", None)
    processes: list[subprocess.Popen[str]] = []

    def start_notifications() -> None:
        processes.append(
            _start_application(notifications_environment, "fulfillflow.notifications.worker")
        )

    base_url = f"http://localhost:{port}"
    try:
        for env, url in (
            (tracking_environment, f"http://127.0.0.1:{tracking_port}"),
            (notifications_environment, f"http://127.0.0.1:{notifications_port}"),
            (environment, base_url),
        ):
            process = await asyncio.to_thread(_start_application, env)
            processes.append(process)
            await _wait_until_ready(process, url)
        for env in (environment, tracking_environment):
            processes.append(
                await asyncio.to_thread(
                    _start_application, env, f"fulfillflow.{env['SERVICE_ROLE']}.worker"
                )
            )
        if not defer_notifications:
            await asyncio.to_thread(start_notifications)
        try:
            yield base_url, start_notifications
        except BaseException:
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()
                _stdout, stderr = await asyncio.to_thread(process.communicate, timeout=16)
                print("Process diagnostic:", stderr[-3000:])
            raise
    finally:
        for process in reversed(processes):
            await asyncio.to_thread(_stop_application, process)


def _start_application(
    environment: Mapping[str, str], module: str | None = None
) -> subprocess.Popen[str]:
    creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            module
            or {
                "core": "fulfillflow",
                "tracking": "fulfillflow.tracking",
                "notifications": "fulfillflow.notifications",
            }[environment["SERVICE_ROLE"]],
        ],
        cwd=Path.cwd(),
        env=dict(environment),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=creation_flags,
    )


async def _wait_until_ready(
    process: subprocess.Popen[str],
    base_url: str,
) -> None:
    async with AsyncClient(timeout=1) as client:
        for _ in range(100):
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                raise AssertionError(f"Live application exited early: {stderr or stdout}")
            try:
                response = await client.get(f"{base_url}/health/ready")
                if response.status_code == 200:
                    return
            except (HTTPError, OSError):
                pass
            await asyncio.sleep(0.1)
    raise AssertionError("Live application did not become ready within 10 seconds")


def _stop_application(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.communicate(timeout=16)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=5)


def _available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])
