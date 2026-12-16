import { changeFilters } from './api'
import type { MetricReason, SampleChange } from './api'

const numberFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3 })
const percentFormat = new Intl.NumberFormat('zh-CN', { style: 'percent', maximumFractionDigits: 1 })
const deltaFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 3, signDisplay: 'exceptZero' })

export function numberLabel(value: number | null) {
  return value === null ? '—' : numberFormat.format(value)
}

export function percentLabel(value: number | null) {
  return value === null ? '—' : percentFormat.format(value)
}

export function deltaLabel(value: number | null, suffix = '') {
  return value === null ? '—' : `${deltaFormat.format(value)}${suffix}`
}

export function changeLabel(change: SampleChange) {
  return change === 'matched' ? '可配对' : changeFilters[change]
}

export const metricReasons: Record<MetricReason, string> = {
  baseline_missing: '基线 Run 未配置此评分项。',
  candidate_missing: '对比 Run 未配置此评分项。',
  different_evaluator: '两侧使用了不同的评分器。',
  different_configuration: '两侧的评分规则配置或代码版本不同。',
}
