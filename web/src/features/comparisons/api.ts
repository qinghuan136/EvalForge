import { apiRequest } from '../../lib/api'
import type { Page } from '../datasets/api'
import type { Experiment, JobDetail } from '../experiments/api'

export const comparisonPath = '/compare'
const apiPath = '/experiment-runs/compare'

export type RunPair = { baseline: number; candidate: number }
export type SampleKey = { example_id: number; repetition_number: number }
export type Alignment = 'matched' | 'revision_changed' | 'revision_unknown' | 'baseline_only' | 'candidate_only'
export type Coverage = Record<Alignment, number>
export type MetricReason = 'baseline_missing' | 'candidate_missing' | 'different_evaluator' | 'different_configuration'
export type PairedValues = {
  baseline_value: number | null; candidate_value: number | null; delta: number | null; valid_pairs: number
}
export type ComparisonMetric = PairedValues & {
  metric_key: string; reason: MetricReason | null
  value_kind: 'pass_rate' | 'mean_score' | null; optimization_direction: 'MAXIMIZE' | 'MINIMIZE' | null
  missing_pairs: number; error_pairs: number
  improved_pairs: number | null; regressed_pairs: number | null; unchanged_pairs: number | null
}
export type ComparisonSummary = {
  baseline: Experiment; candidate: Experiment; examples: Coverage; executions: Coverage
  succeeded_pairs: number; duration_ms: PairedValues; metrics: ComparisonMetric[]
}

export const coverageFilters = {
  revision_changed: '样本修订不同', revision_unknown: '样本修订未知',
  baseline_only: '仅基线', candidate_only: '仅对比', execution_error: '执行异常',
} as const
export const scoreFilters = {
  improved: '改善', regressed: '退步', unchanged: '持平', score_changed: '分数变化',
  evaluation_error: '评分错误', missing_score: '缺少分数', incomparable: '评分口径不同',
} as const
export const changeFilters = { all: '全部样本', ...scoreFilters, ...coverageFilters } as const
export type SampleFilter = keyof typeof changeFilters
export type SampleChange = Exclude<SampleFilter, 'all'> | 'matched'
export type SamplePreview = {
  revision_id: number | null; input_preview: string | null; status: string; duration_ms: number | null
  evaluation: { status: 'scored' | 'missing' | 'error'; score: number | null; label: string | null } | null
}
export type ComparisonSample = SampleKey & {
  alignment: Alignment; change: SampleChange; baseline: SamplePreview | null; candidate: SamplePreview | null
  delta: number | null
}
type SamplePage = Page<ComparisonSample> & { metric_key: string | null; metric_reason: MetricReason | null }
export type SampleSnapshot = Pick<JobDetail, 'input' | 'reference' | 'metadata'> & { revision_id: number }
export type SampleExecution = Omit<JobDetail, 'input' | 'reference' | 'metadata'> & { sample: SampleSnapshot | null }
export type SampleDetail = SampleKey & {
  alignment: Alignment; shared_sample: SampleSnapshot | null
  baseline: SampleExecution | null; candidate: SampleExecution | null
}

function runParams(pair: RunPair) {
  return new URLSearchParams({ baseline_run_id: String(pair.baseline), candidate_run_id: String(pair.candidate) })
}

export function getComparisonSummary(pair: RunPair, signal: AbortSignal) {
  return apiRequest<ComparisonSummary>(`${apiPath}/summary?${runParams(pair)}`, { signal })
}

export function getComparisonSamples(pair: RunPair, { metric, change, page }: {
  metric: string | null; change: SampleFilter; page: number
}, signal: AbortSignal) {
  const params = runParams(pair)
  params.set('page', String(page))
  if (metric !== null) params.set('metric_key', metric)
  if (change !== 'all') params.set('change', change)
  return apiRequest<SamplePage>(`${apiPath}/samples?${params}`, { signal })
}

export function getComparisonSample(pair: RunPair, sample: SampleKey, signal: AbortSignal) {
  const params = runParams(pair)
  params.set('repetition_number', String(sample.repetition_number))
  return apiRequest<SampleDetail>(`${apiPath}/samples/${sample.example_id}?${params}`, { signal })
}
