"""The write switch: off by default, on with a name and a reason, off again by itself."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.identity import Actor
from app.main import app
from app.models.actions import BlockedReason
from app.services import inventory as inventory_service
from app.services import metrics, writes
from app.services.actions import ActionBlocked
from app.store.activity import SwitchRecord
from app.store.state import FileActivityLog
from tests.fakes import FakeClients, mount_app

NS = "test-ns"
ACTOR = Actor(user="tester", source="local")
RETRIEVER = "arangodb-graphrag-retriever-icnn5"


def _on(at: datetime) -> SwitchRecord:
    return SwitchRecord(enabled=True, at=at.isoformat(), actor="tester", reason="demo prep")


def test_writes_are_off_until_someone_turns_them_on() -> None:
    state = writes.state_from(Settings(), None)
    assert state.read_only is True
    assert state.source == "default"
    assert state.locked is False


def test_the_deployment_setting_wins_and_locks_the_switch() -> None:
    now = datetime.now(UTC)
    assert writes.state_from(Settings(read_only=True), _on(now)).read_only is True
    assert writes.state_from(Settings(read_only=False), None).read_only is False
    assert writes.state_from(Settings(read_only=True), None).locked is True


def test_writes_turn_themselves_off(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(writes_auto_off_hours=8)
    turned_on = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
    early = writes.state_from(settings, _on(turned_on), now=turned_on + timedelta(hours=7))
    assert early.read_only is False
    assert early.changed_by == "tester"
    late = writes.state_from(settings, _on(turned_on), now=turned_on + timedelta(hours=8))
    assert late.read_only is True
    assert late.expires_at == (turned_on + timedelta(hours=8)).isoformat()
    never = writes.state_from(
        Settings(writes_auto_off_hours=0), _on(turned_on), now=turned_on + timedelta(days=30)
    )
    assert never.read_only is False


def test_switching_needs_a_name_and_a_reason(tmp_path: Path) -> None:
    store = FileActivityLog(tmp_path / "log.json")
    with pytest.raises(ActionBlocked) as no_reason:
        writes.set_switch(Settings(), store, NS, ACTOR, True, " ")
    assert no_reason.value.reason is BlockedReason.REASON_REQUIRED
    with pytest.raises(ActionBlocked) as nobody:
        writes.set_switch(Settings(), store, NS, None, True, "demo prep")
    assert nobody.value.reason is BlockedReason.UNAUTHENTICATED
    assert store.last_switch(NS) is None


def test_the_switch_is_refused_when_the_deployment_decides(tmp_path: Path) -> None:
    store = FileActivityLog(tmp_path / "log.json")
    with pytest.raises(ActionBlocked) as locked:
        writes.set_switch(Settings(read_only=True), store, NS, ACTOR, True, "demo prep")
    assert locked.value.reason is BlockedReason.LOCKED


def test_turning_writes_on_is_recorded_like_an_action(tmp_path: Path) -> None:
    store = FileActivityLog(tmp_path / "log.json")
    state = writes.set_switch(Settings(), store, NS, ACTOR, True, "demo prep")
    assert state.read_only is False
    assert state.changed_by == "tester"
    record = store.history(NS)[0]
    assert (record.action, record.actor, record.reason) == ("writes_on", "tester", "demo prep")

    off = writes.set_switch(Settings(), store, NS, ACTOR, False, "done")
    assert off.read_only is True


@pytest.fixture
def client() -> Any:
    inventory_service.invalidate()
    metrics.invalidate()
    mount_app(FakeClients(), settings=Settings(dev_user="tester"))
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        inventory_service.invalidate()
        metrics.invalidate()


def test_actions_follow_the_switch_over_http(client: Any) -> None:
    body = {"kind": "Deployment", "name": RETRIEVER, "dry_run": True}

    assert client.get("/api/v1/cluster/info").json()["safety"]["read_only"] is True
    assert client.post("/api/v1/actions/restart", json=body).status_code == 403

    no_reason = client.post("/api/v1/writes", json={"enabled": True})
    assert no_reason.status_code == 422

    on = client.post("/api/v1/writes", json={"enabled": True, "reason": "demo prep"})
    assert on.status_code == 200, on.text
    assert on.json()["read_only"] is False
    info = client.get("/api/v1/cluster/info").json()
    assert info["safety"]["read_only"] is False
    assert info["writes"]["changed_by"] == "local:tester"
    assert client.post("/api/v1/actions/restart", json=body).status_code == 200

    history = client.get("/api/v1/actions/history").json()
    assert history[0]["action"] == "writes_on"
    assert history[0]["reason"] == "demo prep"

    client.post("/api/v1/writes", json={"enabled": False, "reason": "done"})
    assert client.post("/api/v1/actions/restart", json=body).status_code == 403
