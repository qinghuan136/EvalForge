import { useState } from 'react'
import { Link, Navigate, useSearchParams } from 'react-router'
import { errorMessage } from '../../lib/api'
import { DatasetDetail } from './DatasetDetail'
import { DatasetNameDialog } from './DatasetNameDialog'
import { ImportDialog } from './ImportDialog'
import { useDatasetList } from './queries'

export function DatasetsPage({ userId }: { userId: number }) {
  const [params] = useSearchParams()
  const raw = params.get('page')
  const parsed = Number(raw)
  const page = raw && /^[1-9]\d*$/.test(raw) && parsed <= 2147483647 ? parsed : 1
  const [dialog, setDialog] = useState<'create' | 'import' | number | null>(null)
  const datasets = useDatasetList(userId, page)
  const data = datasets.data
  const lastPage = data ? Math.max(1, Math.ceil(data.total / data.pagesize)) : 1
  function pageLink(target: number) {
    const next = new URLSearchParams(params)
    if (target === 1) next.delete('page')
    else next.set('page', String(target))
    return { pathname: '/datasets', search: next.toString() }
  }
  if (data && page > lastPage) return <Navigate replace to={pageLink(lastPage)} />
  return (
    <>
      <header className="page-heading dataset-page-heading">
        <div><h1>数据集</h1><p>管理评测样本，查看历史版本。</p></div>
        <div className="dataset-actions">
          <button className="button" onClick={() => setDialog('import')}>导入数据集</button>
          <button className="button button-primary" onClick={() => setDialog('create')}>新建数据集</button>
        </div>
      </header>
      <section className="runner-panel" aria-label="数据集列表" aria-busy={datasets.isFetching}>
        {datasets.isPending ? <p className="panel-message" role="status">正在加载数据集…</p> : null}
        {datasets.isError ? <div className="panel-message"><p className="error-message" role="alert">{errorMessage(datasets.error)}</p><button className="button" onClick={() => void datasets.refetch()}>重试</button></div> : null}
        {data?.items.length ? <ul className="dataset-list">{data.items.map((dataset) => (
          <li key={dataset.dataset_id}><button className="dataset-row" onClick={() => setDialog(dataset.dataset_id)}>
            <span><strong>{dataset.name}</strong><small>{dataset.description || '无描述'}</small></span>
            <span className="muted">{dataset.latest_version_id === null ? '暂无版本' : `版本 #${dataset.latest_version_id}`}</span>
          </button></li>
        ))}</ul> : data ? <p className="panel-message">还没有数据集。</p> : null}
        {data ? <div className="list-footer">
          {lastPage > 1 ? <nav className="pagination" aria-label="数据集分页">
            {page > 1 ? <Link className="button button-quiet" to={pageLink(page - 1)}>上一页</Link> : <button className="button button-quiet" disabled>上一页</button>}
            <span>第 {page} / {lastPage} 页</span>
            {page < lastPage ? <Link className="button button-quiet" to={pageLink(page + 1)}>下一页</Link> : <button className="button button-quiet" disabled>下一页</button>}
          </nav> : null}<span className="runner-total">共 {data.total} 个数据集</span>
        </div> : null}
      </section>
      {dialog === 'import' ? <ImportDialog userId={userId} onClose={() => setDialog(null)} onImported={(id) => setDialog(id)} /> : null}
      {dialog === 'create' ? <DatasetNameDialog userId={userId} onClose={() => setDialog(null)} onSaved={(id) => setDialog(id)} /> : null}
      {typeof dialog === 'number' ? <DatasetDetail key={dialog} userId={userId} id={dialog} onClose={() => setDialog(null)} /> : null}
    </>
  )
}
