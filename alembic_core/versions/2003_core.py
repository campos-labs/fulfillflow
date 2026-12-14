"""Persist occurrence state, history, and idempotent operation receipts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "2003_core"
down_revision = "2002_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "occurrences",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "shipment_id",
            sa.Uuid,
            sa.ForeignKey("shipments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(255), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("assignee_id", sa.Uuid, sa.ForeignKey("access_users.id", ondelete="RESTRICT")),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("length(btrim(reason)) > 0", name="reason_nonempty"),
        sa.CheckConstraint("version >= 1", name="positive_version"),
        sa.CheckConstraint(
            "(status = 'OPEN' AND assignee_id IS NULL) OR "
            "(status IN ('IN_PROGRESS', 'CLOSED') AND assignee_id IS NOT NULL)",
            name="status_assignee",
        ),
    )
    for column in ("shipment_id", "assignee_id", "status"):
        op.create_index(f"ix_occurrences_{column}", "occurrences", [column])
    op.create_table(
        "occurrence_history",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "occurrence_id",
            sa.Uuid,
            sa.ForeignKey("occurrences.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.Uuid, sa.ForeignKey("access_users.id", ondelete="RESTRICT")),
        sa.Column("executor", sa.String(255)),
        sa.Column("content", sa.Text),
        sa.Column(
            "previous_assignee_id",
            sa.Uuid,
            sa.ForeignKey("access_users.id", ondelete="RESTRICT"),
        ),
        sa.Column("assignee_id", sa.Uuid, sa.ForeignKey("access_users.id", ondelete="RESTRICT")),
        sa.Column("operation_id", sa.Uuid, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "occurrence_id", "version", name="uq_occurrence_history_occurrence_version"
        ),
        sa.CheckConstraint("version >= 1", name="positive_version"),
        sa.CheckConstraint(
            "(action = 'REASSIGN' AND actor_id IS NULL AND executor IS NOT NULL "
            "AND length(btrim(executor)) > 0) OR "
            "(action IN ('CREATE', 'ASSUME', 'NOTE', 'CLOSE') AND actor_id IS NOT NULL "
            "AND executor IS NULL)",
            name="action_attribution",
        ),
        sa.CheckConstraint(
            "action NOT IN ('NOTE', 'CLOSE', 'REASSIGN') OR "
            "(content IS NOT NULL AND length(btrim(content)) > 0)",
            name="action_content",
        ),
        sa.CheckConstraint(
            "action <> 'REASSIGN' OR (previous_assignee_id IS NOT NULL AND "
            "assignee_id IS NOT NULL AND previous_assignee_id <> assignee_id)",
            name="reassignment",
        ),
    )
    op.create_table(
        "occurrence_receipts",
        sa.Column("actor_key", sa.String(255), primary_key=True),
        sa.Column("operation_id", sa.Uuid, primary_key=True),
        sa.Column("command", sa.String(16), nullable=False),
        sa.Column("resource_id", sa.Uuid, nullable=False),
        sa.Column("payload_sha256", sa.CHAR(64), nullable=False),
        sa.Column("result", JSONB(none_as_null=True)),
        sa.CheckConstraint("payload_sha256 ~ '^[0-9a-f]{64}$'", name="hash_lower_hex"),
    )


def downgrade() -> None:
    op.drop_table("occurrence_receipts")
    op.drop_table("occurrence_history")
    op.drop_table("occurrences")
