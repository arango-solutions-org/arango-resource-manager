"""FastAPI dependencies."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.config import Settings, get_settings
from app.identity import Actor, resolve_actor
from app.k8s.client import Capabilities, KubeClients, get_clients, probe_capabilities
from app.services import writes
from app.services.writes import WriteState
from app.store.activity import ActivityLogError
from app.store.factory import activity_log

SettingsDep = Annotated[Settings, Depends(get_settings)]
ClientsDep = Annotated[KubeClients, Depends(get_clients)]
CapabilitiesDep = Annotated[Capabilities, Depends(probe_capabilities)]


def get_actor(request: Request, settings: SettingsDep) -> Actor | None:
    return resolve_actor(request, settings)


ActorDep = Annotated[Actor | None, Depends(get_actor)]


def get_write_state(settings: SettingsDep, actor: ActorDep, clients: ClientsDep) -> WriteState:
    """Whether writes are on, read as the signed-in user."""
    if settings.read_only is not None:
        return writes.resolve(settings, None, clients.namespace)
    try:
        store = activity_log(settings, actor)
    except ActivityLogError:
        return writes.resolve(settings, None, clients.namespace)
    return writes.resolve(settings, store, clients.namespace)


WriteStateDep = Annotated[WriteState, Depends(get_write_state)]


def get_effective_settings(settings: SettingsDep, state: WriteStateDep) -> Settings:
    """Settings with read_only resolved from the write switch. Every mutating
    route uses this, never the raw settings."""
    return writes.effective(settings, state)


EffectiveSettingsDep = Annotated[Settings, Depends(get_effective_settings)]
