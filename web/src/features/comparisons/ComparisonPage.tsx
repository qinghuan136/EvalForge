import { useId } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { useSearchParams } from 'react-router'
import { privateKey } from '../../app/queryClient'
import { errorMessage } from '../../lib/api'
import { useAssistantPageContext } from '../assistant/AssistantPageContext'
import { getExperiment, getRuns } from '../experiments/api'
import type { Experiment } from '../experiments/api'
import { positiveId } from '../experiments/routes'
import { changeFilters, coverageFilters, getComparisonSummary } from './api'
import type { SampleFilter } from './api'
import { ComparisonSamples } from './ComparisonSamples'
import { ComparisonSummary } from './ComparisonSummary'
import './comparison.css'

function useRunChoices(userId: number, dataset?: number, enabled = true) {
  return useInfiniteQuery({
    queryKey: [...privateKey, userId, 'experiment-runs', 'comparison-choices', dataset],
    queryFn: ({ signal, pageParam }) => getRuns({ page: pageParam, status: 'completed', dataset }, signal),
    initialPageParam: 1,
    getNextPageParam: (page) => page.page * page.pagesize < page.total ? page.page + 1 : undefined,
    enabled,
  })
}

function RunPicker({ title, value, selected, exclude, query, onChange, waiting }: {
  title: string; value?: number; selected?: Experiment; exclude?: number
  query: ReturnType<typeof useRunChoices>; onChange: (id: number | undefined) => void; waiting?: boolean
}) {
  const inputId = useId()
  const runs = waiting ? [] : (query.data?.pages.flatMap((page) => page.items) ?? [])
  const selectionMissing = value !== undefined && !runs.some((run) => run.experiment_id === value)
  const available = runs.some((run) => run.experiment_id !== exclude)
  const placeholder = waiting ? '请先选择基线 Run'
    : query.isPending ? '正在加载 Run…' : available ? '请选择 Run' : '暂无可选 Run'
  const optionLabel = (run: Experiment) => `Run #${run.experiment_id} · ${run.name}`
  return <div className="comparison-picker">
    <div className="field"><label htmlFor={inputId}>{title}</label>
      <select id={inputId} value={value ?? ''} disabled={waiting || (!runs.length && value === undefined)}
      onChange={(event) => onChange(positiveId(event.target.value))}>
      <option value="">{placeholder}</option>
      {selectionMissing ? <option value={value}>{selected ? optionLabel(selected) : `Run #${value}`}</option> : null}
      {runs.map((run) => <option key={run.experiment_id} value={run.experiment_id} disabled={run.experiment_id === exclude}>
        {optionLabel(run)}</option>)}
    </select></div>
    {selected ? <p className="muted">数据集 #{selected.dataset_id} · 版本 #{selected.dataset_version_id} · 配置 v{selected.config_version}</p> : null}
    {!waiting && query.isError ? <div className="comparison-picker-status">
      <p className="error-message" role="alert">{errorMessage(query.error)}</p>
      <button className="button" type="button" onClick={() => void (query.isFetchNextPageError ? query.fetchNextPage() : query.refetch())}>重试</button>
    </div> : null}
    {!waiting && query.hasNextPage && !query.isFetchNextPageError ? <button className="button button-quiet"
      type="button" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>
      {query.isFetchingNextPage ? '加载中…' : '加载更多 Run'}</button> : null}
  </div>
}

export function ComparisonPage({ userId }: { userId: number }) {
  const metricId = useId()
  const [params, setParams] = useSearchParams()
  const baseline = positiveId(params.get('baseline'))
  const candidate = positiveId(params.get('candidate'))
  const pair = baseline && candidate && baseline !== candidate ? { baseline, candidate } : null
  const sampleView = params.get('view') === 'samples'
  const page = positiveId(params.get('page')) ?? 1
  const summary = useQuery({
    queryKey: [...privateKey, userId, 'comparison-summary', baseline, candidate],
    queryFn: ({ signal }) => getComparisonSummary(pair!, signal),
    enabled: pair !== null,
  })
  const baselineChoices = useRunChoices(userId)
  const baselineChoice = summary.data?.baseline ?? baselineChoices.data?.pages.flatMap(({ items }) => items)
    .find((item) => item.experiment_id === baseline)
  const baselineLookup = useQuery({
    queryKey: [...privateKey, userId, 'experiment', baseline],
    queryFn: ({ signal }) => getExperiment(baseline!, signal),
    enabled: baseline !== undefined && !baselineChoice,
  })
  const baselineRun = baselineChoice ?? baselineLookup.data
  const dataset = baselineRun?.status === 'completed' ? baselineRun.dataset_id : undefined
  const candidateChoices = useRunChoices(userId, dataset, dataset !== undefined)
  const candidateRun = summary.data?.candidate ?? candidateChoices.data?.pages.flatMap(({ items }) => items)
    .find((item) => item.experiment_id === candidate)

  const metrics = summary.data?.metrics ?? []
  const rawMetric = params.get('metric')
  const metric = rawMetric === '' ? null
    : metrics.find((item) => item.metric_key === rawMetric) ?? metrics.find((item) => !item.reason) ?? metrics[0] ?? null
  const rawChange = params.get('change') ?? 'all'
  const change: SampleFilter = Object.hasOwn(changeFilters, rawChange) &&
    (metric || rawChange === 'all' || Object.hasOwn(coverageFilters, rawChange)) ? rawChange as SampleFilter : 'all'
  const selectedBaseline = candidate === undefined && baselineRun?.status === 'completed' ? baselineRun : undefined
  useAssistantPageContext(pair ? {
    type: 'run_comparison', baseline_run_id: pair.baseline, candidate_run_id: pair.candidate,
    metric_key: metric?.metric_key, change: sampleView && change !== 'all' ? change : undefined,
  } : selectedBaseline ? { type: 'experiment', id: selectedBaseline.experiment_id } : undefined,
  selectedBaseline?.name, 'page')

  function update(values: Record<string, string | null>) {
    const next = new URLSearchParams(params)
    for (const [key, value] of Object.entries(values)) {
      if (value === null) next.delete(key)
      else next.set(key, value)
    }
    setParams(next)
  }

  function selectBaseline(id: number | undefined) {
    const selected = baselineChoices.data?.pages.flatMap(({ items }) => items).find((run) => run.experiment_id === id)
    const keepCandidate = selected && candidateRun?.dataset_id === selected.dataset_id && candidate !== id
    update({ baseline: id === undefined ? null : String(id), candidate: keepCandidate ? String(candidate) : null,
      metric: null, change: null, page: null })
  }

  function showSamples(nextChange: SampleFilter) {
    update({ view: 'samples', change: nextChange === 'all' ? null : nextChange, page: null })
  }

  return <div className="comparison-page">
    <header className="page-heading">
      <h1>实验对比</h1>
      <p>{summary.data ? `数据集 #${summary.data.baseline.dataset_id}　/　${summary.data.executions.matched} 组同修订执行配对`
        : '选择同一数据集的两次已完成 Run，查看整体表现和逐样本变化。'}</p>
    </header>
    <section className="comparison-selectors" aria-label="选择对比 Run">
      <RunPicker title="基线 Run" value={baseline} selected={baselineRun} query={baselineChoices} onChange={selectBaseline} />
      <RunPicker title="对比 Run" value={candidate} selected={candidateRun} exclude={baseline} waiting={dataset === undefined}
        query={candidateChoices} onChange={(id) => update({
          candidate: id === undefined ? null : String(id), metric: null, change: null, page: null,
        })} />
      <button className="button comparison-swap" type="button" disabled={!summary.data}
        onClick={() => update({ baseline: String(candidate), candidate: String(baseline), change: null, page: null })} aria-label="互换 Run" title="互换 Run">
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
          <path d="M3 7h17l-4-4M21 17H4l4 4" />
        </svg>
      </button>
    </section>
    {!pair ? <p className="panel-message">{baseline && baseline === candidate ? '请选择两个不同的 Run。' : '选好两个 Run 后即可开始对比。'}</p> : null}
    {!pair && baseline && !baselineRun && baselineLookup.isError ? <div className="panel-message">
      <p className="error-message" role="alert">{errorMessage(baselineLookup.error)}</p>
      <button className="button" type="button" onClick={() => void baselineLookup.refetch()}>重试加载基线</button>
    </div> : null}
    {!pair && baselineRun && baselineRun.status !== 'completed' ?
      <p className="error-message" role="alert">请选择已完成的基线 Run。</p> : null}
    {pair && summary.isPending ? <p className="panel-message" role="status">正在加载对比汇总…</p> : null}
    {pair && summary.isError ? <div className="panel-message">
      <p className="error-message" role="alert">{errorMessage(summary.error)}</p>
      <button className="button" type="button" onClick={() => void summary.refetch()}>重试</button>
    </div> : null}
    {pair && summary.data ? <>
      <div className="comparison-view-bar">
        <nav className="comparison-modes" aria-label="对比视图">
          <button className="button" type="button" aria-pressed={!sampleView} onClick={() => update({ view: null })}>汇总统计</button>
          <button className="button" type="button" aria-pressed={sampleView} onClick={() => update({ view: 'samples' })}>逐样本对比</button>
        </nav>
        {metrics.length ? <div className="field comparison-metric"><label htmlFor={metricId}>评分项</label>
          <select id={metricId} value={metric?.metric_key ?? ''}
          onChange={(event) => update({ metric: event.target.value, change: null, page: null })}>
          <option value="">仅看执行状态</option>
          {metrics.map((item) => <option key={item.metric_key} value={item.metric_key}>{item.metric_key}</option>)}
        </select></div> : null}
      </div>
      {sampleView ? <ComparisonSamples key={`${pair.baseline}/${pair.candidate}`} userId={userId}
        pair={pair} metric={metric} change={change} page={page} onChange={showSamples}
        onPage={(target) => update({ page: target > 1 ? String(target) : null })} />
        : <ComparisonSummary data={summary.data} metric={metric} onShowSamples={showSamples} />}
    </> : null}
  </div>
}
