"""The write switch: turn this app's actions on or off, recorded with who and why."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.deps import ActorDep, ClientsDep, SettingsDep, WriteStateDep
from app.models.actions import ActionResult, BlockedReason
from app.services import writes
from app.services.actions import ActionBlocked
from app.services.writes import WriteState
from app.store.activity import ActivityLogError
from app.store.factory import activity_log

router = APIRouter(prefix="/writes", tags=["writes"])

_STATUS = {"locked": 409, "reason_required": 422, "unauthenticated": 401, "log_unavailable": 503}


class SwitchRequest(BaseModel):
    enabled: bool
    reason: str | None = Field(default=None, max_length=500)


@router.get("", response_model=WriteState)
def get_writes(state: WriteStateDep) -> WriteState:
    return state


@router.post("", response_model=WriteState)
def set_writes(  # noqa: ANN201
    request: SwitchRequest, clients: ClientsDep, settings: SettingsDep, actor: ActorDep
):
    try:
        try:
            store = activity_log(settings, actor)
        except ActivityLogError as exc:
            raise ActionBlocked(
                BlockedReason.LOG_UNAVAILABLE,
                f"The activity log is unavailable, so the switch cannot be recorded. {exc}",
            ) from exc
        return writes.set_switch(
            settings, store, clients.namespace, actor, request.enabled, request.reason
        )
    except ActionBlocked as exc:
        body = ActionResult(
            executed=False,
            dry_run=False,
            blocked_reason=exc.reason,
            detail=exc.detail,
            remediation=exc.remediation,
        )
        return JSONResponse(status_code=_STATUS.get(exc.reason, 409), content=body.model_dump())
    except ActivityLogError as exc:
        body = ActionResult(
            executed=False,
            dry_run=False,
            blocked_reason=BlockedReason.LOG_UNAVAILABLE,
            detail=str(exc),
        )
        return JSONResponse(status_code=503, content=body.model_dump())
