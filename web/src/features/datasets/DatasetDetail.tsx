import { useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { privateKey } from '../../app/queryClient'
import { Dialog } from '../../components/ui/Dialog'
import { errorMessage } from '../../lib/api'
import { useAssistantPageContext } from '../assistant/AssistantPageContext'
import { getDataset, getDatasetVersions, getExamples } from './api'
import type { Dataset } from './api'
import { DatasetExampleDialog } from './DatasetExampleDialog'
import type { ExampleAction } from './DatasetExampleDialog'
import { DatasetNameDialog } from './DatasetNameDialog'

function PageButtons({ label, page, lastPage, selectPage }: {
  label: string; page: number; lastPage: number; selectPage: (page: number) => void
}) {
  if (page === 1 && lastPage === 1) return null
  return <nav className="pagination" aria-label={label}>
    <button className="button" disabled={page <= 1} onClick={() => selectPage(Math.min(page - 1, lastPage))}>上一页</button>
    <span>第 {page} / {lastPage} 页</span>
    <button className="button" disabled={page >= lastPage} onClick={() => selectPage(page + 1)}>下一页</button>
  </nav>
}

function VersionHistory({ userId, id, selected, latest, onSelect }: {
  userId: number; id: number; selected?: number; latest: number | null; onSelect: (versionId: number) => void
}) {
  const [page, setPage] = useState(1)
  const versions = useQuery({
    queryKey: [...privateKey, userId, 'dataset-versions', id, page],
    queryFn: ({ signal }) => getDatasetVersions(id, page, signal),
  })
  const data = versions.data
  return <div className="dataset-version-history" aria-busy={versions.isFetching}>
    {versions.isPending ? <p role="status">正在加载版本…</p> : null}
    {versions.isError ? <div><p className="error-message" role="alert">{errorMessage(versions.error)}</p><button className="button" onClick={() => void versions.refetch()}>重试</button></div> : null}
    {data?.items.length === 0 ? <p className="muted">暂无版本记录。</p> : null}
    {data?.items.length ? <ul className="dataset-list">{data.items.map((version) => (
      <li key={version.dataset_version_id}>
        <button className="dataset-row" aria-current={version.dataset_version_id === selected ? 'true' : undefined}
          onClick={() => onSelect(version.dataset_version_id)}>
          <span><strong>版本 #{version.dataset_version_id}{version.dataset_version_id === latest ? ' · 最新' : ''}</strong>
            {version.description ? <small>{version.description}</small> : null}</span>
          <small>{new Date(version.created_at).toLocaleString()}</small>
        </button>
      </li>
    ))}</ul> : null}
    {data ? <PageButtons label="版本分页" page={page} lastPage={Math.max(1, Math.ceil(data.total / data.pagesize))} selectPage={setPage} /> : null}
  </div>
}

export function DatasetDetail({ userId, id, onClose, versionId }: {
  userId: number; id: number; onClose: () => void; versionId?: number
}) {
  const [page, setPage] = useState(1)
  const [selectedVersion, setSelectedVersion] = useState<number>()
  const [showVersions, setShowVersions] = useState(false)
  const [action, setAction] = useState<ExampleAction | { type: 'rename'; dataset: Dataset }>()
  const [message, setMessage] = useState('')
  const versionsId = useId()
  const pinnedVersion = versionId ?? selectedVersion
  const detail = useQuery({ queryKey: [...privateKey, userId, 'dataset', id], queryFn: ({ signal }) => getDataset(id, signal) })
  const examples = useQuery({
    queryKey: [...privateKey, userId, 'examples', id, pinnedVersion ?? 'latest', page],
    queryFn: ({ signal }) => getExamples(id, page, signal, pinnedVersion),
  })
  const dataset = detail.data
  const samplePage = examples.data
  const lastPage = samplePage ? Math.max(1, Math.ceil(samplePage.total / samplePage.pagesize)) : 1
  const displayedVersion = samplePage ? samplePage.dataset_version_id : pinnedVersion ?? dataset?.latest_version_id
  const canEdit = detail.isSuccess && pinnedVersion === undefined
  const hasSnapshot = detail.isSuccess && examples.isSuccess
  useAssistantPageContext(hasSnapshot ? { type: 'dataset', id, version_id: displayedVersion ?? undefined } : undefined,
    hasSnapshot ? dataset?.name : undefined)

  function selectVersion(version: number | undefined) {
    setSelectedVersion(version)
    setPage(1)
    setMessage('')
  }

  return <>
    <Dialog title={dataset?.name ?? '数据集详情'} onClose={onClose}>
      <div className="dialog-body">
        {detail.isPending ? <p role="status">正在加载数据集…</p> : null}
        {detail.isError ? <div><p className="error-message" role="alert">{errorMessage(detail.error)}</p><button className="button" onClick={() => void detail.refetch()}>重试</button></div> : null}
        {dataset ? <>
          {dataset.description ? <p className="muted">{dataset.description}</p> : null}
          {versionId === undefined ? <div className="dataset-actions">
            {canEdit ? <>
              <button className="button button-primary" onClick={() => setAction({ type: 'append' })}>添加样本</button>
              <button className="button" onClick={() => setAction({ type: 'rename', dataset })}>编辑信息</button>
            </> : selectedVersion !== undefined ? <button className="button" onClick={() => selectVersion(undefined)}>返回最新版本</button> : null}
            <button className="button" aria-controls={versionsId} aria-expanded={showVersions}
              onClick={() => setShowVersions(!showVersions)}>版本历史</button>
          </div> : null}
          <div id={versionsId} hidden={!showVersions}>
            {showVersions ? <VersionHistory userId={userId} id={id} selected={displayedVersion ?? undefined}
              latest={dataset.latest_version_id} onSelect={selectVersion} /> : null}
          </div>
          <p>{displayedVersion == null ? '暂无版本' : `${versionId !== undefined ? '实验版本' : selectedVersion !== undefined ? '版本快照' : '最新版本'} #${displayedVersion}`}，共 {samplePage?.total ?? '…'} 条样本</p>
        </> : null}
        <h3>样本</h3>
        {message ? <p className="dataset-notice" role="status">{message}</p> : null}
        {examples.isPending ? <p role="status">正在加载样本…</p> : null}
        {examples.isError ? <div><p className="error-message" role="alert">{errorMessage(examples.error)}</p><button className="button" onClick={() => void examples.refetch()}>重试</button></div> : null}
        {samplePage?.items.length === 0 ? <p className="muted">{samplePage.total === 0 ? '此版本暂无样本。' : '此页暂无样本。'}</p> : null}
        {samplePage?.items.map((example) => (
          <article className="example" key={example.example_id}>
            <div className="dataset-example-heading">
              <h4>样本 #{example.example_id}</h4>
              {canEdit && examples.isSuccess ? <div className="dataset-actions">
                <button className="button" aria-label={`编辑样本 #${example.example_id}`} onClick={() => setAction({ type: 'edit', example })}>编辑</button>
                <button className="button button-quiet danger" aria-label={`移除样本 #${example.example_id}`} onClick={() => setAction({ type: 'remove', example })}>移除</button>
              </div> : null}
            </div>
            {([['请求输入', example.input], ['参考输出', example.output], ['样本元数据', example.metadata]] as const).map(([label, value]) => (
              <section key={label}><h5>{label}</h5><pre>{JSON.stringify(value, null, 2)}</pre></section>
            ))}
          </article>
        ))}
        {samplePage ? <PageButtons label="样本分页" page={page} lastPage={lastPage} selectPage={setPage} /> : null}
      </div>
    </Dialog>
    {action?.type === 'rename' ? <DatasetNameDialog userId={userId} dataset={action.dataset} onClose={() => setAction(undefined)}
      onSaved={() => { setAction(undefined); setMessage('已更新数据集信息。') }} /> : null}
    {action && action.type !== 'rename' ? <DatasetExampleDialog userId={userId} datasetId={id} action={action}
      onClose={() => setAction(undefined)} onSaved={(notice) => {
        if (action.type === 'remove' && page > 1 && samplePage?.items.length === 1) setPage(page - 1)
        setAction(undefined)
        setMessage(notice)
      }} /> : null}
  </>
}
