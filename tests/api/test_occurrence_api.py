"""Occurrence API contracts with real OIDC users and PostgreSQL."""

from contextlib import AsyncExitStack
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.access_support import authenticated_client
from tests.api.test_orders_shipments import _create_order, _create_shipment
from tests.service_pair import create_app

pytestmark = pytest.mark.integration
OCCURRENCES = "/api/v1/occurrences"


@pytest.fixture
async def clients(postgres_settings, postgres_database, carrier_id, fixed_clock):
    application = create_app(postgres_settings, postgres_database, clock=fixed_clock)
    async with application.router.lifespan_context(application), AsyncExitStack() as stack:
        transport = ASGITransport(app=application)
        operator, viewer, anonymous = [
            await stack.enter_async_context(
                AsyncClient(transport=transport, base_url="http://testserver")
            )
            for _ in range(3)
        ]
        await authenticated_client(operator, application, username="operator")
        await authenticated_client(viewer, application, username="viewer")
        yield operator, viewer, anonymous


async def test_occurrence_access_replay_and_logistics_are_independent(clients):
    operator, viewer, anonymous = clients
    order_id = await _create_order(operator, "ORDER-OCCURRENCES")
    shipment_id = await _create_shipment(operator, order_id, "ALPHA-OCCURRENCES")
    assert (await operator.post(f"/api/v1/shipments/{shipment_id}/cancel")).status_code == 200
    order_path, shipment_path = f"/api/v1/orders/{order_id}", f"/api/v1/shipments/{shipment_id}"
    order = (await operator.get(order_path)).json()
    shipment = (await operator.get(shipment_path)).json()
    assert shipment["status"] == "CANCELLED"

    payload = {
        "operation_id": str(uuid4()),
        "shipment_id": shipment_id,
        "reason": "Incorrect address",
        "description": "Confirm recipient location",
    }
    assert (await anonymous.get(OCCURRENCES)).status_code == 401
    assert (await viewer.post(OCCURRENCES, json=payload)).status_code == 403
    csrf_token = operator.headers.pop("X-CSRF-Token")
    assert (await operator.post(OCCURRENCES, json=payload)).status_code == 403
    operator.headers["X-CSRF-Token"] = csrf_token

    created = await operator.post(OCCURRENCES, json=payload)
    assert created.status_code == 201
    opened = created.json()
    assert opened["order_id"] == order_id
    assert opened["shipment_id"] == shipment_id
    assert (opened["status"], opened["version"], opened["assignee_id"]) == ("OPEN", 1, None)
    resource = f"{OCCURRENCES}/{opened['id']}"
    assume = {"operation_id": str(uuid4()), "expected_version": 1}
    assigned = await operator.post(resource + "/assume", json=assume)
    assert assigned.status_code == 200
    assignee = assigned.json()["assignee_id"]
    assert assignee
    notes = {
        "operation_id": str(uuid4()),
        "expected_version": 2,
        "content": "Address confirmed",
    }
    note = await operator.post(resource + "/notes", json=notes)
    assert note.status_code == 200
    close = {"operation_id": str(uuid4()), "expected_version": 3, "content": "Resolved"}
    closed = await operator.post(resource + "/close", json=close)
    assert closed.status_code == 200
    assert (closed.json()["status"], closed.json()["version"]) == ("CLOSED", 4)

    for path, command, original in (
        (OCCURRENCES, payload, created),
        (resource + "/assume", assume, assigned),
        (resource + "/notes", notes, note),
        (resource + "/close", close, closed),
    ):
        repeated = await operator.post(path, json=command)
        assert repeated.status_code == original.status_code
        assert repeated.json() == original.json()
    changed = await operator.post(resource + "/notes", json=notes | {"content": "Different"})
    stale = await operator.post(resource + "/close", json=close | {"operation_id": str(uuid4())})
    for response, code in (
        (changed, "OCCURRENCE_OPERATION_CONFLICT"),
        (stale, "OCCURRENCE_VERSION_CONFLICT"),
    ):
        assert response.status_code == 409
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["code"] == code

    detail = await viewer.get(resource)
    listed = await viewer.get(
        OCCURRENCES,
        params={"assignee_id": assignee, "status": "CLOSED", "shipment_id": shipment_id},
    )
    excluded = await viewer.get(OCCURRENCES, params={"status": "OPEN"})
    history = await viewer.get(resource + "/history")
    assert detail.json() == closed.json()
    assert listed.json()["items"] == [closed.json()]
    assert excluded.json()["items"] == []
    assert [entry["action"] for entry in history.json()["items"]] == [
        "CREATE",
        "ASSUME",
        "NOTE",
        "CLOSE",
    ]
    assert {entry["actor_id"] for entry in history.json()["items"]} == {assignee}
    assert (await viewer.get(order_path)).json() == order
    assert (await viewer.get(shipment_path)).json() == shipment
