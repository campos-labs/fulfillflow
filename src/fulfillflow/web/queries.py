"""Read-only web compositions over public module contracts."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.contracts.tracking import CarrierEventFilters, CarrierEventSummaryRead
from fulfillflow.contracts.values import InboxStatus
from fulfillflow.core.notifications_client import NotificationsClient
from fulfillflow.core.tracking_client import TrackingClient
from fulfillflow.orders.public import OrderService, OrdersPublic, OrderStatus
from fulfillflow.orders.schemas import OrderFilters, OrderRead
from fulfillflow.shared import Clock
from fulfillflow.shipments.public import (
    ShipmentReceipts,
    ShipmentService,
    ShipmentsPublic,
    ShipmentStatus,
)
from fulfillflow.shipments.schemas import (
    ShipmentListFilters,
    ShipmentSummaryRead,
)

SUMMARY_SECONDS = 3.0
_COUNT_PAGE_SIZE = 1
_RECENT_EVENT_COUNT = 10


@dataclass(frozen=True, slots=True)
class OrderDetailView:
    """Consistent Order detail composed only from public facades and schemas."""

    order: OrderRead
    shipments: list[ShipmentSummaryRead]

    @property
    def can_confirm(self) -> bool:
        """Offer confirmation only when it changes the Order state."""
        return self.order.status is OrderStatus.CREATED

    @property
    def can_cancel(self) -> bool:
        """Offer cancellation only before the Order has been confirmed."""
        return self.order.status is OrderStatus.CREATED

    @property
    def can_create_shipment(self) -> bool:
        """Offer Shipment creation only for a confirmed Order."""
        return self.order.status is OrderStatus.CONFIRMED


@dataclass(frozen=True, slots=True)
class DashboardView:
    """Operational counts plus sanitized recent inbox projections."""

    order_counts: dict[str, int]
    shipment_counts: dict[str, int]
    inbox_counts: dict[str, int] | None
    notification_counts: dict[str, int] | None
    recent_events: list[CarrierEventSummaryRead] | None


async def get_order_detail(session: AsyncSession, order_id: UUID) -> OrderDetailView:
    """Hold a shared Order lock while reading Shipment-owned summaries."""
    async with session.begin():
        order = await OrdersPublic(session).lock_for_detail(order_id)
        shipments = await ShipmentsPublic(session).summaries_for_order(order_id)
    return OrderDetailView(
        order=OrderRead.from_order(order),
        shipments=[ShipmentSummaryRead.from_summary(item) for item in shipments],
    )


async def get_dashboard(
    session: AsyncSession,
    clock: Clock,
    tracking: TrackingClient,
    notifications: NotificationsClient,
) -> DashboardView:
    """Build the approved dashboard without direct model or repository access."""
    orders = OrderService(session, clock)
    shipments = ShipmentService(session, clock)

    order_counts: dict[str, int] = {}
    for order_status in OrderStatus:
        order_page = await orders.list(
            OrderFilters(status=order_status),
            page=1,
            page_size=_COUNT_PAGE_SIZE,
        )
        order_counts[order_status.value] = order_page.total

    shipment_counts: dict[str, int] = {}
    for shipment_status in ShipmentStatus:
        shipment_page = await shipments.list(
            ShipmentListFilters(status=shipment_status),
            page=1,
            page_size=_COUNT_PAGE_SIZE,
        )
        shipment_counts[shipment_status.value] = shipment_page.total

    # Local services have released their SQL scopes. Neither task uses the Core session.
    (inbox_counts, recent), notification_counts = await asyncio.gather(
        _inbox_summary(tracking), _notification_counts(notifications)
    )
    return DashboardView(
        order_counts=order_counts,
        shipment_counts=shipment_counts,
        inbox_counts=inbox_counts,
        notification_counts=notification_counts,
        recent_events=recent,
    )


async def _inbox_summary(
    tracking: TrackingClient,
) -> tuple[dict[str, int] | None, list[CarrierEventSummaryRead] | None]:
    recent = None
    counts = {}
    try:
        # One budget covers the recent page and all status counts together.
        async with asyncio.timeout(SUMMARY_SECONDS):
            recent = await tracking.list_inbox(
                CarrierEventFilters(), page=1, page_size=_RECENT_EVENT_COUNT
            )
            for status in InboxStatus:
                result = await tracking.list_inbox(
                    CarrierEventFilters(status=status), page=1, page_size=_COUNT_PAGE_SIZE
                )
                counts[status.value] = result.total
    except (ServiceProblemError, TimeoutError):
        return None, recent.items if recent is not None else None
    return counts, recent.items


async def _notification_counts(notifications: NotificationsClient) -> dict[str, int] | None:
    try:
        async with asyncio.timeout(SUMMARY_SECONDS):
            counts = await notifications.counts()
    except (ServiceProblemError, TimeoutError):
        return None
    return {"SIMULATED": counts.simulated, "FAILED": counts.failed}


async def has_notification_receipt(session: AsyncSession, event_id: UUID) -> bool:
    """Only offer Core progress navigation when its required receipt exists."""
    async with session.begin():
        return await ShipmentReceipts(session).get(event_id) is not None
