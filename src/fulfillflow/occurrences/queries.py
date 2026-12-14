"""Occurrence-only queries with Shipment references resolved through its public API."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.occurrences.domain import OccurrenceStatus
from fulfillflow.occurrences.models import history, occurrences
from fulfillflow.occurrences.schemas import (
    HistoryPage,
    HistoryRead,
    OccurrencePage,
    OccurrenceRead,
)
from fulfillflow.shipments.public import ShipmentsPublic


async def occurrence_row(
    session: AsyncSession, occurrence_id: UUID, *, lock: bool = False
) -> RowMapping:
    statement = select(occurrences).where(occurrences.c.id == occurrence_id)
    if lock:
        statement = statement.with_for_update()
    row = (await session.execute(statement)).mappings().one_or_none()
    if row is None:
        raise ServiceProblemError(
            status_code=404,
            code="OCCURRENCE_NOT_FOUND",
            title="Occurrence not found",
            detail="A ocorrência não foi encontrada.",
        )
    return row


async def get_occurrence(session: AsyncSession, occurrence_id: UUID) -> OccurrenceRead:
    async with session.begin():
        row = await occurrence_row(session, occurrence_id)
        orders = await ShipmentsPublic(session).find_order_ids({row.shipment_id})
        return OccurrenceRead.model_validate({**row, "order_id": orders[row.shipment_id]})


async def list_occurrences(
    session: AsyncSession,
    *,
    status: OccurrenceStatus | None = None,
    assignee_id: UUID | None = None,
    shipment_id: UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> OccurrencePage:
    filters = [
        column == value
        for column, value in (
            (occurrences.c.status, status),
            (occurrences.c.assignee_id, assignee_id),
            (occurrences.c.shipment_id, shipment_id),
        )
        if value is not None
    ]
    async with session.begin():
        total = await session.scalar(select(func.count()).select_from(occurrences).where(*filters))
        rows = (
            (
                await session.execute(
                    select(occurrences)
                    .where(*filters)
                    .order_by(occurrences.c.created_at.desc(), occurrences.c.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            )
            .mappings()
            .all()
        )
        orders = await ShipmentsPublic(session).find_order_ids({row.shipment_id for row in rows})
    return OccurrencePage(
        items=[
            OccurrenceRead.model_validate({**row, "order_id": orders[row.shipment_id]})
            for row in rows
        ],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


async def list_history(
    session: AsyncSession, occurrence_id: UUID, *, limit: int = 50, offset: int = 0
) -> HistoryPage:
    async with session.begin():
        await occurrence_row(session, occurrence_id)
        filter_id = history.c.occurrence_id == occurrence_id
        total = await session.scalar(select(func.count()).select_from(history).where(filter_id))
        rows = (
            (
                await session.execute(
                    select(history)
                    .where(filter_id)
                    .order_by(history.c.version)
                    .offset(offset)
                    .limit(limit)
                )
            )
            .mappings()
            .all()
        )
    return HistoryPage(
        items=[HistoryRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )
