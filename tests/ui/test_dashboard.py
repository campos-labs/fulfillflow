"""Dashboard filtering and independent reads across service boundaries."""

import asyncio
from uuid import uuid4

from fastapi import Request

from fulfillflow.api.dependencies import get_session
from fulfillflow.contracts.problems import RemoteServiceUnavailableError
from fulfillflow.core.notifications_client import NotificationsClient
from fulfillflow.core.tracking_client import TrackingClient
from tests.ui.support import confirm_order, create_order, create_shipment


async def test_assigned_case_remains_accessible_during_tracking_outage(
    ui_application, ui_client, monkeypatch
):
    order = await create_order(ui_client)
    await confirm_order(ui_client, order["id"])
    shipment = await create_shipment(ui_client, order["id"])
    reason = "Confirmar número do apartamento"
    created = await ui_client.post(
        "/api/v1/occurrences",
        json={"operation_id": str(uuid4()), "shipment_id": shipment["id"], "reason": reason},
    )
    assert created.status_code == 201, created.text
    detail = "/occurrences/" + created.json()["id"]
    assigned = await ui_client.post(
        f"/api/v1{detail}/assume", json={"operation_id": str(uuid4()), "expected_version": 1}
    )
    assert assigned.status_code == 200, assigned.text
    filters = {
        "status": "IN_PROGRESS",
        "assignee_id": assigned.json()["assignee_id"],
        "shipment_id": shipment["id"],
    }

    sessions = []
    notifications_started = asyncio.Event()
    counts = NotificationsClient.counts

    async def capture_session(request: Request):
        async for session in get_session(request):
            sessions.append(session)
            yield session

    async def unavailable(*args, **kwargs):
        assert not sessions[-1].in_transaction()
        await asyncio.wait_for(notifications_started.wait(), timeout=3)
        raise RemoteServiceUnavailableError

    async def read_counts(client):
        assert not sessions[-1].in_transaction()
        notifications_started.set()
        return await counts(client)

    with monkeypatch.context() as scoped:
        scoped.setitem(ui_application.dependency_overrides, get_session, capture_session)
        scoped.setattr(TrackingClient, "list_inbox", unavailable)
        scoped.setattr(NotificationsClient, "counts", read_counts)
        response = await ui_client.get("/", params=filters)
    assert response.status_code == 200
    assert reason in response.text and f'href="{detail}"' in response.text
    assert "Synthetic operator" in response.text
    assert "Consulta de eventos indisponível" in response.text
    assert "No carrier events" not in response.text
    assert "SIMULATED" in response.text

    recovered = await ui_client.get("/", params=filters)
    assert recovered.status_code == 200
    assert "No carrier events" in recovered.text
    assert reason in recovered.text
    for field, value in (("status", "OPEN"), ("shipment_id", uuid4()), ("assignee_id", uuid4())):
        filtered = await ui_client.get("/", params={**filters, field: str(value)})
        assert filtered.status_code == 200
        assert reason not in filtered.text
    assert (await ui_client.get("/?status=INVALID")).status_code == 422
