import { Link } from 'react-router'
import { runDetailPath } from '../experiments/routes'
import type { ComparisonMetric, PairedValues, ComparisonSummary as Summary, SampleFilter } from './api'
import { deltaLabel, metricReasons, numberLabel, percentLabel } from './display'

function PairChart({ title, pair, unit, direction }: {
  title: string
  pair: PairedValues
  unit: 'percent' | 'score' | 'ms'
  direction: ComparisonMetric['optimization_direction']
}) {
  const { baseline_value: baseline, candidate_value: candidate, valid_pairs: count, delta } = pair
  if (!count || baseline === null || candidate === null) {
    return <div className="pair-row"><h2>{title}</h2><p className="muted">暂无双侧都有{unit === 'ms' ? '耗时' : '分数'}的有效配对。</p></div>
  }
  const percent = unit === 'percent'
  const format = percent ? percentLabel : numberLabel
  // Shared zero origin also supports signed values returned by custom evaluators.
  const min = Math.min(0, baseline, candidate)
  const max = percent ? 1 : Math.max(0, baseline, candidate)
  const range = max - min || 1
  const ticks = max === min ? [] : [min, min + range / 2, max]
  const deltaTone = !delta || !direction ? undefined
    : (delta > 0) === (direction === 'MAXIMIZE') ? 'better' : 'worse'
  return <section className="pair-row">
    <div>
      <h2>{title}</h2>
      <p className="pair-delta" data-tone={deltaTone}>
        {deltaLabel(delta === null ? null : delta * (percent ? 100 : 1))}
        {delta !== null && <small>{percent ? ' 个百分点' : unit === 'ms' ? ' ms' : ' 分'}</small>}
      </p>
      <p className="muted">{numberLabel(count)} 组有效配对</p>
    </div>
    <div className="pair-chart">
      {([['基线', baseline], ['对比', candidate]] as const).map(([label, value]) =>
        <div className="pair-line" key={label}>
          <span>{label}</span>
          <div className="pair-track" aria-hidden="true">
            <i style={{ left: `${100 * (Math.min(value, 0) - min) / range}%`, width: `${100 * Math.abs(value) / range}%` }} />
          </div>
          <strong>{format(value)}{unit === 'ms' ? ' ms' : ''}</strong>
        </div>)}
      {ticks.length > 0 && <div className="pair-scale" aria-hidden="true">
        {ticks.map((tick, index) => <span key={index}>{format(tick)}</span>)}
      </div>}
    </div>
  </section>
}

export function ComparisonSummary({ data, metric, onShowSamples }: {
  data: Summary
  metric: ComparisonMetric | null
  onShowSamples: (change: SampleFilter) => void
}) {
  const { examples, executions, duration_ms: duration } = data
  const comparable = metric && !metric.reason ? metric : null
  const changes: [SampleFilter, string, number | null][] = [
    ['improved', '改善', comparable?.improved_pairs ?? null],
    ['unchanged', '持平', comparable?.unchanged_pairs ?? null],
    ['regressed', '退步', comparable?.regressed_pairs ?? null],
    ['evaluation_error', '评分错误', comparable?.error_pairs ?? null],
    ['missing_score', '缺少分数', comparable?.missing_pairs ?? null],
    ['execution_error', '执行异常', executions.matched - data.succeeded_pairs],
  ]
  const showDistribution = comparable?.valid_pairs && comparable.improved_pairs !== null
    && comparable.regressed_pairs !== null && comparable.unchanged_pairs !== null
  const rate = comparable?.value_kind === 'pass_rate'
  return <div className="comparison-summary">
    <div className="comparison-card comparison-dashboard">
      <div className="comparison-plots">
        {metric?.reason ? <p className="muted">{metricReasons[metric.reason]}</p>
          : comparable && <PairChart title={comparable.metric_key + (rate ? ' · 通过率' : ' · 评分')}
            pair={comparable} unit={rate ? 'percent' : 'score'} direction={comparable.optimization_direction} />}
        <PairChart title="平均执行耗时" pair={duration} unit="ms" direction="MINIMIZE" />
      </div>
      <section className="comparison-coverage">
        <h2>样本覆盖</h2>
        <p><strong>{numberLabel(examples.matched)}</strong> 个同修订样本</p>
        <dl className="detail-list">
          <div><dt>仅基线</dt><dd>{numberLabel(examples.baseline_only)}</dd></div>
          <div><dt>仅对比</dt><dd>{numberLabel(examples.candidate_only)}</dd></div>
          <div><dt>修订不同</dt><dd>{numberLabel(examples.revision_changed)}</dd></div>
          {examples.revision_unknown > 0 && <div><dt>修订未知</dt><dd>{numberLabel(examples.revision_unknown)}</dd></div>}
        </dl>
      </section>
    </div>
    <div className="comparison-two-columns">
      <section className="comparison-card">
        <h2>Run 执行统计</h2>
        <div className="table-scroll"><table className="experiment-table comparison-run-table">
          <thead><tr><th>Run</th><th>Job 数</th><th>成功</th><th>失败</th><th>其他</th></tr></thead>
          <tbody>{([['基线', data.baseline], ['对比', data.candidate]] as const).map(([role, run]) =>
            <tr key={run.experiment_id}>
              <th scope="row"><Link to={runDetailPath(run.experiment_id)}>{role} Run #{run.experiment_id}</Link></th>
              <td>{numberLabel(run.progress.job_count)}</td><td>{numberLabel(run.progress.succeeded)}</td>
              <td>{numberLabel(run.progress.failed)}</td>
              <td>{numberLabel(run.progress.job_count - run.progress.succeeded - run.progress.failed)}</td>
            </tr>)}</tbody>
        </table></div>
      </section>
      <section className="comparison-card">
        <h2>执行配对变化</h2>
        {showDistribution ? <div className="change-distribution" aria-hidden="true">
          {changes.slice(0, 3).map(([key, , value]) => value ? <i key={key} data-kind={key} style={{ flex: value }} /> : null)}
        </div> : null}
        <div className="change-links">
          {changes.map(([key, label, value]) =>
            <button type="button" key={key} data-kind={key} disabled={!value} onClick={() => onShowSamples(key)}
              aria-label={`查看${label}样本，${numberLabel(value)} 组`}>
              {label}<strong>{numberLabel(value)}</strong>
            </button>)}
        </div>
      </section>
    </div>
  </div>
}
