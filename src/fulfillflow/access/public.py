"""Public technical access contract used by transaction coordinators."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from fulfillflow.access.service import AccessService, Identity, OperationForbiddenError
from fulfillflow.access.tables import users
from fulfillflow.shared import Clock

__all__ = [
    "OperationForbiddenError",
    "access_display_names",
    "authorize_mutation",
    "lock_operator_accounts",
    "require_operator",
]


async def require_operator(session: AsyncSession, clock: Clock, token: str) -> Identity:
    """Authorize a user-initiated write within the caller's transaction."""
    return await AccessService(session, clock).authenticate(token, mutation=True)


async def lock_operator_accounts(session: AsyncSession, user_ids: set[UUID]) -> set[UUID]:
    """Lock all participant rows by ID before returning currently eligible operators."""
    rows = await session.execute(
        select(users.c.id, users.c.role, users.c.enabled)
        .where(users.c.id.in_(user_ids))
        .order_by(users.c.id)
        .with_for_update(read=True)
    )
    return {user_id for user_id, role, enabled in rows if enabled and role == "operator"}


async def authorize_mutation(session: AsyncSession, clock: Clock) -> None:
    """Recheck HTTP authority under a shared owner lock in the business transaction.

    Trusted local workers do not have browser credentials. The HTTP boundary always
    binds an opaque token, and never uses this absence as an HTTP bypass.
    """
    token = session.info.get("access_token")
    if token is not None:
        await require_operator(session, clock, token)


async def access_display_names(session: AsyncSession, user_ids: set[UUID]) -> dict[UUID, str]:
    """Read labels for known participants, including blocked identities in history."""
    if not user_ids:
        return {}
    labels = await session.execute(
        select(users.c.id, users.c.display_name).where(users.c.id.in_(user_ids))
    )
    return {identifier: name for identifier, name in labels.tuples()}
