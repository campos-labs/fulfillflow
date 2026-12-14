"""Core tables for occurrences, append-only history, and operation receipts."""

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

from fulfillflow.db.base import Base

occurrences = Table(
    "occurrences",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column("shipment_id", Uuid, ForeignKey("shipments.id", ondelete="RESTRICT"), nullable=False),
    Column("reason", String(255), nullable=False),
    Column("description", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("assignee_id", Uuid, ForeignKey("access_users.id", ondelete="RESTRICT")),
    Column("version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("length(btrim(reason)) > 0", name="reason_nonempty"),
    CheckConstraint("version >= 1", name="positive_version"),
    CheckConstraint(
        "(status = 'OPEN' AND assignee_id IS NULL) OR "
        "(status IN ('IN_PROGRESS', 'CLOSED') AND assignee_id IS NOT NULL)",
        name="status_assignee",
    ),
)
Index("ix_occurrences_shipment_id", occurrences.c.shipment_id)
Index("ix_occurrences_assignee_id", occurrences.c.assignee_id)
Index("ix_occurrences_status", occurrences.c.status)

history = Table(
    "occurrence_history",
    Base.metadata,
    Column("id", Uuid, primary_key=True),
    Column(
        "occurrence_id", Uuid, ForeignKey("occurrences.id", ondelete="RESTRICT"), nullable=False
    ),
    Column("version", Integer, nullable=False),
    Column("action", String(16), nullable=False),
    Column("actor_id", Uuid, ForeignKey("access_users.id", ondelete="RESTRICT")),
    Column("executor", String(255)),
    Column("content", Text),
    Column("previous_assignee_id", Uuid, ForeignKey("access_users.id", ondelete="RESTRICT")),
    Column("assignee_id", Uuid, ForeignKey("access_users.id", ondelete="RESTRICT")),
    Column("operation_id", Uuid, nullable=False),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("occurrence_id", "version", name="uq_occurrence_history_occurrence_version"),
    CheckConstraint("version >= 1", name="positive_version"),
    CheckConstraint(
        "(action = 'REASSIGN' AND actor_id IS NULL AND executor IS NOT NULL "
        "AND length(btrim(executor)) > 0) OR "
        "(action IN ('CREATE', 'ASSUME', 'NOTE', 'CLOSE') AND actor_id IS NOT NULL "
        "AND executor IS NULL)",
        name="action_attribution",
    ),
    CheckConstraint(
        "action NOT IN ('NOTE', 'CLOSE', 'REASSIGN') OR "
        "(content IS NOT NULL AND length(btrim(content)) > 0)",
        name="action_content",
    ),
    CheckConstraint(
        "action <> 'REASSIGN' OR (previous_assignee_id IS NOT NULL AND "
        "assignee_id IS NOT NULL AND previous_assignee_id <> assignee_id)",
        name="reassignment",
    ),
)

receipts = Table(
    "occurrence_receipts",
    Base.metadata,
    Column("actor_key", String(255), primary_key=True),
    Column("operation_id", Uuid, primary_key=True),
    Column("command", String(16), nullable=False),
    Column("resource_id", Uuid, nullable=False),
    Column("payload_sha256", CHAR(64), nullable=False),
    Column("result", JSONB(none_as_null=True)),
    CheckConstraint("payload_sha256 ~ '^[0-9a-f]{64}$'", name="hash_lower_hex"),
)
