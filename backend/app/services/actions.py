"""Mutating actions, and the gates every one of them passes through.

Two-phase throughout: a plan is computed first and returned with the result,
even on a real run, so what happened is always described in the same terms the
user confirmed.

Three gates. All three refuse, and all are enforced here rather than in the
UI - a disabled button is a courtesy, this is the control, and it holds
against a hand-rolled curl.

  protection == PROTECTED - operator-owned. Refused regardless of any config.
  protection == GUARDED   - needs ARM_ALLOW_GUARDED_ACTIONS.
  ARM_READ_ONLY           - the master switch, refuses everything.

The protection gates run while planning and the read-only switch runs at
execution, so a protected workload on a read-only instance reports "protected"
rather than "read-only". That is deliberate: protection is a permanent fact
about the workload with a real remediation attached, while read-only is a
setting someone can change, and the permanent reason is the more useful
answer. Planning is pure and touches nothing, so nothing escapes by running
first.

The dry run is not a simulation. It issues the real patch with dryRun=All, so
the API server validates and authorises it without persisting - which surfaces
an RBAC gap or an admission webhook rejection *before* the user is asked to
type a workload name to confirm.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import structlog
from kubernetes.client.exceptions import ApiException

from app.config import Settings
from app.identity import Actor
from app.k8s.client import KubeClients
from app.models.actions import (
    ActionPlan,
    ActionResult,
    ActionType,
    BlockedReason,
    TerminatingPod,
    WorkloadTarget,
)
from app.models.common import ProtectionLevel, Resources
from app.models.inventory import InventorySnapshot, PodSummary, ServiceGroup, WorkloadSummary
from app.services import inventory as inventory_service
from app.services.quantities import add_optional
from app.store.activity import ActivityLog, ActivityLogError, ActivityStart, Change

log = structlog.get_logger(__name__)

_TIMEOUT = 30
MIN_REASON_LENGTH = 3


class ActionBlocked(Exception):
    """An action refused by a gate. Carries what to tell the user instead."""

    def __init__(self, reason: BlockedReason, detail: str, remediation: str | None = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.remediation = remediation


# --------------------------------------------------------------------------
# Gates
# --------------------------------------------------------------------------


def check_read_only(settings: Settings) -> None:
    # Anything but an explicit False is read-only, so settings that never went
    # through the write switch (`app.services.writes`) fail safe.
    if settings.read_only is not False:
        raise ActionBlocked(
            BlockedReason.READ_ONLY,
            "Writes are off.",
            "Turn writes on in Settings. It is recorded with your name and reason.",
        )


def _check_protection(workload: WorkloadSummary, settings: Settings) -> None:
    level = workload.protection.level
    if level is ProtectionLevel.PROTECTED:
        raise ActionBlocked(
            BlockedReason.PROTECTED,
            workload.protection.reason or "This workload is managed by an operator.",
            workload.protection.remediation,
        )
    if level is ProtectionLevel.GUARDED and not settings.allow_guarded_actions:
        raise ActionBlocked(
            BlockedReason.GUARDED,
            workload.protection.reason or "This is platform infrastructure.",
            workload.protection.remediation or "Set ARM_ALLOW_GUARDED_ACTIONS=true to act on it.",
        )


# --------------------------------------------------------------------------
# Lookups
# --------------------------------------------------------------------------


def find_workload(snapshot: InventorySnapshot, kind: str, name: str) -> WorkloadSummary:
    workload = next((w for w in snapshot.workloads if w.kind == kind and w.name == name), None)
    if workload is None:
        raise ActionBlocked(BlockedReason.NOT_FOUND, f"No {kind} named {name!r}.")
    return workload


def find_service(snapshot: InventorySnapshot, name: str) -> ServiceGroup:
    service = next((s for s in snapshot.services if s.name == name), None)
    if service is None:
        raise ActionBlocked(BlockedReason.NOT_FOUND, f"No service named {name!r}.")
    return service


def _pods_of(snapshot: InventorySnapshot, workload: WorkloadSummary) -> list[PodSummary]:
    return [
        pod
        for pod in snapshot.pods
        if pod.workload
        and pod.workload.kind == workload.kind
        and pod.workload.name == workload.name
    ]


def _freed_by(pods: list[PodSummary]) -> Resources:
    """Reservations released when these pods go away."""
    cpu: float | None = None
    memory: float | None = None
    for pod in pods:
        cpu = add_optional(cpu, pod.resources.requests.cpu_cores)
        memory = add_optional(
            memory,
            None
            if pod.resources.requests.memory_bytes is None
            else float(pod.resources.requests.memory_bytes),
        )
    return Resources(cpu_cores=cpu, memory_bytes=None if memory is None else int(memory))


def _victims(pods: list[PodSummary], current: int, target: int) -> list[PodSummary]:
    """Which pods a scale-down would terminate.

    Kubernetes picks by its own ordering, so this is indicative. Youngest first
    matches the common case and, more importantly, shows the user the shape of
    what they are about to lose rather than a bare count.
    """
    if target >= current:
        return []
    ordered = sorted(pods, key=lambda pod: pod.age_seconds or 0)
    return ordered[: current - target]


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def plan_scale(
    snapshot: InventorySnapshot,
    settings: Settings,
    kind: str,
    name: str,
    replicas: int,
    action: ActionType = ActionType.SCALE,
) -> ActionPlan:
    workload = find_workload(snapshot, kind, name)
    _check_protection(workload, settings)

    pods = _pods_of(snapshot, workload)
    current = workload.desired_replicas
    terminating = _victims(pods, current, replicas)

    return ActionPlan(
        action=action,
        kind=kind,
        name=name,
        namespace=snapshot.namespace,
        current_replicas=current,
        target_replicas=replicas,
        pods_terminating=[
            TerminatingPod(name=pod.name, age_seconds=pod.age_seconds) for pod in terminating
        ],
        frees=_freed_by(terminating),
        restore_to=current if replicas == 0 and current > 0 else None,
        protection=workload.protection,
        # Taking a service to zero makes it start refusing requests. Anything
        # less is reversible in a way the user can see immediately.
        requires_typed_confirmation=replicas == 0 and current > 0,
        warning=(
            "This service will stop serving requests until it is restored."
            if replicas == 0 and current > 0
            else None
        ),
        force=False,
        targets=[],
    )


def plan_restore(
    snapshot: InventorySnapshot, settings: Settings, store: ActivityLog, kind: str, name: str
) -> ActionPlan:
    workload = find_workload(snapshot, kind, name)
    _check_protection(workload, settings)

    try:
        record = store.restore_point(snapshot.namespace, kind, name)
    except ActivityLogError as exc:
        raise ActionBlocked(BlockedReason.LOG_UNAVAILABLE, str(exc)) from exc
    if record is not None:
        target = record.previous_replicas
        warning = None
    else:
        # Never invent a replica count. If this tool did not stop it, it does
        # not know what "before" was, and says so.
        target = 1
        warning = (
            "This tool has no record of stopping this workload, so it does not "
            "know the previous replica count. Restoring will set it to 1."
        )

    return ActionPlan(
        action=ActionType.RESTORE,
        kind=kind,
        name=name,
        namespace=snapshot.namespace,
        current_replicas=workload.desired_replicas,
        target_replicas=target,
        restore_to=target,
        protection=workload.protection,
        warning=warning,
        force=False,
        targets=[],
    )


def plan_restart(
    snapshot: InventorySnapshot, settings: Settings, kind: str, name: str
) -> ActionPlan:
    workload = find_workload(snapshot, kind, name)
    _check_protection(workload, settings)
    pods = _pods_of(snapshot, workload)

    return ActionPlan(
        action=ActionType.RESTART,
        kind=kind,
        name=name,
        namespace=snapshot.namespace,
        current_replicas=workload.desired_replicas,
        target_replicas=workload.desired_replicas,
        pods_terminating=[
            TerminatingPod(name=pod.name, age_seconds=pod.age_seconds) for pod in pods
        ],
        protection=workload.protection,
        warning="Pods are replaced gradually; the rollout strategy decides how many at a time.",
        force=False,
        targets=[],
    )


def _check_pod_protection(pod: PodSummary, settings: Settings) -> None:
    if pod.protection.level is ProtectionLevel.PROTECTED:
        raise ActionBlocked(
            BlockedReason.PROTECTED,
            pod.protection.reason or "This pod is managed by an operator.",
            pod.protection.remediation,
        )
    if pod.protection.level is ProtectionLevel.GUARDED and not settings.allow_guarded_actions:
        raise ActionBlocked(
            BlockedReason.GUARDED,
            pod.protection.reason or "This pod belongs to platform infrastructure.",
            "Set ARM_ALLOW_GUARDED_ACTIONS=true to act on it.",
        )


def plan_delete_pod(
    snapshot: InventorySnapshot,
    settings: Settings,
    pod_name: str,
    force: bool = False,
    container: str | None = None,
) -> ActionPlan:
    pod = next((p for p in snapshot.pods if p.name == pod_name), None)
    if pod is None:
        raise ActionBlocked(BlockedReason.NOT_FOUND, f"No pod named {pod_name!r}.")
    if container and container not in pod.containers:
        raise ActionBlocked(
            BlockedReason.NOT_FOUND,
            f"Pod {pod_name!r} has no container named {container!r}.",
        )

    _check_pod_protection(pod, settings)

    parent = None
    if pod.workload:
        parent = next(
            (
                workload
                for workload in snapshot.workloads
                if workload.kind == pod.workload.kind and workload.name == pod.workload.name
            ),
            None,
        )
    scaled_to_zero = parent is not None and parent.desired_replicas == 0
    how = "force-deleted immediately (no graceful shutdown)" if force else "deleted"
    if scaled_to_zero and pod.workload:
        warning = (
            f"This {how}. {pod.workload.kind} {pod.workload.name} is already at "
            "0 replicas, so the pod will not be replaced."
        )
    elif pod.workload:
        warning = (
            f"This {how}. It frees nothing. {pod.workload.kind} "
            f"{pod.workload.name} will replace this pod within seconds. "
            "To actually stop the service, kill it instead."
        )
    else:
        warning = f"This pod is {how}, and it has no controller, so it will not come back."
    if container:
        warning = (
            f"Kubernetes cannot stop container {container!r} on its own: "
            f"the whole pod is what gets deleted. {warning}"
        )

    return ActionPlan(
        action=ActionType.DELETE_POD,
        kind="Pod",
        name=pod_name,
        namespace=snapshot.namespace,
        pods_terminating=[TerminatingPod(name=pod.name, age_seconds=pod.age_seconds)],
        # A replacement would occupy the reservation again. At zero it will not.
        frees=_freed_by([pod]) if (not pod.workload or scaled_to_zero) else Resources(),
        protection=pod.protection,
        warning=warning,
        force=force,
        targets=[],
    )


def plan_kill(snapshot: InventorySnapshot, settings: Settings, kind: str, name: str) -> ActionPlan:
    """Scale to 0 and force-delete the current pods, so the service dies now."""
    workload = find_workload(snapshot, kind, name)
    _check_protection(workload, settings)
    pods = _pods_of(snapshot, workload)

    if workload.desired_replicas == 0 and not pods:
        raise ActionBlocked(
            BlockedReason.INVALID,
            "Nothing to kill: already at 0 replicas and no pods remain.",
        )

    running = workload.desired_replicas > 0
    return ActionPlan(
        action=ActionType.KILL,
        kind=kind,
        name=name,
        namespace=snapshot.namespace,
        current_replicas=workload.desired_replicas,
        target_replicas=0,
        pods_terminating=[
            TerminatingPod(name=pod.name, age_seconds=pod.age_seconds) for pod in pods
        ],
        frees=_freed_by(pods),
        restore_to=workload.desired_replicas if running else None,
        protection=workload.protection,
        requires_typed_confirmation=running,
        warning=(
            "Pods are force-deleted immediately, with no graceful shutdown. "
            "The service will stop serving requests until it is restored."
            if running
            else (
                "These leftover pods are force-deleted immediately. The replica count is already 0."
            )
        ),
        force=True,
        targets=[WorkloadTarget(kind=kind, name=name, current_replicas=workload.desired_replicas)],
    )


def plan_kill_service(snapshot: InventorySnapshot, settings: Settings, name: str) -> ActionPlan:
    """Kill every actionable workload under a service group."""
    service = find_service(snapshot, name)
    members = [w for w in snapshot.workloads if w.service == name]
    if not members:
        raise ActionBlocked(BlockedReason.NOT_FOUND, f"No workloads under {name!r}.")

    skipped: list[str] = []
    targets: list[WorkloadSummary] = []
    for workload in members:
        level = workload.protection.level
        if level is ProtectionLevel.PROTECTED:
            skipped.append(workload.name)
            continue
        if level is ProtectionLevel.GUARDED and not settings.allow_guarded_actions:
            skipped.append(workload.name)
            continue
        if workload.desired_replicas == 0 and not _pods_of(snapshot, workload):
            continue
        targets.append(workload)

    if not targets:
        if skipped:
            raise ActionBlocked(
                BlockedReason.PROTECTED,
                f"Every workload under {name!r} is operator-managed or guarded.",
                service.protection.remediation,
            )
        raise ActionBlocked(
            BlockedReason.INVALID,
            f"Nothing to kill under {name!r}: already stopped and no pods remain.",
        )

    pods = [pod for workload in targets for pod in _pods_of(snapshot, workload)]
    current = sum(w.desired_replicas for w in targets)
    warning = (
        f"Pods are force-deleted immediately, with no graceful shutdown. "
        f"{len(targets)} workload(s) will scale to 0 and can be restored."
    )
    if skipped:
        warning += f" Left alone: {', '.join(skipped)}."

    return ActionPlan(
        action=ActionType.KILL_SERVICE,
        kind=service.source,
        name=name,
        namespace=snapshot.namespace,
        current_replicas=current,
        target_replicas=0,
        pods_terminating=[
            TerminatingPod(name=pod.name, age_seconds=pod.age_seconds) for pod in pods
        ],
        frees=_freed_by(pods),
        protection=service.protection,
        requires_typed_confirmation=current > 0,
        warning=warning,
        force=True,
        targets=[
            WorkloadTarget(kind=w.kind, name=w.name, current_replicas=w.desired_replicas)
            for w in targets
        ],
    )


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------


def _scale(clients: KubeClients, kind: str, name: str, replicas: int, dry_run: bool) -> None:
    body = {"spec": {"replicas": replicas}}
    kwargs: dict[str, Any] = {"_request_timeout": _TIMEOUT}
    if dry_run:
        kwargs["dry_run"] = "All"

    if kind == "StatefulSet":
        clients.apps.patch_namespaced_stateful_set_scale(name, clients.namespace, body, **kwargs)
    else:
        clients.apps.patch_namespaced_deployment_scale(name, clients.namespace, body, **kwargs)


def _restart(clients: KubeClients, kind: str, name: str, dry_run: bool) -> None:
    # Identical to `kubectl rollout restart`: touching the pod template
    # annotation makes the controller roll new pods.
    body = {
        "spec": {
            "template": {
                "metadata": {
                    "annotations": {
                        "kubectl.kubernetes.io/restartedAt": datetime.now(UTC).isoformat()
                    }
                }
            }
        }
    }
    kwargs: dict[str, Any] = {"_request_timeout": _TIMEOUT}
    if dry_run:
        kwargs["dry_run"] = "All"

    if kind == "StatefulSet":
        clients.apps.patch_namespaced_stateful_set(name, clients.namespace, body, **kwargs)
    else:
        clients.apps.patch_namespaced_deployment(name, clients.namespace, body, **kwargs)


def _delete_pod(clients: KubeClients, name: str, dry_run: bool, force: bool = False) -> None:
    kwargs: dict[str, Any] = {
        "grace_period_seconds": 0 if force else 30,
        "_request_timeout": _TIMEOUT,
    }
    if dry_run:
        kwargs["dry_run"] = "All"
    clients.core.delete_namespaced_pod(name, clients.namespace, **kwargs)


def _kill_targets(clients: KubeClients, plan: ActionPlan, dry_run: bool) -> None:
    """Scale each target to 0, then force-delete the pods the user confirmed."""
    for target in plan.targets:
        if target.current_replicas > 0:
            _scale(clients, target.kind, target.name, 0, dry_run)
    for pod in plan.pods_terminating:
        _delete_pod(clients, pod.name, dry_run, force=True)


def changes_for(plan: ActionPlan) -> list[Change]:
    """What a plan changes, in the activity log's terms."""
    if plan.action in (ActionType.KILL, ActionType.KILL_SERVICE):
        return [Change(t.kind, t.name, t.current_replicas, 0) for t in plan.targets]
    if plan.action is ActionType.DELETE_POD:
        return [Change("Pod", plan.name)]
    if plan.action is ActionType.RESTART:
        return [Change(plan.kind, plan.name, plan.current_replicas, plan.current_replicas)]
    return [Change(plan.kind, plan.name, plan.current_replicas, plan.target_replicas)]


def check_attribution(actor: Actor | None, reason: str | None) -> str:
    """Every executed action needs a verified user and a reason. Returns the reason."""
    if actor is None:
        raise ActionBlocked(
            BlockedReason.UNAUTHENTICATED,
            "Your platform login could not be verified, so this action cannot be "
            "attributed to you.",
            "Sign in to the platform again and reload this page.",
        )
    text = (reason or "").strip()
    if len(text) < MIN_REASON_LENGTH:
        raise ActionBlocked(
            BlockedReason.REASON_REQUIRED,
            "Say why you are doing this. It is recorded with your name.",
        )
    return text


def begin_activity(
    store: ActivityLog, plan: ActionPlan, actor: Actor, reason: str, changes: list[Change]
) -> str:
    """Record the activity before anything changes. No record, no action."""
    try:
        return store.begin(
            ActivityStart(
                action=str(plan.action),
                namespace=plan.namespace,
                kind=plan.kind,
                name=plan.name,
                actor=actor,
                reason=reason,
                changes=changes,
            )
        )
    except ActivityLogError as exc:
        raise ActionBlocked(
            BlockedReason.LOG_UNAVAILABLE,
            f"Nothing was changed: the activity log could not record this. {exc}",
            "Try again. If it keeps failing, check the app's access to its ArangoDB database.",
        ) from exc


def finish_activity(store: ActivityLog, activity_id: str, ok: bool, detail: str | None) -> None:
    """Record the outcome. The change has already happened, so a failure here is
    logged rather than raised: the activity stays "started", which still counts
    as a way back."""
    try:
        store.finish(activity_id, ok, detail)
    except ActivityLogError as exc:
        log.warning("activity_log.finish_failed", activity=activity_id, error=str(exc))


def execute(
    clients: KubeClients,
    settings: Settings,
    store: ActivityLog,
    plan: ActionPlan,
    dry_run: bool,
    actor: Actor | None = None,
    reason: str | None = None,
) -> ActionResult:
    """Run a plan, or validate it against the API server without persisting."""
    check_read_only(settings)

    activity_id: str | None = None
    if not dry_run:
        text = check_attribution(actor, reason)
        assert actor is not None
        activity_id = begin_activity(store, plan, actor, text, changes_for(plan))

    try:
        if plan.action in (ActionType.SCALE, ActionType.STOP, ActionType.RESTORE):
            _scale(clients, plan.kind, plan.name, plan.target_replicas or 0, dry_run)

        elif plan.action is ActionType.RESTART:
            _restart(clients, plan.kind, plan.name, dry_run)

        elif plan.action is ActionType.DELETE_POD:
            _delete_pod(clients, plan.name, dry_run, force=plan.force)

        elif plan.action in (ActionType.KILL, ActionType.KILL_SERVICE):
            _kill_targets(clients, plan, dry_run)

    except ApiException as exc:
        detail = f"The API server rejected this: {exc.status} {exc.reason}."
        log.warning("action.rejected", action=plan.action, name=plan.name, status=exc.status)
        if activity_id is not None:
            finish_activity(store, activity_id, ok=False, detail=detail)
        raise ActionBlocked(BlockedReason.INVALID, detail) from exc

    if dry_run:
        plan.server_dry_run = "accepted"
        return ActionResult(executed=False, dry_run=True, plan=plan)

    assert activity_id is not None
    finish_activity(store, activity_id, ok=True, detail=None)
    # The next read must show the effect of what just happened, not a snapshot
    # from before it.
    inventory_service.invalidate()
    log.info("action.executed", action=plan.action, kind=plan.kind, name=plan.name)
    return ActionResult(executed=True, dry_run=False, plan=plan)
