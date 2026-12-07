"""HTML entry points for Core occurrence queries and commands."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from fulfillflow.access.public import OperationForbiddenError, access_display_names
from fulfillflow.api.dependencies import get_clock, get_session
from fulfillflow.contracts.problems import ServiceProblemError
from fulfillflow.occurrences.public import (
    OccurrenceStatus,
    available_actions,
    change_occurrence,
    create_occurrence,
    get_occurrence,
    list_history,
    list_occurrences,
)
from fulfillflow.occurrences.schemas import OccurrenceChange, OccurrenceCreate
from fulfillflow.shared import Clock, new_uuid
from fulfillflow.web.forms import (
    FormBoundaryError,
    query_values,
    read_strict_form,
    validation_messages,
)
from fulfillflow.web.responses import redirect_with_flash, render_page
from fulfillflow.web.router import _csrf_error, _pager, _query_error
from fulfillflow.web.security import verify_csrf

router = APIRouter(prefix="/occurrences", include_in_schema=False)
Session = Annotated[AsyncSession, Depends(get_session)]
RequestClock = Annotated[Clock, Depends(get_clock)]
Action = Literal["assume", "notes", "close"]

_PAGE_SIZE = 25
_FILTER_FIELDS = ("status", "assignee_id", "shipment_id")
_CREATE_FIELDS = ("shipment_id", "reason", "description", "operation_id")
_ACTION_FIELDS = ("expected_version", "operation_id")
_STATUS_LABELS = {"OPEN": "Aberta", "IN_PROGRESS": "Em atendimento", "CLOSED": "Encerrada"}
_ACTION_LABELS = {
    "CREATE": "Abertura",
    "ASSUME": "Atribuição",
    "NOTE": "Providência",
    "CLOSE": "Encerramento",
    "REASSIGN": "Reatribuição",
}


class OccurrenceListQuery(BaseModel):
    status: OccurrenceStatus | None = None
    assignee_id: UUID | None = None
    shipment_id: UUID | None = None
    page: int = Field(default=1, ge=1, le=1_000_000)


@router.get("", name="web-occurrences-list")
async def index(request: Request, session: Session) -> Response:
    try:
        raw = query_values(request, {*_FILTER_FIELDS, "page"})
        query = OccurrenceListQuery.model_validate(
            {key: value for key, value in raw.items() if value}
        )
    except (FormBoundaryError, ValidationError) as error:
        return _query_error(request, error)
    result = await list_occurrences(
        session,
        status=query.status,
        assignee_id=query.assignee_id,
        shipment_id=query.shipment_id,
        limit=_PAGE_SIZE,
        offset=(query.page - 1) * _PAGE_SIZE,
    )
    return render_page(
        request,
        "content/occurrences_list.html",
        title="Ocorrências",
        section="occurrences",
        context={
            "occurrences": result.items,
            "statuses": _STATUS_LABELS,
            "filters": {key: raw.get(key, "") for key in _FILTER_FIELDS},
            "pager": _pager(request, query.page, _PAGE_SIZE, result.total),
            "names": await access_display_names(
                session, {row.assignee_id for row in result.items if row.assignee_id is not None}
            ),
        },
    )


@router.get("/new", name="web-occurrences-new")
async def new(request: Request, shipment_id: UUID | None = None) -> Response:
    if request.state.access_identity.role != "operator":
        raise OperationForbiddenError()
    return _create_form(request, {"shipment_id": str(shipment_id or "")})


@router.post("", name="web-occurrences-create")
async def create(request: Request, session: Session, clock: RequestClock) -> Response:
    try:
        submitted = await read_strict_form(request, fields=_CREATE_FIELDS)
    except FormBoundaryError as error:
        return _create_form(request, {}, errors={"form": [error.message]}, status_code=422)
    if not verify_csrf(request, submitted.csrf_token):
        return _csrf_error(request)
    try:
        payload = OccurrenceCreate.model_validate(submitted.fields)
    except ValidationError as error:
        return _create_form(
            request, submitted.fields, errors=validation_messages(error), status_code=422
        )
    try:
        occurrence = await create_occurrence(session, clock, request.state.access_token, payload)
    except ServiceProblemError as error:
        if error.status_code != 404:
            raise
        return _create_form(
            request, submitted.fields, errors={"shipment_id": [error.detail]}, status_code=404
        )
    except SQLAlchemyError:
        return _retry_form(
            request,
            submitted.fields,
            action_path=str(request.app.url_path_for("web-occurrences-create")),
        )
    return redirect_with_flash(
        request,
        "web-occurrence-detail",
        flash="occurrence-created",
        path_params={"occurrence_id": occurrence.id},
    )


@router.get("/{occurrence_id}", name="web-occurrence-detail")
async def detail(
    request: Request,
    session: Session,
    occurrence_id: UUID,
    page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
) -> Response:
    return await _detail(request, session, occurrence_id, page=page)


@router.post("/{occurrence_id}/{action}", name="web-occurrence-action")
async def apply_action(
    request: Request,
    session: Session,
    clock: RequestClock,
    occurrence_id: UUID,
    action: Action,
) -> Response:
    fields = _ACTION_FIELDS if action == "assume" else (*_ACTION_FIELDS, "content")
    try:
        submitted = await read_strict_form(request, fields=fields)
    except FormBoundaryError as error:
        return await _detail(
            request, session, occurrence_id, errors={"form": [error.message]}, status_code=422
        )
    if not verify_csrf(request, submitted.csrf_token):
        return _csrf_error(request)
    try:
        payload = OccurrenceChange.model_validate(submitted.fields)
    except ValidationError as error:
        return await _detail(
            request,
            session,
            occurrence_id,
            submitted_action=action,
            values=submitted.fields,
            errors=validation_messages(error),
            status_code=422,
        )
    try:
        await change_occurrence(
            session, clock, request.state.access_token, occurrence_id, action, payload
        )
    except ServiceProblemError as error:
        if error.status_code != 409:
            raise
        return render_page(
            request,
            "content/occurrence_conflict.html",
            title="Conflito no atendimento",
            section="occurrences",
            status_code=409,
            context={
                "occurrence_id": occurrence_id,
                "detail": error.detail,
                "request_id": request.state.request_id,
            },
        )
    except SQLAlchemyError:
        return _retry_form(
            request,
            submitted.fields,
            action_path=str(
                request.app.url_path_for(
                    "web-occurrence-action", occurrence_id=occurrence_id, action=action
                )
            ),
        )
    return redirect_with_flash(
        request,
        "web-occurrence-detail",
        flash={
            "assume": "occurrence-assumed",
            "notes": "occurrence-note-recorded",
            "close": "occurrence-closed",
        }[action],
        path_params={"occurrence_id": occurrence_id},
    )


def _create_form(
    request: Request,
    values: dict[str, str],
    *,
    errors: dict[str, list[str]] | None = None,
    status_code: int = 200,
) -> Response:
    fields = dict.fromkeys(_CREATE_FIELDS, "") | values
    fields["operation_id"] = fields["operation_id"] or str(new_uuid())
    return render_page(
        request,
        "content/occurrence_create.html",
        title="Abrir ocorrência",
        section="occurrences",
        status_code=status_code,
        context={
            "values": fields,
            "errors": errors or {},
            "request_id": request.state.request_id,
        },
    )


async def _detail(
    request: Request,
    session: AsyncSession,
    occurrence_id: UUID,
    *,
    page: int = 1,
    submitted_action: Action | None = None,
    values: dict[str, str] | None = None,
    errors: dict[str, list[str]] | None = None,
    status_code: int = 200,
) -> Response:
    occurrence = await get_occurrence(session, occurrence_id)
    history = await list_history(
        session, occurrence_id, limit=_PAGE_SIZE, offset=(page - 1) * _PAGE_SIZE
    )
    identity = request.state.access_identity
    forms = {
        action: {"operation_id": str(new_uuid()), "expected_version": str(occurrence.version)}
        for action in available_actions(occurrence, identity.user_id, identity.role)
    }
    if submitted_action is not None and submitted_action in forms and values:
        forms[submitted_action].update(values)
    names = await access_display_names(
        session,
        {
            identifier
            for row in history.items
            for identifier in (row.actor_id, row.previous_assignee_id, row.assignee_id)
            if identifier is not None
        }
        | ({occurrence.assignee_id} if occurrence.assignee_id is not None else set()),
    )
    return render_page(
        request,
        "content/occurrence_detail.html",
        title="Atendimento de ocorrência",
        section="occurrences",
        status_code=status_code,
        context={
            "occurrence": occurrence,
            "statuses": _STATUS_LABELS,
            "history": history.items,
            "history_actions": _ACTION_LABELS,
            "names": names,
            "pager": _pager(request, page, _PAGE_SIZE, history.total),
            "forms": forms,
            "submitted_action": submitted_action,
            "errors": errors or {},
            "request_id": request.state.request_id,
        },
    )


def _retry_form(request: Request, values: dict[str, str], *, action_path: str) -> Response:
    # The database may have committed before the failure reached the request. Keep the
    # submitted operation and version until the operator explicitly retries this action.
    return render_page(
        request,
        "content/occurrence_retry.html",
        title="Resultado indisponível",
        section="occurrences",
        status_code=503,
        context={"values": values, "action_path": action_path},
    )
