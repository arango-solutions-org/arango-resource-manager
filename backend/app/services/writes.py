"""Whether this app may change anything, and the switch that decides it.

ARM_READ_ONLY set where the app is deployed wins outright: `true` locks writes
off, `false` keeps them on, and the in-app switch is disabled either way. Left
unset, the app starts read-only and anyone signed in can turn writes on or off
from Settings, with a reason.

The switch has no state of its own. Turning writes on or off is recorded in
the activity log like any other action, and the current state is the latest
such record, so who opened the namespace, when and why is in the same place as
everything they did with it. Writes turned on switch themselves off after
ARM_WRITES_AUTO_OFF_HOURS, so a switch nobody remembers does not stay open.

When the log cannot be read, writes are off: no record, no change.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel

from app.config import Settings
from app.identity import Actor
from app.models.actions import BlockedReason
from app.services.actions import ActionBlocked, check_attribution
from app.store.activity import (
    SWITCH_OFF,
    SWITCH_ON,
    ActivityLog,
    ActivityLogError,
    ActivityStart,
    SwitchRecord,
)


class WriteState(BaseModel):
    read_only: bool
    source: Literal["deployment", "switch", "default", "log_unavailable"]
    """deployment: ARM_READ_ONLY decides. switch: someone set it here.
    default: nobody has, so writes are off."""

    locked: bool
    """True when ARM_READ_ONLY is set, so the switch cannot change anything."""

    changed_by: str | None = None
    changed_at: str | None = None
    reason: str | None = None
    expires_at: str | None = None
    """When writes turn themselves off. In the past means they already did."""

    auto_off_hours: float = 0.0
    detail: str | None = None


def _parse(ts: str) -> datetime:
    parsed = datetime.fromisoformat(ts)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def state_from(
    settings: Settings, record: SwitchRecord | None, now: datetime | None = None
) -> WriteState:
    if settings.read_only is not None:
        return WriteState(
            read_only=settings.read_only,
            source="deployment",
            locked=True,
            auto_off_hours=settings.writes_auto_off_hours,
        )
    if record is None:
        return WriteState(
            read_only=True,
            source="default",
            locked=False,
            auto_off_hours=settings.writes_auto_off_hours,
        )

    expires_at: str | None = None
    enabled = record.enabled
    if enabled and settings.writes_auto_off_hours > 0:
        expiry = _parse(record.at) + timedelta(hours=settings.writes_auto_off_hours)
        expires_at = expiry.isoformat()
        if (now or datetime.now(UTC)) >= expiry:
            enabled = False

    return WriteState(
        read_only=not enabled,
        source="switch",
        locked=False,
        changed_by=record.actor,
        changed_at=record.at,
        reason=record.reason,
        expires_at=expires_at,
        auto_off_hours=settings.writes_auto_off_hours,
    )


def resolve(settings: Settings, store: ActivityLog | None, namespace: str) -> WriteState:
    """The state now. Off when the log is unreadable, unless the deployment decides."""
    if settings.read_only is not None or store is None:
        state = state_from(settings, None)
        if store is None and settings.read_only is None:
            return state.model_copy(
                update={
                    "source": "log_unavailable",
                    "detail": "The activity log is unavailable, so writes stay off.",
                }
            )
        return state
    try:
        return state_from(settings, store.last_switch(namespace))
    except ActivityLogError as exc:
        return state_from(settings, None).model_copy(
            update={"source": "log_unavailable", "detail": f"Writes stay off: {exc}"}
        )


def effective(settings: Settings, state: WriteState) -> Settings:
    """Settings with read_only resolved, for the action routes to check."""
    return settings.model_copy(update={"read_only": state.read_only})


def set_switch(
    settings: Settings,
    store: ActivityLog,
    namespace: str,
    actor: Actor | None,
    enabled: bool,
    reason: str | None,
) -> WriteState:
    """Turn writes on or off, recorded with who and why."""
    if settings.read_only is not None:
        raise ActionBlocked(
            BlockedReason.LOCKED,
            "Writes are set where the app is deployed, so this switch cannot change them.",
            "Remove ARM_READ_ONLY from the app's environment to use the switch.",
        )
    text = check_attribution(actor, reason)
    assert actor is not None
    activity = store.begin(
        ActivityStart(
            action=SWITCH_ON if enabled else SWITCH_OFF,
            namespace=namespace,
            kind="Namespace",
            name=namespace,
            actor=actor,
            reason=text,
        )
    )
    store.finish(activity, ok=True)
    return resolve(settings, store, namespace)
