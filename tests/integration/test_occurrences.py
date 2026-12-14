"""Exercise occurrence transaction boundaries on real PostgreSQL."""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy import Insert, func, select
from tests.operations_support import command as run_command
from tests.support import ContentionProbe, run_with_proven_contention

from fulfillflow.access.service import (
    AccessService,
    AuthenticationRequiredError,
    OperationForbiddenError,
)
from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.occurrences.models import history, occurrences, receipts
from fulfillflow.occurrences.public import (
    change_occurrence,
    create_occurrence,
    get_occurrence,
    list_history,
    reassign_occurrence,
)
from fulfillflow.occurrences.schemas import OccurrenceChange, OccurrenceCreate, OccurrenceRead
from fulfillflow.orders.public import CreateOrderCommand, OrderService
from fulfillflow.shipments.public import CreateShipmentCommand, ShipmentService

pytestmark = pytest.mark.integration
ISSUER = "https://occurrence-tests.example.test"


@pytest.fixture
async def scenario(postgres_database, fixed_clock, carrier_id):
    async with postgres_database.session() as session:
        actor_ids, tokens = [], []
        async with session.begin():
            access = AccessService(session, fixed_clock)
            for subject in ("first", "second"):
                actor_ids.append(
                    await access.administer(
                        issuer=ISSUER,
                        subject=subject,
                        display_name=subject.title(),
                        role="operator",
                        enabled=True,
                        executor="fixture",
                        reason="Synthetic occurrence tests",
                    )
                )
                tokens.append(await access.login(ISSUER, subject))
        orders = OrderService(session, fixed_clock)
        order = await orders.create(
            CreateOrderCommand("OCCURRENCE", "Person", "p@example.test", "09700-000", "City", "SP")
        )
        await orders.confirm(order.id)
        shipment = await ShipmentService(session, fixed_clock).create(
            CreateShipmentCommand(order.id, "carrier-alpha", "OCCURRENCE", None)
        )
    return actor_ids, tokens, shipment.shipment.id


async def _new_occurrence(database, clock, token, shipment_id):
    async with database.session() as session:
        return await create_occurrence(
            session,
            clock,
            token,
            OccurrenceCreate(shipment_id=shipment_id, operation_id=uuid4(), reason="Address"),
        )


def _participate(session, probe):
    begin = session.begin

    @asynccontextmanager
    async def observed_transaction():
        async with begin():
            await probe.record_backend_pid(session)
            yield
            await probe.hold_first_transaction()

    session.begin = observed_transaction


@pytest.mark.parametrize("replay", [False, True], ids=["different-operators", "same-command"])
async def test_assume_contends_on_real_transactions(
    postgres_database, fixed_clock, scenario, replay
):
    actors, tokens, shipment_id = scenario
    occurrence = await _new_occurrence(postgres_database, fixed_clock, tokens[0], shipment_id)
    first_command = OccurrenceChange(operation_id=uuid4(), expected_version=1)
    second_command = (
        first_command if replay else OccurrenceChange(operation_id=uuid4(), expected_version=1)
    )
    probe = ContentionProbe()

    async def assume(token, command):
        async with postgres_database.session() as session:
            _participate(session, probe)
            return await change_occurrence(
                session, fixed_clock, token, occurrence.id, "assume", command
            )

    first, second = await run_with_proven_contention(
        postgres_database,
        probe,
        lambda: assume(tokens[0], first_command),
        lambda: assume(tokens[0 if replay else 1], second_command),
    )
    assert isinstance(first, OccurrenceRead)
    assert first.assignee_id == actors[0]
    assert first.version == 2
    if replay:
        assert second == first
    else:
        assert isinstance(second, ServiceProblemError)
        assert second.status_code == 409
    async with postgres_database.session() as observer:
        state = await get_occurrence(observer, occurrence.id)
        persisted = await list_history(observer, occurrence.id)
        assert state == first
        assert [entry.action for entry in persisted.items] == ["CREATE", "ASSUME"]
        assert await observer.scalar(select(func.count()).select_from(receipts)) == 2


async def test_create_receipt_recovers_same_result_under_contention(
    postgres_database, fixed_clock, scenario
):
    _, tokens, shipment_id = scenario
    command = OccurrenceCreate(shipment_id=shipment_id, operation_id=uuid4(), reason="Address")
    probe = ContentionProbe()

    async def create():
        async with postgres_database.session() as session:
            _participate(session, probe)
            return await create_occurrence(session, fixed_clock, tokens[0], command)

    first, second = await run_with_proven_contention(postgres_database, probe, create, create)
    assert isinstance(first, OccurrenceRead)
    assert first == second
    async with postgres_database.session() as observer:
        for table in (occurrences, history, receipts):
            assert await observer.scalar(select(func.count()).select_from(table)) == 1


async def test_history_failure_rolls_back_change_and_key(
    postgres_database, fixed_clock, scenario, monkeypatch
):
    _, tokens, shipment_id = scenario
    occurrence = await _new_occurrence(postgres_database, fixed_clock, tokens[0], shipment_id)
    command = OccurrenceChange(operation_id=uuid4(), expected_version=1)
    async with postgres_database.session() as session:
        execute = session.execute

        async def fail_history(statement, *args, **kwargs):
            if isinstance(statement, Insert) and statement.table.name == history.name:
                assert await session.scalar(select(occurrences.c.version)) == 2
                raise RuntimeError("injected history failure")
            return await execute(statement, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(session, "execute", fail_history)
            with pytest.raises(RuntimeError, match="injected history failure"):
                await change_occurrence(
                    session, fixed_clock, tokens[0], occurrence.id, "assume", command
                )

    async with postgres_database.session() as observer:
        assert await get_occurrence(observer, occurrence.id) == occurrence
        assert (await list_history(observer, occurrence.id)).total == 1
        assert await observer.scalar(select(func.count()).select_from(receipts)) == 1

    async with postgres_database.session() as retry:
        resumed = await change_occurrence(
            retry, fixed_clock, tokens[0], occurrence.id, "assume", command
        )
    assert resumed.version == 2


async def test_reassignment_preserves_history_after_responsible_loses_access(
    postgres_database, postgres_settings, fixed_clock, scenario
):
    actors, tokens, shipment_id = scenario
    occurrence = await _new_occurrence(postgres_database, fixed_clock, tokens[0], shipment_id)
    assume = OccurrenceChange(operation_id=uuid4(), expected_version=1)
    async with postgres_database.session() as session:
        assigned = await change_occurrence(
            session, fixed_clock, tokens[0], occurrence.id, "assume", assume
        )
        with pytest.raises(OperationForbiddenError):
            await change_occurrence(
                session,
                fixed_clock,
                tokens[1],
                occurrence.id,
                "close",
                OccurrenceChange(
                    operation_id=uuid4(),
                    expected_version=assigned.version,
                    content="Unauthorized close",
                ),
            )
        async with session.begin():
            await AccessService(session, fixed_clock).administer(
                issuer=ISSUER,
                subject="first",
                enabled=False,
                executor="administrator",
                reason="End of authorization",
            )
        with pytest.raises(AuthenticationRequiredError):
            await change_occurrence(
                session, fixed_clock, tokens[0], occurrence.id, "assume", assume
            )
        transfer = OccurrenceChange(
            operation_id=uuid4(), expected_version=assigned.version, content="End of authorization"
        )
        reassignment_result = await run_command(
            postgres_settings,
            "fulfillflow.occurrences.operations",
            "reassign",
            "--occurrence-id",
            occurrence.id,
            "--operation-id",
            transfer.operation_id,
            "--expected-version",
            transfer.expected_version,
            "--assignee-id",
            actors[1],
            "--executor",
            "administrator",
            "--reason",
            transfer.content,
        )
        assert reassignment_result.returncode == 0, reassignment_result.stderr
        transferred = await get_occurrence(session, occurrence.id)
        assert transferred.assignee_id == actors[1]
        assert transferred.version == assigned.version + 1
        closed = await change_occurrence(
            session,
            fixed_clock,
            tokens[1],
            occurrence.id,
            "close",
            OccurrenceChange(
                operation_id=uuid4(), expected_version=transferred.version, content="Resolved"
            ),
        )
        assert closed.status == "CLOSED"
        assert (
            await reassign_occurrence(
                session,
                fixed_clock,
                occurrence.id,
                transfer,
                assignee_id=actors[1],
                executor="administrator",
            )
            == transferred
        )

    async with postgres_database.session() as observer:
        items = (await list_history(observer, occurrence.id)).items
    assert [entry.action for entry in items] == ["CREATE", "ASSUME", "REASSIGN", "CLOSE"]
    assert items[0].actor_id == items[1].actor_id == actors[0]
    reassignment = items[2]
    assert reassignment.executor == "administrator"
    assert reassignment.previous_assignee_id == actors[0]
    assert reassignment.assignee_id == items[3].actor_id == actors[1]
    assert reassignment.content == "End of authorization"


async def test_note_replay_after_reassignment_preserves_current_owner(
    postgres_database, fixed_clock, scenario
):
    actors, tokens, shipment_id = scenario
    occurrence = await _new_occurrence(postgres_database, fixed_clock, tokens[0], shipment_id)
    async with postgres_database.session() as session:
        assigned = await change_occurrence(
            session,
            fixed_clock,
            tokens[0],
            occurrence.id,
            "assume",
            OccurrenceChange(operation_id=uuid4(), expected_version=occurrence.version),
        )
        note = OccurrenceChange(
            operation_id=uuid4(), expected_version=assigned.version, content="Confirmed address"
        )
        original = await change_occurrence(
            session, fixed_clock, tokens[0], occurrence.id, "notes", note
        )
        reassigned = await reassign_occurrence(
            session,
            fixed_clock,
            occurrence.id,
            OccurrenceChange(
                operation_id=uuid4(), expected_version=original.version, content="Shift change"
            ),
            assignee_id=actors[1],
            executor="administrator",
        )
        baseline = await list_history(session, occurrence.id)

    fresh_note = OccurrenceChange(
        operation_id=uuid4(), expected_version=reassigned.version, content="Another note"
    )
    async with postgres_database.session() as retry_session:
        assert (
            await change_occurrence(
                retry_session, fixed_clock, tokens[0], occurrence.id, "notes", note
            )
            == original
        )
        with pytest.raises(ServiceProblemError) as conflict:
            await change_occurrence(
                retry_session,
                fixed_clock,
                tokens[0],
                occurrence.id,
                "notes",
                note.model_copy(update={"content": "Different address"}),
            )
        assert conflict.value.status_code == 409
        assert conflict.value.code == "OCCURRENCE_OPERATION_CONFLICT"
        with pytest.raises(OperationForbiddenError):
            await change_occurrence(
                retry_session, fixed_clock, tokens[0], occurrence.id, "notes", fresh_note
            )

    async with postgres_database.session() as observer:
        assert await get_occurrence(observer, occurrence.id) == reassigned
        assert reassigned.assignee_id == actors[1]
        assert reassigned.version == original.version + 1
        assert await list_history(observer, occurrence.id) == baseline
        assert await observer.scalar(select(func.count()).select_from(receipts)) == 4
