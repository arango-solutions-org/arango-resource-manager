import axios from 'axios'
import { z, type ZodType } from 'zod'

import {
  actionRecordSchema,
  actionResultSchema,
  clusterInfoSchema,
  databaseStatusSchema,
  eventSchema,
  genAiProjectSchema,
  stoppedSchema,
  overviewSchema,
  resourceReportSchema,
  unboundedSchema,
  wasteSchema,
  serviceLogsSchema,
  workloadAboutSchema,
  podDetailSchema,
  podSchema,
  serviceDetailSchema,
  serviceSchema,
  workloadSchema,
  type ClusterInfo,
  type GenAiProject,
  type Pod,
  type PodDetail,
  type Overview,
  type ResourceReport,
  type Service,
  type ServiceDetail,
  type Unbounded,
  type Waste,
  type ServiceLogs,
  type WorkloadAbout,
  type Workload,
} from './schemas'

/**
 * The directory the page was served from, always ending in "/".
 *
 * On the Arango Platform the app lives under /_service/uds/<scope>/<name>/, and
 * the gateway strips that prefix before the request reaches us. An absolute
 * "/api/v1" would escape the mount and 404 at the gateway, so API calls are
 * built from the page's own path. Hash routing keeps that path fixed while the
 * user moves between pages. Locally it is just "/", which Vite proxies.
 */
export function mountBase(pathname: string): string {
  return pathname.slice(0, pathname.lastIndexOf('/') + 1) || '/'
}

export const http = axios.create({
  baseURL: `${mountBase(window.location.pathname)}api/v1`,
  timeout: 30_000,
})

// Input is `unknown` so T stays the *parsed* type. Otherwise `.default()`
// fields become `T | undefined` and ActionDialog cannot accept the result.
type ParsedSchema<T> = ZodType<T, z.ZodTypeDef, unknown>

async function get<T>(path: string, schema: ParsedSchema<T>, params?: object): Promise<T> {
  const { data } = await http.get(path, { params })
  return schema.parse(data)
}

/** Turn writes on or off. Recorded with the signed-in user and the reason. */
export async function setWrites(enabled: boolean, reason: string): Promise<void> {
  await http.post('/writes', { enabled, reason })
}

export function fetchClusterInfo(): Promise<ClusterInfo> {
  return get('/cluster/info', clusterInfoSchema)
}

export function fetchServices(): Promise<Service[]> {
  return get('/services', z.array(serviceSchema))
}

export function fetchService(name: string): Promise<ServiceDetail> {
  return get(`/services/${encodeURIComponent(name)}`, serviceDetailSchema)
}

export function fetchWorkloads(params?: { service?: string }): Promise<Workload[]> {
  return get('/workloads', z.array(workloadSchema), params)
}

export interface PodQuery {
  service?: string
  workload?: string
  phase?: string
  sort?: 'name' | 'uptime' | 'restarts' | 'cpu' | 'memory'
  order?: 'asc' | 'desc'
}

export function fetchPods(params?: PodQuery): Promise<Pod[]> {
  return get('/pods', z.array(podSchema), params)
}

export function fetchPod(name: string): Promise<PodDetail> {
  return get(`/pods/${encodeURIComponent(name)}`, podDetailSchema)
}

export function fetchGenAiProjects(): Promise<GenAiProject[]> {
  return get('/genai/projects', z.array(genAiProjectSchema))
}

export function fetchOverview(): Promise<Overview> {
  return get('/namespace/overview', overviewSchema)
}

export function fetchWaste(limit = 20): Promise<Waste[]> {
  return get('/resources/waste', z.array(wasteSchema), { limit })
}

export function fetchUnbounded(): Promise<Unbounded[]> {
  return get('/resources/unbounded', z.array(unboundedSchema))
}

export function fetchRollup(
  scope: 'namespace' | 'service' | 'workload',
): Promise<ResourceReport[]> {
  return get('/resources/rollup', z.array(resourceReportSchema), { scope })
}

export function fetchEvents(params?: { service?: string; involved?: string; limit?: number }) {
  return get('/events', z.array(eventSchema), params)
}

export interface LogQuery {
  container?: string
  tailLines?: number
  previous?: boolean
}

/** What each workload of a service is, and when it was last used. */
export function fetchServiceAbout(name: string): Promise<Record<string, WorkloadAbout>> {
  return get(
    `/services/${encodeURIComponent(name)}/about`,
    z.record(z.string(), workloadAboutSchema),
  )
}

export interface ServiceLogQuery {
  workload?: string
  container?: string
  tailLines?: number
  /** Only lines newer than this. How the viewer follows. */
  sinceSeconds?: number
}

/** Every container of a service, merged into one timeline. */
export function fetchServiceLogs(name: string, query: ServiceLogQuery = {}): Promise<ServiceLogs> {
  return get(`/services/${encodeURIComponent(name)}/logs`, serviceLogsSchema, {
    workload: query.workload,
    container: query.container,
    tail_lines: query.tailLines ?? 200,
    since_seconds: query.sinceSeconds,
  })
}

/** Logs are plain text, so they bypass the zod boundary the JSON routes use. */
export async function fetchPodLogs(name: string, query: LogQuery = {}): Promise<string> {
  const { data } = await http.get(`/pods/${encodeURIComponent(name)}/logs`, {
    params: {
      container: query.container,
      tail_lines: query.tailLines ?? 200,
      previous: query.previous ?? false,
    },
    responseType: 'text',
    transformResponse: (value) => value,
  })
  return String(data)
}

// -- actions ---------------------------------------------------------------

/**
 * A refusal is a normal outcome here, not an exception: the backend returns a
 * structured reason and a remediation with a 4xx status. Unwrapping it means
 * the UI can explain why rather than showing "request failed".
 */
async function post<T>(path: string, body: unknown, schema: ParsedSchema<T>): Promise<T> {
  try {
    const { data } = await http.post(path, body)
    return schema.parse(data)
  } catch (error) {
    const payload = axiosResponseData(error)
    const parsed = schema.safeParse(payload)
    if (parsed.success) return parsed.data
    throw new Error(apiErrorMessage(error))
  }
}

function axiosResponseData(error: unknown): unknown {
  return (error as { response?: { data?: unknown } })?.response?.data
}

/**
 * Prefer the API's own explanation (FastAPI `detail`, or a blocked action's
 * `detail`) over Axios's "Request failed with status code 404".
 */
export function apiErrorMessage(error: unknown): string {
  const payload = axiosResponseData(error)
  if (typeof payload === 'string' && payload.trim()) return payload.trim()
  if (payload && typeof payload === 'object') {
    const detail = (payload as { detail?: unknown }).detail
    if (typeof detail === 'string' && detail.trim()) return detail.trim()
  }
  return error instanceof Error ? error.message : String(error)
}

export interface ScaleArgs {
  kind: string
  name: string
  replicas: number
  dryRun: boolean
  reason?: string
}

export function scaleWorkload({ kind, name, replicas, dryRun, reason }: ScaleArgs) {
  return post(
    '/actions/scale',
    { kind, name, replicas, dry_run: dryRun, reason },
    actionResultSchema,
  )
}

export function stopWorkload(kind: string, name: string, dryRun: boolean, reason?: string) {
  return post('/actions/stop', { kind, name, dry_run: dryRun, reason }, actionResultSchema)
}

export function restoreWorkload(kind: string, name: string, dryRun: boolean, reason?: string) {
  return post('/actions/restore', { kind, name, dry_run: dryRun, reason }, actionResultSchema)
}

export function restartWorkload(kind: string, name: string, dryRun: boolean, reason?: string) {
  return post('/actions/restart', { kind, name, dry_run: dryRun, reason }, actionResultSchema)
}

export interface DeletePodArgs {
  force?: boolean
  container?: string
  reason?: string
}

export function deletePod(name: string, dryRun: boolean, args: DeletePodArgs = {}) {
  return post(
    `/actions/pods/${encodeURIComponent(name)}/delete`,
    { dry_run: dryRun, force: args.force ?? true, container: args.container, reason: args.reason },
    actionResultSchema,
  )
}

export function killWorkload(kind: string, name: string, dryRun: boolean, reason?: string) {
  return post('/actions/kill', { kind, name, dry_run: dryRun, reason }, actionResultSchema)
}

export function killService(name: string, dryRun: boolean, reason?: string) {
  return post(
    `/actions/services/${encodeURIComponent(name)}/kill`,
    { dry_run: dryRun, reason },
    actionResultSchema,
  )
}

export function fetchStopped() {
  return get('/actions/stopped', stoppedSchema)
}

export function fetchHistory(limit = 100) {
  return get('/actions/history', z.array(actionRecordSchema), { limit })
}

export function fetchDatabase() {
  return get('/database', databaseStatusSchema)
}

export function scaleDatabase(tier: string, count: number, dryRun: boolean, reason?: string) {
  return post('/database/scale', { tier, count, dry_run: dryRun, reason }, actionResultSchema)
}

export const actorSchema = z.object({ user: z.string().nullable(), source: z.string().nullable() })
export type ActorInfo = z.infer<typeof actorSchema>

export function fetchActor(): Promise<ActorInfo> {
  return get('/actions/actor', actorSchema)
}
