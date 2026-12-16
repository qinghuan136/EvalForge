import { useMemo, useState } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { privateKey } from '../../app/queryClient'
import { Dialog } from '../../components/ui/Dialog'
import { ApiError, errorMessage } from '../../lib/api'
import { useAssistantPageContext } from '../assistant/AssistantPageContext'
import { statusLabels } from '../experiments/api'
import { SpanInspector } from '../traces/TraceDetailPage'
import { TraceTree } from '../traces/TraceTree'
import { traceIdPattern, traceQueryOptions } from '../traces/api'
import { displayDuration, statusLabel } from '../traces/display'
import { getComparisonSample } from './api'
import type { RunPair, SampleExecution, SampleFilter, SampleKey, SampleSnapshot } from './api'
import { changeLabel, numberLabel } from './display'

function Payload({ title, value }: { title: string; value: unknown }) {
  return <section className="comparison-payload">
    <h4>{title}</h4>
    {value === null ? <p className="muted">暂无</p> : <pre className="trace-raw">{JSON.stringify(value, null, 2)}</pre>}
  </section>
}

function Snapshot({ snapshot }: { snapshot: SampleSnapshot }) {
  return <div className="comparison-snapshot">
    <p className="muted">样本修订 #{snapshot.revision_id}</p>
    <Payload title="输入" value={snapshot.input} />
    <Payload title="参考答案" value={snapshot.reference} />
    {snapshot.metadata && typeof snapshot.metadata === 'object' && Object.keys(snapshot.metadata).length
      ? <details><summary>样本元数据</summary><pre className="trace-raw">{JSON.stringify(snapshot.metadata, null, 2)}</pre></details>
      : null}
  </div>
}

function Execution({ title, runId, result }: { title: string; runId: number; result: SampleExecution | null }) {
  return <section className="comparison-card">
    <h3>{title} Run #{runId}</h3>
    {result ? <>
      <p className="muted">{statusLabels[result.status] ?? result.status}
        {result.duration_ms !== null ? ` · ${numberLabel(result.duration_ms)} ms` : ''}
        {result.http_status !== null ? ` · HTTP ${result.http_status}` : ''}</p>
      {result.sample ? <Snapshot snapshot={result.sample} /> : null}
      {result.error ? <p className="error-message">{result.error.code}：{result.error.message}</p> : null}
      <Payload title="实际输出" value={result.output} />
      <div className="comparison-evaluations">
        <h4>评分结果</h4>
        {result.evaluations.length ? result.evaluations.map((item) => <div key={item.name}>
          <strong>{item.name}</strong>
          <p>分数 {numberLabel(item.score)}{item.label ? ` · ${item.label}` : ''}</p>
          {item.explanation ? <p className="comparison-explanation">{item.explanation}</p> : null}
          {item.error ? <p className="error-message">{item.error}</p> : null}
        </div>) : <p className="muted">暂无已保存的评分。</p>}
      </div>
    </> : <p className="muted">这一侧未执行此样本。</p>}
  </section>
}

function TraceResult({ userId, traceId }: { userId: number; traceId: string }) {
  const [selected, setSelected] = useState<string | null>(null)
  const query = useInfiniteQuery(traceQueryOptions(userId, traceId))
  const pages = query.data?.pages
  const trace = pages?.at(-1)
  const spans = useMemo(() => pages?.flatMap((page) => page.spans) ?? [], [pages])
  if (query.isPending) return <p className="muted" role="status">正在加载 Trace…</p>
  if (!trace) return <div>
    <p className="error-message" role="alert">{query.error instanceof ApiError && query.error.status === 404
      ? '尚未查到这条 Trace，可以稍后重试。' : errorMessage(query.error)}</p>
    <button className="button" type="button" onClick={() => void query.refetch()}>重试</button>
  </div>
  return <>
    <div className="comparison-trace-meta">
      <strong>{trace.title}</strong>
      <p className="muted">{trace.service_name ? `${trace.service_name} · ` : ''}
        {trace.root_span_id ? statusLabel(trace.status_code) : '根 Span 未收到'}
        {' · '}{displayDuration(trace.start_time_unix_nano, trace.end_time_unix_nano)}</p>
    </div>
    {spans.length ? <TraceTree spans={spans} selected={selected} onSelect={setSelected}
      start={trace.start_time_unix_nano} end={trace.end_time_unix_nano} hasMore={query.hasNextPage} />
      : <p className="muted">没有可展示的 Span。</p>}
    {query.hasNextPage ? <div>
      <button className="button" type="button" disabled={query.isFetchingNextPage} onClick={() => void query.fetchNextPage()}>
        {query.isFetchingNextPage ? '加载中…' : '加载更多 Span'}</button>
      {query.isFetchNextPageError ? <p className="error-message" role="alert">{errorMessage(query.error)}</p> : null}
    </div> : null}
    {selected ? <SpanInspector key={selected} userId={userId} traceId={traceId} spanId={selected} /> : null}
  </>
}

function ExecutionTrace({ userId, title, result }: { userId: number; title: string; result: SampleExecution | null }) {
  const traceId = result?.trace_id?.toLowerCase()
  return <section className="comparison-card comparison-trace" aria-label={title}>
    <h3>{title}</h3>
    {traceId && traceIdPattern.test(traceId) ? <TraceResult key={traceId} userId={userId} traceId={traceId} />
      : <p className="muted">{result ? '这次执行没有可用的 Trace。' : '这一侧未执行此样本。'}</p>}
  </section>
}

export function ComparisonSampleDialog({ userId, pair, sample, metricKey, change, onClose }: {
  userId: number; pair: RunPair; sample: SampleKey; metricKey: string | null; change: SampleFilter; onClose: () => void
}) {
  const [showTrace, setShowTrace] = useState(false)
  useAssistantPageContext({
    type: 'run_comparison_sample', baseline_run_id: pair.baseline, candidate_run_id: pair.candidate,
    ...sample, metric_key: metricKey ?? undefined, change: change === 'all' ? undefined : change,
  })
  const query = useQuery({
    queryKey: [...privateKey, userId, 'comparison-sample', pair.baseline, pair.candidate, sample.example_id, sample.repetition_number],
    queryFn: ({ signal }) => getComparisonSample(pair, sample, signal),
  })
  const detail = query.data
  return <Dialog title={`样本 #${sample.example_id} · 第 ${sample.repetition_number} 次`} className="comparison-dialog" onClose={onClose}>
    <div className="dialog-body">
      {query.isPending ? <p className="muted" role="status">正在加载样本详情…</p> : null}
      {query.isError ? <div><p className="error-message" role="alert">{errorMessage(query.error)}</p>
        <button className="button" type="button" onClick={() => void query.refetch()}>重试</button></div> : null}
      {detail ? <>
        <div className="comparison-view-bar">
          <nav className="comparison-modes" aria-label="样本详情视图">
            <button className="button" type="button" aria-pressed={!showTrace} onClick={() => setShowTrace(false)}>执行结果</button>
            <button className="button" type="button" aria-pressed={showTrace} onClick={() => setShowTrace(true)}>执行 Trace</button>
          </nav>
          <span className="muted">{changeLabel(detail.alignment)}</span>
        </div>
        {showTrace ? <div className="comparison-two-columns">
          <ExecutionTrace userId={userId} title="基线 Trace" result={detail.baseline} />
          <ExecutionTrace userId={userId} title="对比 Trace" result={detail.candidate} />
        </div> : <>
          {detail.shared_sample ? <section className="comparison-card">
            <h3>共同输入与参考</h3><Snapshot snapshot={detail.shared_sample} />
          </section> : null}
          <div className="comparison-two-columns">
            <Execution title="基线" runId={pair.baseline} result={detail.baseline} />
            <Execution title="对比" runId={pair.candidate} result={detail.candidate} />
          </div>
        </>}
      </> : null}
    </div>
  </Dialog>
}
