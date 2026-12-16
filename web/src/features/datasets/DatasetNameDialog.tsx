import { useState } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Dialog } from '../../components/ui/Dialog'
import { errorMessage } from '../../lib/api'
import { createDataset, updateDataset } from './api'
import type { Dataset, DatasetInput } from './api'
import { refreshDatasets } from './queries'

export function DatasetNameDialog({ userId, dataset, onClose, onSaved }: {
  userId: number; dataset?: Dataset; onClose: () => void; onSaved: (id: number) => void
}) {
  const client = useQueryClient()
  const [localError, setLocalError] = useState('')
  const mutation = useMutation({
    mutationFn: (save: () => Promise<Dataset>) => save(),
    onSuccess: (saved) => {
      refreshDatasets(client, userId, saved.dataset_id)
      onSaved(saved.dataset_id)
    },
  })

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (mutation.isPending) return
    const form = new FormData(event.currentTarget)
    const name = String(form.get('name')).trim()
    const description = String(form.get('description'))
    if (!name) { setLocalError('请输入数据集名称。'); return }
    setLocalError('')
    if (!dataset) {
      mutation.mutate(() => createDataset({ name, description: description || null }))
      return
    }
    const changes: Partial<DatasetInput> = {}
    if (name !== dataset.name) changes.name = name
    if (description !== (dataset.description ?? '')) changes.description = description || null
    if (!Object.keys(changes).length) { onClose(); return }
    mutation.mutate(() => updateDataset(dataset.dataset_id, changes))
  }

  return <Dialog title={dataset ? '编辑数据集信息' : '新建数据集'} onClose={onClose} busy={mutation.isPending}>
    <form className="dialog-body dialog-form" onSubmit={submit}>
      <label className="field">数据集名称<input name="name" defaultValue={dataset?.name} maxLength={100} required autoFocus disabled={mutation.isPending} /></label>
      <label className="field">描述（选填）<textarea name="description" defaultValue={dataset?.description ?? ''} maxLength={2000} rows={3} disabled={mutation.isPending} /></label>
      {localError || mutation.error ? <p className="error-message" role="alert">{localError || errorMessage(mutation.error)}</p> : null}
      <div className="dialog-actions">
        <button className="button" type="button" onClick={onClose} disabled={mutation.isPending}>取消</button>
        <button className="button button-primary" disabled={mutation.isPending}>{mutation.isPending ? '保存中…' : dataset ? '保存' : '创建'}</button>
      </div>
    </form>
  </Dialog>
}
