"""State and ownership rules for occurrence handling."""

from enum import StrEnum
from typing import Literal
from uuid import UUID

Action = Literal["assume", "notes", "close"]


class OccurrenceStatus(StrEnum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    CLOSED = "CLOSED"


def is_responsible(assignee_id: UUID | None, actor_id: UUID) -> bool:
    return assignee_id == actor_id


def operator_actions(
    status: OccurrenceStatus, assignee_id: UUID | None, actor_id: UUID
) -> tuple[Action, ...]:
    if status == OccurrenceStatus.OPEN:
        return ("assume",)
    if status == OccurrenceStatus.IN_PROGRESS and is_responsible(assignee_id, actor_id):
        return ("notes", "close")
    return ()
