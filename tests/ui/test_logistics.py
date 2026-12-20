"""Partial web reads against real owner databases with controlled HTTP faults."""

import asyncio
from uuid import uuid4

from fastapi import Request

from fulfillflow.api.dependencies import get_session
from fulfillflow.contracts.problems import RemoteServiceUnavailableError
from fulfillflow.core.notifications_client import NotificationsClient
from fulfillflow.core.tracking_client import TrackingClient
from fulfillflow.web import logistics, queries
from tests.api.test_notifications import _alpha_body, _create_shipment, _post_alpha_event
from tests.async_flow import drain, drain_notifications


async def test_recent_events_survive_individual_progress_failures(
    ui_client,
    ui_application,
    postgres_settings,
    postgres_database,
    postgres_tracking_database,
    fixed_clock,
    monkeypatch,
):
    shipment = await _create_shipment(ui_client, reference="PANEL", tracking_code="PANEL")
    created = await ui_client.post(
        "/api/v1/occurrences",
        json={
            "operation_id": str(uuid4()),
            "shipment_id": str(shipment),
            "reason": "Conferir entrega",
        },
    )
    path = f"/occurrences/{created.json()['id']}/logistics"
    assert "Nenhum evento" in (await ui_client.get(path)).text
    ids = []
    for index, status in enumerate(
        ("CREATED", "CREATED", "MOVING", "MOVING", "OUT_FOR_DELIVERY", "DELIVERED")
    ):
        key = f"panel-{index}"
        accepted = await _post_alpha_event(
            ui_client,
            postgres_settings,
            fixed_clock,
            event_id=key,
            raw_body=_alpha_body(
                key, "PANEL", status=status, event_date=f"2026-08-29T10:0{index}:00Z"
            ),
        )
        assert accepted.status_code == 202, accepted.text
        await drain(
            postgres_database, postgres_tracking_database, fixed_clock, include_notifications=False
        )
        result = (await ui_client.get(accepted.headers["location"])).json()["result"]
        ids.append(result["event_id"])

    sessions = []

    async def capture(request: Request):
        async for session in get_session(request):
            sessions.append(session)
            yield session

    monkeypatch.setitem(ui_application.dependency_overrides, get_session, capture)
    calls = []
    failed = set()
    slow = set()
    cancelled = []

    def checked(method):
        async def read(client, *args, **kwargs):
            assert not sessions[-1].in_transaction()
            if method.__name__ == "progress":
                key = str(args[0])
                calls.append(key)
                if key in failed:
                    raise RemoteServiceUnavailableError
                if key in slow:
                    try:
                        await asyncio.Event().wait()
                    finally:
                        cancelled.append(key)
            return await method(client, *args, **kwargs)

        return read

    for client, name in (
        (TrackingClient, "timeline"),
        (NotificationsClient, "list"),
        (NotificationsClient, "progress"),
    ):
        monkeypatch.setattr(client, name, checked(getattr(client, name)))

    applied = {ids[5], ids[4], ids[2]}
    for failure in (ids[5], ids[4]):
        failed.clear()
        failed.add(failure)
        calls.clear()
        html = (await ui_client.get(path)).text
        assert set(calls) == applied and len(calls) == 3
        assert "Progresso indisponível" in html
        assert html.count("Consulta indisponível") == 1
        assert html.count("Pendente") == 2 and 'data-pending="yes"' in html
        assert f'id="notice-{failure}" hx-preserve' in html
        assert html.count("Não se aplica") == 2
        assert ids[0] not in html
        assert sorted(ids[1:], key=html.index) == ids[:0:-1]
        assert "Ver todos os eventos (6)" in html and f"/shipments/{shipment}/tracking" in html
    failed.clear()
    slow.add(ids[5])
    monkeypatch.setattr(logistics, "PROGRESS_SECONDS", 1.5)
    async with asyncio.timeout(3):
        html = (await ui_client.get(path)).text
    assert cancelled == [ids[5]] and html.count("Pendente") == 2
    slow.clear()
    assert (await ui_client.get(path)).text.count("Pendente") == 3
    await drain_notifications(postgres_database, fixed_clock)
    calls.clear()

    async def stalled_tracking(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(TrackingClient, "timeline", stalled_tracking)
    monkeypatch.setattr(logistics, "SUMMARY_SECONDS", 0.5)
    async with asyncio.timeout(3):
        partial = (await ui_client.get(path)).text
    assert "Rastreamento indisponível" in partial
    assert all(f"{key} · SIMULATED" in partial for key in applied)
    assert not calls


async def test_slow_dependencies_release_partial_panel_and_dashboard(ui_client, monkeypatch):
    shipment = await _create_shipment(ui_client, reference="SLOW", tracking_code="SLOW")
    created = await ui_client.post(
        "/api/v1/occurrences",
        json={
            "operation_id": str(uuid4()),
            "shipment_id": str(shipment),
            "reason": "Verificar prazo",
        },
    )
    path = f"/occurrences/{created.json()['id']}/logistics"
    cancelled = []

    async def stall(*args, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    for client, method, route, warning, available in (
        (TrackingClient, "timeline", path, "Rastreamento indisponível", "SLOW"),
        (
            NotificationsClient,
            "list",
            path,
            "Consulta de notificações indisponível",
            "Nenhum evento",
        ),
        (TrackingClient, "list_inbox", "/", "Consulta de eventos indisponível", "SIMULATED"),
        (
            NotificationsClient,
            "counts",
            "/",
            "Notifications counts are unavailable",
            "No carrier events",
        ),
    ):
        with monkeypatch.context() as scoped:
            scoped.setattr(client, method, stall)
            scoped.setattr(queries, "SUMMARY_SECONDS", 0.5)
            scoped.setattr(logistics, "SUMMARY_SECONDS", 0.5)
            async with asyncio.timeout(3):
                response = await ui_client.get(route)
            assert response.status_code == 200 and warning in response.text
            assert available in response.text and cancelled.pop()
        assert warning not in (await ui_client.get(route)).text
