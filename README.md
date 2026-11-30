# Arango Resource Manager

See and safely manage what is running inside an ArangoDB Platform Kubernetes
namespace — what the services are, how long they have been up, what they are
really consuming against what they reserved, and how to scale them down without
breaking the database.

## Why

A Platform namespace accumulates a lot of workloads, and nothing short of
`kubectl` will tell you what is in there. A recorded Platform namespace measured
during design showed the problem plainly:

| | |
|---|---|
| Pods | 59 across ~14 service groups |
| CPU reserved | 46.25 cores |
| CPU actually used | ~0.5 cores — about **1% efficiency** |
| Worst offender | one worker deployment at 25 replicas using ~3m CPU each |
| Containers with no limits | 15 — each able to consume a whole node |

This tool surfaces that, ranks what is reclaimable, and gives you the controls
to act on it.

## Quick start

```bash
make install

cp backend/.env.example backend/.env    # set ARM_KUBE_CONTEXT and ARM_NAMESPACE
make backend                            # http://localhost:8000/docs
make frontend                           # http://localhost:5173
```

`make check` runs ruff, mypy, pytest, the frontend typecheck and the frontend
tests. The default suite runs entirely against recorded fixtures, so it needs
no cluster. HTTP integration tests walk the routes each page actually calls,
including kill/stop/restore through a recording fake client.

To exercise a real cluster, create a throwaway Deployment (never the database)
with `ARM_LIVE_TESTS=1 ARM_READ_ONLY=false` and run
`cd backend && uv run pytest -m live`.

## Layout

| Path | |
|---|---|
| `backend/` | FastAPI + the Kubernetes client, managed with uv |
| `backend/scripts/probe_cluster.py` | read-only probe; `--dump` records test fixtures |
| `frontend/` | Vite + React + Tailwind, avocado palette |

## Safety

Writes start off. Anyone signed in can turn them on in Settings, with a
reason; that is recorded in the activity log like any action, and writes turn
themselves off again after `ARM_WRITES_AUTO_OFF_HOURS` (8 by default, 0 for
never). Setting `ARM_READ_ONLY` where the app is deployed overrides the switch:
`true` locks writes off, `false` keeps them on. Two further gates cover guarded
platform workloads and the database itself.

Workloads owned by the ArangoDB operator are **protected**. The API refuses core
Kubernetes mutations against them no matter how it is configured, because the
operator would simply reconcile them back — and scaling the database that way
risks the cluster. The Database page edits the `ArangoDeployment` spec instead,
which is the correct path, and it still refuses to touch the agents: agency
quorum means changing the agent count after creation is unsupported.

"Stopping" a service means scaling it to 0 replicas and remembering the previous
count so it can be restored. **Killing** a service does the same, then
force-deletes the current pods so they die immediately instead of waiting out a
graceful shutdown. Deleting a pod is offered too, but it does not stop
anything — the ReplicaSet replaces it within a second, and the UI says so at the
point of decision. Kubernetes cannot stop one container on its own; a container
kill deletes the pod.

## Actions

Each action is planned before it runs:

| | |
|---|---|
| **Scale** | set the replica count |
| **Stop** | scale to 0, recording the previous count first so it can be restored |
| **Kill** | scale to 0 and force-delete the current pods, so the service dies now |
| **Restart** | a rolling replacement, via the pod template annotation |
| **Delete pod** | force-delete one replica — which stops nothing, and the UI says so |

Confirming anything that takes a service to zero requires typing the workload
name. Before any dialog appears, the action runs as a **server-side dry run**:
the real patch with `dryRun=All`, so the API server validates and authorises it
without persisting. An RBAC gap or an admission rejection surfaces before you
are asked to confirm, not after.

The database is resized from its own page, which edits the `ArangoDeployment`
spec. Coordinators and gateways scale freely; shrinking dbservers warns that
the operator must drain shards first; **agents are never scalable** — the
agency is a RAFT quorum and changing its size after creation risks the cluster.

## Deploying to the Arango Platform (BYOC)

The app runs as a Container Manager app inside the namespace it manages, so the
whole team reaches it at one URL behind their Platform login, and it reads the
cluster through the pod's own service account.

1. **Publish.** A push to `main` runs CI, and once tests pass it publishes
   `ghcr.io/arango-solutions-org/arango-resource-manager` (`latest`, `sha-…`).
   The first time, an org owner must make the package public, or the pull fails.
2. **Deploy.** In the Container Manager, add an app with that image reference
   exactly (no `https://`), global scope. It listens on `8000`. Set no env vars:
   writes start off and are turned on from the app's Settings page.
3. **Grant reads.** The service account the Container Manager creates can only
   read services and configmaps. Bind it a Role that can read pods, workloads,
   events, pod metrics and `arangodeployments`, or the pages load empty.
   `GET api/v1/cluster/info` lists exactly which checks pass.
4. **Ship updates** by merging to `main`, waiting for CI, then stopping and
   redeploying the instance.

The platform mounts the app at `/_service/uds/_global/<name>/` and strips that
prefix, so every URL the UI builds is relative (Vite `base: './'`, hash routing,
API calls from the page's own path). To try the image locally behind a prefix:

```bash
docker build -t arango-resource-manager .
docker run --rm -p 8000:8000 -v ~/.kube:/kube:ro \
  -e ARM_KUBECONFIG=/kube/config -e ARM_KUBE_CONTEXT=<context> arango-resource-manager
```

## Activity log

Every change made through the app is recorded with who made it and why, before
the change is made. No record, no change: if the log cannot be written, the
action is refused. Executing an action needs a reason (the dialog asks for
one); dry runs need none and are not recorded.

On the platform, the user comes from the platform login, verified by the
integration sidecar, and the log is written to ArangoDB (database
`resource_manager`, created on first use) as that user, with their own token.
Locally, actions are attributed to `local:<ARM_DEV_USER or OS user>` and the log
is a JSON file, unless `ARM_ARANGO_URL` points at an ArangoDB.

The log is a [W3C PROV](https://www.w3.org/TR/prov-o/) graph named `provenance`:

| Collection | PROV | Holds |
|---|---|---|
| `agents` | Agent | a person who acted |
| `activities` | Activity | one scale, stop, restore, restart, kill or delete, with its reason |
| `workloadStates` | Entity | a workload's replica count at one moment |
| `workloads` | | the workload those states describe |
| `wasAssociatedWith` | activity to agent | who did it |
| `used` / `wasGeneratedBy` | activity to state / state to activity | the state it started from and the one it produced |
| `wasDerivedFrom` | state to state | lineage; `drift: true` when the cluster changed outside the app |
| `specializationOf` | state to workload | which workload a state belongs to |

Restoring a stopped workload walks one step back along `wasDerivedFrom`, so the
replica count survives redeploys. A workload's history:

```aql
LET latest = FIRST(FOR s IN workloadStates FILTER s.workload == @w SORT s.at DESC LIMIT 1 RETURN s)
FOR state IN 0..50 OUTBOUND latest wasDerivedFrom
  LET act = FIRST(FOR a IN 1 OUTBOUND state wasGeneratedBy RETURN a)
  LET who = FIRST(FOR g IN 1 OUTBOUND act wasAssociatedWith RETURN g.name)
  RETURN { replicas: state.replicas, action: act.action, who, why: act.reason, at: state.at }
```

The PROV tests run against a real ArangoDB (`tests/test_arango_log.py`); CI
starts one, and locally they are skipped unless `ARM_TEST_ARANGO_URL` is set.

## License

Apache License 2.0. See [LICENSE](LICENSE).
