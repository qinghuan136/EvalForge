import { useState } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router'
import { Dialog } from '../../components/ui/Dialog'
import { errorMessage } from '../../lib/api'
import { appendFromJob } from './api'
import type { Dataset, ExampleInput } from './api'
import { ExampleFields, readExampleFields, stringifyObject } from './ExampleFields'
import { refreshDatasets, useDatasetList } from './queries'

export function AddJobToDatasetDialog({ userId, experimentId, jobId, input, reference, onClose, onSaved }: {
  userId: number; experimentId: number; jobId: string; input: unknown; reference: unknown
  onClose: () => void; onSaved: (message: string) => void
}) {
  const client = useQueryClient()
  const [page, setPage] = useState(1)
  const [target, setTarget] = useState<Dataset>()
  const [localError, setLocalError] = useState('')
  const datasets = useDatasetList(userId, page)
  const lastPage = datasets.data ? Math.max(1, Math.ceil(datasets.data.total / datasets.data.pagesize)) : 1
  const [initial] = useState(() => ({ input: stringifyObject(input), output: stringifyObject(reference) }))
  const mutation = useMutation({
    mutationFn: ({ dataset, changes }: { dataset: Dataset; changes: Partial<ExampleInput> }) =>
      appendFromJob(dataset.dataset_id, { experiment_id: experimentId, job_id: jobId, ...changes }),
    onSuccess: (result, { dataset }) => {
      refreshDatasets(client, userId, result.dataset_id)
      onSaved(`已添加到「${dataset.name}」。`)
    },
  })

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!target || mutation.isPending) return
    setLocalError('')
    try {
      mutation.mutate({ dataset: target, changes: readExampleFields(new FormData(event.currentTarget), initial) })
    } catch (error) {
      setLocalError(error instanceof Error ? error.message : '无法读取样本。')
    }
  }

  return <Dialog title="添加到数据集" onClose={onClose} busy={mutation.isPending}>
    <form className="dialog-body dialog-form" onSubmit={submit}>
      <label className="field">目标数据集
        <select value={target?.dataset_id ?? ''} disabled={!datasets.data?.items.length || mutation.isPending} onChange={(event) => {
          setTarget(datasets.data?.items.find((item) => item.dataset_id === Number(event.target.value)))
          mutation.reset()
        }}>
          <option value="">请选择数据集</option>
          {target && !datasets.data?.items.some((item) => item.dataset_id === target.dataset_id) ? <option value={target.dataset_id}>{target.name}</option> : null}
          {datasets.data?.items.map((item) => <option key={item.dataset_id} value={item.dataset_id}>{item.name}</option>)}
        </select>
      </label>
      {datasets.isPending ? <p role="status">正在加载数据集…</p> : null}
      {datasets.isError ? <div><p className="error-message" role="alert">{errorMessage(datasets.error)}</p><button className="button" type="button" onClick={() => void datasets.refetch()}>重试</button></div> : null}
      {datasets.data?.total === 0 ? <p>还没有数据集。<Link to="/datasets">前往数据集新建</Link></p> : null}
      {datasets.data && lastPage > 1 ? <nav className="pagination" aria-label="目标数据集分页">
        <button className="button" type="button" disabled={page <= 1 || mutation.isPending} onClick={() => setPage(page - 1)}>上一页</button>
        <span>第 {page} / {lastPage} 页</span>
        <button className="button" type="button" disabled={page >= lastPage || mutation.isPending} onClick={() => setPage(page + 1)}>下一页</button>
      </nav> : null}
      <p className="muted">默认使用该 Job 的原始输入和参考输出，可在添加前修改。</p>
      <ExampleFields initial={initial} includeMetadata={false} disabled={mutation.isPending} />
      {localError || mutation.error ? <p className="error-message" role="alert">{localError || errorMessage(mutation.error)}</p> : null}
      <div className="dialog-actions">
        <button className="button" type="button" onClick={onClose} disabled={mutation.isPending}>取消</button>
        <button className="button button-primary" disabled={!target || mutation.isPending}>{mutation.isPending ? '添加中…' : '添加'}</button>
      </div>
    </form>
  </Dialog>
}
