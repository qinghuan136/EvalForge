import { apiRequest } from '../../lib/api'

export type Dataset = {
  dataset_id: number
  name: string
  description: string | null
  latest_version_id: number | null
}

export type Page<T> = { items: T[]; page: number; pagesize: number; total: number }
export type JsonObject = Record<string, unknown>
export type Example = { example_id: number; input: JsonObject; output: JsonObject; metadata: JsonObject }
export type ExampleInput = Pick<Example, 'input' | 'output'> & { metadata?: JsonObject }
export type DatasetVersion = { dataset_version_id: number; created_at: string; description: string | null }
export type DatasetInput = Pick<Dataset, 'name' | 'description'>
type AppendResult = { dataset_id: number; dataset_version_id: number; example_ids: number[] }
type RevisionResult = { dataset_id: number; dataset_version_id: number; example_id: number }

export function getDatasets(page: number, signal: AbortSignal) {
  return apiRequest<Page<Dataset>>(`/datasets?page=${page}&pagesize=20`, { signal })
}

export function getDataset(id: number, signal: AbortSignal) {
  return apiRequest<Dataset>(`/datasets/${id}`, { signal })
}

export function getExamples(id: number, page: number, signal: AbortSignal, versionId?: number) {
  return apiRequest<Page<Example> & { dataset_version_id: number | null }>(
    `/datasets/${id}/examples?page=${page}&pagesize=10${versionId ? `&version_id=${versionId}` : ''}`, { signal },
  )
}

export function getDatasetVersions(id: number, page: number, signal: AbortSignal) {
  return apiRequest<Page<DatasetVersion>>(`/datasets/${id}/versions?page=${page}&pagesize=10`, { signal })
}

export function createDataset(json: DatasetInput) {
  return apiRequest<Dataset>('/datasets', { method: 'POST', json })
}

export function updateDataset(id: number, json: Partial<DatasetInput>) {
  return apiRequest<Dataset>(`/datasets/${id}`, { method: 'PATCH', json })
}

export function appendExamples(id: number, examples: ExampleInput[]) {
  return apiRequest<AppendResult>(`/datasets/${id}/examples`, { method: 'POST', json: { examples } })
}

export function updateExample(id: number, exampleId: number, json: Partial<ExampleInput>) {
  return apiRequest<RevisionResult>(`/datasets/${id}/examples/${exampleId}`, { method: 'PATCH', json })
}

export function removeExample(id: number, exampleId: number) {
  return apiRequest<RevisionResult>(`/datasets/${id}/examples/${exampleId}`, { method: 'DELETE' })
}

export function appendFromJob(id: number, json: { experiment_id: number; job_id: string } & Partial<Pick<ExampleInput, 'input' | 'output'>>) {
  return apiRequest<AppendResult>(`/datasets/${id}/examples/from-job`, { method: 'POST', json })
}

export function importDataset(body: FormData) {
  return apiRequest<{ dataset_id: number; dataset_version_id: number; example_count: number }>(
    '/datasets/import', { method: 'POST', body },
  )
}
