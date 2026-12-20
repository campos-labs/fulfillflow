"""Bounded read model for the logistics panel of an occurrence."""

import asyncio
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from fulfillflow.contracts.notifications import NotificationRead, NotificationStatusView
from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.contracts.tracking import TrackingEventList
from fulfillflow.core.notification_queries import NotificationStatusQuery
from fulfillflow.core.notifications_client import NotificationsClient
from fulfillflow.core.tracking_client import TrackingClient
from fulfillflow.occurrences.schemas import OccurrenceRead
from fulfillflow.orders.public import OrderService
from fulfillflow.orders.schemas import OrderRead
from fulfillflow.shared import Clock
from fulfillflow.shipments.public import ShipmentService
from fulfillflow.shipments.schemas import ShipmentRead
from fulfillflow.web.queries import SUMMARY_SECONDS

# Reserve margin for Core reads, rendering and transport under the 10 s HTMX limit.
PROGRESS_SECONDS = 4.0


@dataclass(frozen=True)
class Logistics:
    order: OrderRead
    shipment: ShipmentRead
    timeline: TrackingEventList | None
    terminals: dict[UUID, NotificationRead] | None
    progress: dict[UUID, NotificationStatusView]
    pending: bool
    incomplete: bool


async def _timeline(client: TrackingClient, shipment_id: UUID) -> TrackingEventList | None:
    try:
        async with asyncio.timeout(SUMMARY_SECONDS):
            page = await client.timeline(shipment_id, page=1, page_size=5)
    except (ServiceProblemError, TimeoutError):
        return None
    return page if all(row.shipment_id == shipment_id for row in page.items) else None


async def _terminals(
    client: NotificationsClient, shipment_id: UUID
) -> dict[UUID, NotificationRead] | None:
    try:
        async with asyncio.timeout(SUMMARY_SECONDS):
            page = await client.list(shipment_id=shipment_id)
    except (ServiceProblemError, TimeoutError):
        return None
    return {item.tracking_event_id: item for item in page.items if item.shipment_id == shipment_id}


async def logistics_view(
    session: AsyncSession,
    clock: Clock,
    occurrence: OccurrenceRead,
    tracking: TrackingClient,
    notifications: NotificationsClient,
) -> Logistics:
    order = OrderRead.from_order(await OrderService(session, clock).get(occurrence.order_id))
    shipment = ShipmentRead.from_view(
        await ShipmentService(session, clock).get(occurrence.shipment_id)
    )
    timeline, terminals = await asyncio.gather(
        _timeline(tracking, shipment.id), _terminals(notifications, shipment.id)
    )
    progress: dict[UUID, NotificationStatusView] = {}
    pending = False
    incomplete = False
    if timeline and terminals is not None:
        query = NotificationStatusQuery(session, clock, notifications)
        # Only unresolved applied transitions need the detailed publication/inbox query.
        unresolved = [
            event
            for event in timeline.items
            if event.application_result == "APPLIED" and event.id not in terminals
        ]
        # Each query owns a transaction on the same session. Run serially and
        # reserve a share of the remaining time for every later event.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PROGRESS_SECONDS
        for index, event in enumerate(unresolved):
            remaining = deadline - loop.time()
            if remaining <= 0:
                incomplete = True
                break
            try:
                async with asyncio.timeout(remaining / (len(unresolved) - index)):
                    status = await query.get(event.id)
            except (ServiceProblemError, TimeoutError):
                incomplete = True
                continue
            progress[event.id] = status
            if (
                status.required
                and not status.notification_id
                and "BLOCKED" not in (status.publication, status.processing)
            ):
                pending = True
    return Logistics(order, shipment, timeline, terminals, progress, pending, incomplete)
