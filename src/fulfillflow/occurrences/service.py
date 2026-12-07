"""Atomic occurrence commands with replayable results and append-only history."""

import hashlib
import json
from datetime import datetime
from logging import getLogger
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from fulfillflow.access.public import (
    OperationForbiddenError,
    lock_operator_accounts,
    require_operator,
)
from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.occurrences.domain import (
    Action,
    OccurrenceStatus,
    is_responsible,
    operator_actions,
)
from fulfillflow.occurrences.models import history, occurrences, receipts
from fulfillflow.occurrences.queries import occurrence_row
from fulfillflow.occurrences.schemas import OccurrenceChange, OccurrenceCreate, OccurrenceRead
from fulfillflow.shared import Clock, new_uuid
from fulfillflow.shipments.public import ShipmentsPublic

logger = getLogger(__name__)


def _conflict(code: str, detail: str) -> ServiceProblemError:
    return ServiceProblemError(
        status_code=409, code=code, title="Occurrence conflict", detail=detail
    )


def _require_version(current: int, expected: int) -> None:
    if current != expected:
        raise _conflict(
            "OCCURRENCE_VERSION_CONFLICT", "A ocorrência foi atualizada. Recarregue os dados."
        )


async def _claim(
    session: AsyncSession,
    actor_key: str,
    operation_id: UUID,
    action: str,
    resource_id: UUID,
    payload: BaseModel,
    *,
    assignee_id: UUID | None = None,
) -> OccurrenceRead | None:
    content = {"payload": payload.model_dump(mode="json"), "assignee_id": str(assignee_id)}
    digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    inserted = await session.scalar(
        pg_insert(receipts)
        .values(
            actor_key=actor_key,
            operation_id=operation_id,
            command=action,
            resource_id=resource_id,
            payload_sha256=digest,
        )
        .on_conflict_do_nothing(index_elements=[receipts.c.actor_key, receipts.c.operation_id])
        .returning(receipts.c.operation_id)
    )
    if inserted is not None:
        return None
    original = (
        (
            await session.execute(
                select(receipts).where(
                    receipts.c.actor_key == actor_key, receipts.c.operation_id == operation_id
                )
            )
        )
        .mappings()
        .one()
    )
    if (
        original.command != action
        or original.resource_id != resource_id
        or original.payload_sha256 != digest
    ):
        raise _conflict(
            "OCCURRENCE_OPERATION_CONFLICT", "A operação já foi usada com outros dados."
        )
    return OccurrenceRead.model_validate(original.result)


async def _finish(
    session: AsyncSession,
    result: OccurrenceRead,
    *,
    action: str,
    actor_key: str,
    operation_id: UUID,
    actor_id: UUID | None = None,
    executor: str | None = None,
    content: str | None = None,
    previous_assignee_id: UUID | None = None,
) -> None:
    await session.execute(
        insert(history).values(
            id=new_uuid(),
            occurrence_id=result.id,
            version=result.version,
            action=action,
            actor_id=actor_id,
            executor=executor,
            content=content,
            previous_assignee_id=previous_assignee_id,
            assignee_id=result.assignee_id,
            operation_id=operation_id,
            occurred_at=result.updated_at,
        )
    )
    await session.execute(
        update(receipts)
        .where(receipts.c.actor_key == actor_key, receipts.c.operation_id == operation_id)
        .values(result=result.model_dump(mode="json"))
    )


def _log_change(occurrence_id: UUID, operation_id: UUID, actor_key: str, action: str) -> None:
    logger.info(
        "occurrence_changed",
        extra={
            "occurrence_id": str(occurrence_id),
            "operation_id": str(operation_id),
            "actor_key": actor_key,
            "action": action,
        },
    )


async def create_occurrence(
    session: AsyncSession,
    clock: Clock,
    token: str,
    command: OccurrenceCreate,
) -> OccurrenceRead:
    async with session.begin():
        actor = await require_operator(session, clock, token)
        actor_key = f"user:{actor.user_id}"
        action = "CREATE"
        replay = await _claim(
            session, actor_key, command.operation_id, action, command.shipment_id, command
        )
        if replay is not None:
            return replay
        shipment = await ShipmentsPublic(session).find(command.shipment_id)
        if shipment is None:
            raise ServiceProblemError(
                status_code=404,
                code="SHIPMENT_NOT_FOUND",
                title="Shipment not found",
                detail="A remessa indicada não foi encontrada.",
            )
        now = clock.now()
        result = OccurrenceRead(
            id=new_uuid(),
            shipment_id=shipment.id,
            order_id=shipment.order_id,
            reason=command.reason,
            description=command.description,
            status=OccurrenceStatus.OPEN,
            assignee_id=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        await session.execute(insert(occurrences).values(**result.model_dump(exclude={"order_id"})))
        await _finish(
            session,
            result,
            action=action,
            actor_key=actor_key,
            actor_id=actor.user_id,
            operation_id=command.operation_id,
            content=result.reason,
        )
    _log_change(result.id, command.operation_id, actor_key, action)
    return result


async def _update(
    session: AsyncSession,
    occurrence_id: UUID,
    *,
    status: OccurrenceStatus,
    assignee_id: UUID | None,
    now: datetime,
) -> OccurrenceRead:
    row = (
        (
            await session.execute(
                update(occurrences)
                .where(occurrences.c.id == occurrence_id)
                .values(
                    status=status,
                    assignee_id=assignee_id,
                    version=occurrences.c.version + 1,
                    updated_at=now,
                )
                .returning(occurrences)
            )
        )
        .mappings()
        .one()
    )
    orders = await ShipmentsPublic(session).find_order_ids({row.shipment_id})
    return OccurrenceRead.model_validate({**row, "order_id": orders[row.shipment_id]})


async def change_occurrence(
    session: AsyncSession,
    clock: Clock,
    token: str,
    occurrence_id: UUID,
    action: Action,
    command: OccurrenceChange,
) -> OccurrenceRead:
    if (command.content is None) != (action == "assume"):
        raise ServiceProblemError(
            status_code=422,
            code="OCCURRENCE_CONTENT_INVALID",
            title="Invalid occurrence command",
            detail="Informe a providência ou a justificativa para esta ação.",
        )
    entry = {"assume": "ASSUME", "notes": "NOTE", "close": "CLOSE"}[action]
    async with session.begin():
        actor = await require_operator(session, clock, token)
        actor_key = f"user:{actor.user_id}"
        replay = await _claim(
            session, actor_key, command.operation_id, entry, occurrence_id, command
        )
        if replay is not None:
            return replay
        row = await occurrence_row(session, occurrence_id, lock=True)
        if action != "assume" and not is_responsible(row.assignee_id, actor.user_id):
            raise OperationForbiddenError()
        _require_version(row.version, command.expected_version)
        status = OccurrenceStatus(row.status)
        if action not in operator_actions(status, row.assignee_id, actor.user_id):
            raise _conflict(
                "OCCURRENCE_TRANSITION_CONFLICT", "A ação não é permitida no estado atual."
            )
        result = await _update(
            session,
            occurrence_id,
            status=OccurrenceStatus.CLOSED if action == "close" else OccurrenceStatus.IN_PROGRESS,
            assignee_id=actor.user_id,
            now=clock.now(),
        )
        await _finish(
            session,
            result,
            action=entry,
            actor_key=actor_key,
            actor_id=actor.user_id,
            content=command.content,
            operation_id=command.operation_id,
        )
    _log_change(result.id, command.operation_id, actor_key, entry)
    return result


async def reassign_occurrence(
    session: AsyncSession,
    clock: Clock,
    occurrence_id: UUID,
    command: OccurrenceChange,
    *,
    assignee_id: UUID,
    executor: str,
) -> OccurrenceRead:
    executor = executor.strip()
    if not 1 <= len(executor) <= 249 or not command.content:
        raise ValueError("Reassignment requires an executor and a reason")
    actor_key = f"admin:{executor}"
    action = "REASSIGN"
    async with session.begin():
        previous = (await occurrence_row(session, occurrence_id)).assignee_id
        participants = {assignee_id} if previous is None else {previous, assignee_id}
        eligible = await lock_operator_accounts(session, participants)
        replay = await _claim(
            session,
            actor_key,
            command.operation_id,
            action,
            occurrence_id,
            command,
            assignee_id=assignee_id,
        )
        if replay is not None:
            return replay
        row = await occurrence_row(session, occurrence_id, lock=True)
        _require_version(row.version, command.expected_version)
        if row.assignee_id != previous:
            raise _conflict(
                "OCCURRENCE_VERSION_CONFLICT", "O responsável mudou. Recarregue os dados."
            )
        if row.status != OccurrenceStatus.IN_PROGRESS or previous == assignee_id:
            raise _conflict(
                "OCCURRENCE_TRANSITION_CONFLICT",
                "Selecione outro responsável para um atendimento em andamento.",
            )
        if assignee_id not in eligible:
            raise _conflict(
                "OCCURRENCE_ASSIGNEE_INELIGIBLE",
                "O novo responsável precisa ser um operador habilitado.",
            )
        result = await _update(
            session,
            occurrence_id,
            status=OccurrenceStatus.IN_PROGRESS,
            assignee_id=assignee_id,
            now=clock.now(),
        )
        await _finish(
            session,
            result,
            action=action,
            actor_key=actor_key,
            executor=executor,
            content=command.content,
            operation_id=command.operation_id,
            previous_assignee_id=previous,
        )
    _log_change(result.id, command.operation_id, actor_key, action)
    return result
