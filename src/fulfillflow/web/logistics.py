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


@dataclass(frozen=True)
class Logistics:
    order: OrderRead
    shipment: ShipmentRead
    timeline: TrackingEventList | None
    terminals: dict[UUID, NotificationRead] | None
    progress: dict[UUID, NotificationStatusView]
    pending: bool


async def _timeline(client: TrackingClient, shipment_id: UUID) -> TrackingEventList | None:
    try:
        page = await client.timeline(shipment_id, page=1, page_size=5)
    except ServiceProblemError:
        return None
    return page if all(row.shipment_id == shipment_id for row in page.items) else None


async def _terminals(
    client: NotificationsClient, shipment_id: UUID
) -> dict[UUID, NotificationRead] | None:
    try:
        page = await client.list(shipment_id=shipment_id)
    except ServiceProblemError:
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
    if timeline and terminals is not None:
        query = NotificationStatusQuery(session, clock, notifications)
        # Only unresolved applied transitions need the detailed publication/inbox query.
        for event in timeline.items:
            if event.application_result != "APPLIED" or event.id in terminals:
                continue
            try:
                status = await query.get(event.id)
            except ServiceProblemError:
                break
            progress[event.id] = status
            if (
                status.required
                and not status.notification_id
                and "BLOCKED" not in (status.publication, status.processing)
            ):
                pending = True
    return Logistics(order, shipment, timeline, terminals, progress, pending)
