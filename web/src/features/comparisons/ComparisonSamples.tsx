import { useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { privateKey } from '../../app/queryClient'
import { errorMessage } from '../../lib/api'
import { statusLabels } from '../experiments/api'
import { changeFilters, coverageFilters, getComparisonSamples } from './api'
import type { ComparisonMetric, RunPair, SampleFilter, SampleKey, SamplePreview } from './api'
import { ComparisonSampleDialog } from './ComparisonSampleDialog'
import { changeLabel, deltaLabel, metricReasons, numberLabel } from './display'

function ExecutionPreview({ side, passRate }: { side: SamplePreview | null; passRate: boolean }) {
  if (!side) return <span className="muted">未执行</span>
  const evaluation = side.evaluation
  const label = passRate && evaluation?.status === 'scored'
    ? evaluation.score === 1 ? '通过' : '未通过'
    : evaluation?.label
  return <>
    <span>{statusLabels[side.status] ?? side.status}</span>
    {side.duration_ms !== null ? <small>{numberLabel(side.duration_ms)} ms</small> : null}
    {evaluation ? <small>{evaluation.status === 'error' ? '评分错误' : evaluation.status === 'missing' ? '缺少分数'
      : `分数 ${numberLabel(evaluation.score)}`}{label ? ` · ${label}` : ''}</small> : null}
  </>
}

export function ComparisonSamples({ userId, pair, metric, change, page, onChange, onPage }: {
  userId: number; pair: RunPair; metric: ComparisonMetric | null; change: SampleFilter; page: number
  onChange: (change: SampleFilter) => void; onPage: (page: number) => void
}) {
  const [sample, setSample] = useState<SampleKey | null>(null)
  const changeId = useId()
  const metricKey = metric?.metric_key ?? null
  const passRate = metric?.value_kind === 'pass_rate'
  const query = useQuery({
    queryKey: [...privateKey, userId, 'comparison-samples', pair.baseline, pair.candidate, metricKey, change, page],
    queryFn: ({ signal }) => getComparisonSamples(pair, { metric: metricKey, change, page }, signal),
  })
  const data = query.data
  const lastPage = data ? Math.max(1, Math.ceil(data.total / data.pagesize)) : 1
  const filters = metric ? changeFilters : { all: changeFilters.all, ...coverageFilters }
  const reason = data?.metric_reason ?? metric?.reason
  return <section className="comparison-samples" aria-label="逐样本对比">
    <div className="comparison-sample-controls">
      <div className="field"><label htmlFor={changeId}>变化筛选</label>
        <select id={changeId} value={change} onChange={(event) => onChange(event.target.value as SampleFilter)}>
        {Object.entries(filters).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></div>
      {reason ? <p className="muted">{metricReasons[reason]}</p> : null}
    </div>
    {query.isPending ? <p className="panel-message" role="status">正在加载样本…</p> : null}
    {query.isError ? <div className="panel-message"><p className="error-message" role="alert">{errorMessage(query.error)}</p>
      <button className="button" type="button" onClick={() => void query.refetch()}>重试</button></div> : null}
    {data ? <>
      {data.items.length ? <div className="table-scroll"><table className="experiment-table comparison-sample-table" aria-label="样本执行对比">
        <thead><tr><th>样本</th><th>基线 Run</th><th>对比 Run</th><th>分差（对比 − 基线）</th><th>变化</th></tr></thead>
        <tbody>{data.items.map((item) => {
          const baselineInput = item.baseline?.input_preview
          const candidateInput = item.candidate?.input_preview
          const showBoth = item.alignment === 'revision_changed' && baselineInput && candidateInput
          const firstInput = baselineInput ?? candidateInput
          return <tr key={`${item.example_id}/${item.repetition_number}`}>
            <th scope="row">
              <button className="text-link" type="button" aria-haspopup="dialog"
                onClick={() => setSample({ example_id: item.example_id, repetition_number: item.repetition_number })}>
                样本 #{item.example_id} · 第 {item.repetition_number} 次</button>
              {firstInput ? <small className="comparison-input-preview" title={firstInput}>{showBoth ? '基线 ' : ''}{firstInput}</small> : null}
              {showBoth ? <small className="comparison-input-preview" title={candidateInput}>对比 {candidateInput}</small> : null}
            </th>
            <td><ExecutionPreview side={item.baseline} passRate={passRate} /></td>
            <td><ExecutionPreview side={item.candidate} passRate={passRate} /></td>
            <td>{deltaLabel(item.delta, ' 分')}</td>
            <td><span className="comparison-change" data-change={item.change}>{changeLabel(item.change)}</span></td>
          </tr>
        })}</tbody>
      </table></div> : <p className="panel-message">{page > lastPage ? '这一页没有样本。' : '没有符合筛选条件的样本。'}</p>}
      <div className="list-footer">
        <nav className="pagination" aria-label="对比样本分页">
          <button type="button" className="button button-quiet" disabled={page <= 1}
            onClick={() => onPage(Math.min(lastPage, page - 1))}>上一页</button>
          <span>第 {page} / {lastPage} 页</span>
          <button type="button" className="button button-quiet" disabled={page >= lastPage} onClick={() => onPage(page + 1)}>下一页</button>
        </nav>
        <span>共 {numberLabel(data.total)} 条执行记录</span>
      </div>
    </> : null}
    {sample ? <ComparisonSampleDialog userId={userId} pair={pair} sample={sample} metricKey={metricKey}
      change={change} onClose={() => setSample(null)} /> : null}
  </section>
}
