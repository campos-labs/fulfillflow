"""Authenticated JSON endpoints for occurrence queries and commands."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from fulfillflow.api.dependencies import get_clock, get_session
from fulfillflow.occurrences.public import (
    OccurrenceStatus,
    change_occurrence,
    create_occurrence,
    get_occurrence,
    list_history,
    list_occurrences,
)
from fulfillflow.occurrences.schemas import (
    HistoryPage,
    OccurrenceChange,
    OccurrenceCreate,
    OccurrenceOperation,
    OccurrencePage,
    OccurrenceRead,
    OccurrenceWithContent,
)
from fulfillflow.shared import Clock

router = APIRouter(prefix="/occurrences", tags=["occurrences"])
Session = Annotated[AsyncSession, Depends(get_session)]
RequestClock = Annotated[Clock, Depends(get_clock)]


@router.get("")
async def search(
    session: Session,
    status: OccurrenceStatus | None = None,
    assignee_id: UUID | None = None,
    shipment_id: UUID | None = None,
    page: Annotated[int, Query(ge=1, le=21474836)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> OccurrencePage:
    return await list_occurrences(
        session,
        status=status,
        assignee_id=assignee_id,
        shipment_id=shipment_id,
        limit=page_size,
        offset=(page - 1) * page_size,
    )


@router.get("/{occurrence_id}")
async def detail(occurrence_id: UUID, session: Session) -> OccurrenceRead:
    return await get_occurrence(session, occurrence_id)


@router.get("/{occurrence_id}/history")
async def history(
    occurrence_id: UUID,
    session: Session,
    page: Annotated[int, Query(ge=1, le=21474836)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> HistoryPage:
    return await list_history(
        session, occurrence_id, limit=page_size, offset=(page - 1) * page_size
    )


@router.post("", status_code=201)
async def create(
    payload: OccurrenceCreate,
    request: Request,
    session: Session,
    clock: RequestClock,
) -> OccurrenceRead:
    return await create_occurrence(session, clock, request.state.access_token, payload)


@router.post("/{occurrence_id}/assume")
async def assume(
    occurrence_id: UUID,
    payload: OccurrenceOperation,
    request: Request,
    session: Session,
    clock: RequestClock,
) -> OccurrenceRead:
    return await change_occurrence(
        session,
        clock,
        request.state.access_token,
        occurrence_id,
        "assume",
        OccurrenceChange.model_validate(payload.model_dump()),
    )


@router.post("/{occurrence_id}/notes")
async def note(
    occurrence_id: UUID,
    payload: OccurrenceWithContent,
    request: Request,
    session: Session,
    clock: RequestClock,
) -> OccurrenceRead:
    return await change_occurrence(
        session,
        clock,
        request.state.access_token,
        occurrence_id,
        "notes",
        OccurrenceChange.model_validate(payload.model_dump()),
    )


@router.post("/{occurrence_id}/close")
async def close(
    occurrence_id: UUID,
    payload: OccurrenceWithContent,
    request: Request,
    session: Session,
    clock: RequestClock,
) -> OccurrenceRead:
    return await change_occurrence(
        session,
        clock,
        request.state.access_token,
        occurrence_id,
        "close",
        OccurrenceChange.model_validate(payload.model_dump()),
    )
