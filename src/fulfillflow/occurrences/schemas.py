"""Public command and query contracts for occurrence handling."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from fulfillflow.occurrences.domain import OccurrenceStatus

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Details = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
Content = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class OccurrenceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shipment_id: UUID
    operation_id: UUID
    reason: Reason
    description: Details = ""


class OccurrenceOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: UUID
    expected_version: Annotated[int, Field(ge=1, le=2147483647)]


class OccurrenceChange(OccurrenceOperation):
    content: Content | None = None


class OccurrenceWithContent(OccurrenceOperation):
    content: Content


class OccurrenceRead(BaseModel):
    id: UUID
    shipment_id: UUID
    order_id: UUID
    reason: str
    description: str
    status: OccurrenceStatus
    assignee_id: UUID | None
    version: int
    created_at: datetime
    updated_at: datetime


class HistoryRead(BaseModel):
    id: UUID
    occurrence_id: UUID
    version: int
    action: Literal["CREATE", "ASSUME", "NOTE", "CLOSE", "REASSIGN"]
    actor_id: UUID | None
    executor: str | None
    content: str | None
    previous_assignee_id: UUID | None
    assignee_id: UUID | None
    operation_id: UUID
    occurred_at: datetime


class OccurrencePage(BaseModel):
    items: list[OccurrenceRead]
    total: int
    limit: int
    offset: int


class HistoryPage(BaseModel):
    items: list[HistoryRead]
    total: int
    limit: int
    offset: int
