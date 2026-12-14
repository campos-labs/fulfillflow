"""Core occurrence use cases shared by HTML, JSON and administration."""

from uuid import UUID

from fulfillflow.occurrences.domain import OccurrenceStatus, operator_actions
from fulfillflow.occurrences.queries import get_occurrence, list_history, list_occurrences
from fulfillflow.occurrences.schemas import OccurrenceRead
from fulfillflow.occurrences.service import (
    change_occurrence,
    create_occurrence,
    reassign_occurrence,
)

__all__ = [
    "OccurrenceStatus",
    "available_actions",
    "change_occurrence",
    "create_occurrence",
    "get_occurrence",
    "list_history",
    "list_occurrences",
    "reassign_occurrence",
]


def available_actions(occurrence: OccurrenceRead, actor_id: UUID, role: str) -> tuple[str, ...]:
    """Expose the same transitions to server-rendered controls."""
    if role != "operator":
        return ()
    return operator_actions(occurrence.status, occurrence.assignee_id, actor_id)
