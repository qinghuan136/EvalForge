import { matchPath } from 'react-router'
import type { SampleFilter } from '../comparisons/api'
import { legacyRunDetailPattern, runDetailPattern } from '../experiments/routes'

type ComparisonScope = {
  baseline_run_id: number
  candidate_run_id: number
  metric_key?: string | null
  change?: SampleFilter | null
}

export type PageContext =
  | { type: 'experiment'; id: number }
  | { type: 'job'; experiment_id: number; job_id: string }
  | { type: 'dataset'; id: number; version_id?: number | null }
  | { type: 'runner'; id: string }
  | (ComparisonScope & { type: 'run_comparison' })
  | (ComparisonScope & { type: 'run_comparison_sample'; example_id: number; repetition_number: number })

export function derivePageContext(pathname: string): PageContext | undefined {
  const id = (matchPath(runDetailPattern, pathname) ?? matchPath(legacyRunDetailPattern, pathname))?.params.experimentId
  if (!id || !/^[1-9]\d*$/.test(id) || Number(id) > 2147483647) return undefined
  return { type: 'experiment', id: Number(id) }
}

export function pageContextLabel(context: PageContext): string {
  switch (context.type) {
    case 'experiment': return `实验 #${context.id}`
    case 'job': return `实验 #${context.experiment_id} 的 Job ${context.job_id}`
    case 'dataset': return context.version_id == null
      ? `数据集 #${context.id}` : `数据集 #${context.id} · 版本 #${context.version_id}`
    case 'runner': return `Runner ${context.id}`
    case 'run_comparison':
    case 'run_comparison_sample': {
      const runs = `基线 Run #${context.baseline_run_id} → 对比 Run #${context.candidate_run_id}`
      return context.type === 'run_comparison_sample'
        ? `样本 #${context.example_id} · 第 ${context.repetition_number} 次 · ${runs}`
        : runs
    }
  }
}
