import { useState } from 'react'
import type { FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Dialog } from '../../components/ui/Dialog'
import { errorMessage } from '../../lib/api'
import { appendExamples, removeExample, updateExample } from './api'
import type { Example, ExampleInput } from './api'
import { ExampleFields, isJsonObject, readExampleFields, stringifyObject } from './ExampleFields'
import { refreshDatasets } from './queries'

export type ExampleAction = { type: 'append' } | { type: 'edit' | 'remove'; example: Example }
type ExampleWrite = { type: 'append'; examples: ExampleInput[] }
  | { type: 'edit'; exampleId: number; changes: Partial<ExampleInput> }
  | { type: 'remove'; exampleId: number }

function readBatch(text: string): ExampleInput[] {
  let value: unknown
  try { value = JSON.parse(text) } catch { throw new Error('样本列表的 JSON 格式不正确。') }
  if (!Array.isArray(value) || value.length < 1 || value.length > 10_000) {
    throw new Error('请提供包含 1–10,000 条样本的 JSON 数组。')
  }
  return value.map((sample: unknown, index) => {
    if (!isJsonObject(sample) || !isJsonObject(sample.input) || !isJsonObject(sample.output) ||
      ('metadata' in sample && !isJsonObject(sample.metadata))) {
      throw new Error(`第 ${index + 1} 条样本的 input、output 和可选的 metadata 必须是 JSON 对象。`)
    }
    return sample as ExampleInput
  })
}

export function DatasetExampleDialog({ userId, datasetId, action, onClose, onSaved }: {
  userId: number; datasetId: number; action: ExampleAction; onClose: () => void
  onSaved: (message: string) => void
}) {
  const client = useQueryClient()
  const [batch, setBatch] = useState(false)
  const [localError, setLocalError] = useState('')
  const example = action.type === 'append' ? undefined : action.example
  const initial = {
    input: stringifyObject(example?.input), output: stringifyObject(example?.output), metadata: stringifyObject(example?.metadata),
  }
  const mutation = useMutation({
    mutationFn: async (write: ExampleWrite) => {
      if (write.type === 'append') {
        const result = await appendExamples(datasetId, write.examples)
        return `已追加 ${result.example_ids.length} 条样本。`
      }
      if (write.type === 'edit') {
        await updateExample(datasetId, write.exampleId, write.changes)
        return `已更新样本 #${write.exampleId}。`
      }
      await removeExample(datasetId, write.exampleId)
      return `已移除样本 #${write.exampleId}。`
    },
    onSuccess: (message) => {
      refreshDatasets(client, userId, datasetId)
      onSaved(message)
    },
  })

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (mutation.isPending) return
    setLocalError('')
    if (action.type === 'remove') { mutation.mutate({ type: 'remove', exampleId: action.example.example_id }); return }
    const form = new FormData(event.currentTarget)
    try {
      const changes = readExampleFields(form, action.type === 'edit' ? initial : undefined)
      if (action.type === 'edit') {
        if (!Object.keys(changes).length) { onClose(); return }
        mutation.mutate({ type: 'edit', exampleId: action.example.example_id, changes })
      } else {
        const examples = batch ? readBatch(String(form.get('examples'))) : [{
          input: changes.input ?? {}, output: changes.output ?? {}, metadata: changes.metadata,
        }]
        mutation.mutate({ type: 'append', examples })
      }
    } catch (error) {
      setLocalError(error instanceof Error ? error.message : '无法读取样本。')
    }
  }

  const label = action.type === 'append' ? '添加样本' : `${action.type === 'edit' ? '编辑' : '移除'}样本 #${action.example.example_id}`
  return <Dialog title={label} onClose={onClose} busy={mutation.isPending}>
    <form className="dialog-body dialog-form" onSubmit={submit}>
      {action.type === 'append' ? <label className="field">添加方式<select value={batch ? 'batch' : 'single'} disabled={mutation.isPending}
        onChange={(event) => { setBatch(event.target.value === 'batch'); setLocalError(''); mutation.reset() }}>
        <option value="single">添加一条</option><option value="batch">粘贴 JSON 批量添加</option>
      </select></label> : null}
      {action.type === 'remove' ? <p>此样本将从最新版本移除。历史版本和已创建的 Run 仍可查看它。</p> : <>
        {batch ? <label className="field">样本列表
          <textarea className="dataset-json" name="examples" rows={9} spellCheck={false} required
            placeholder={'[{"input": {}, "output": {}, "metadata": {}}]'} disabled={mutation.isPending} />
        </label> : <ExampleFields initial={initial} disabled={mutation.isPending} />}
      </>}
      {localError || mutation.error ? <p className="error-message" role="alert">{localError || errorMessage(mutation.error)}</p> : null}
      <div className="dialog-actions">
        <button className="button" type="button" onClick={onClose} disabled={mutation.isPending}>取消</button>
        <button className={action.type === 'remove' ? 'button danger' : 'button button-primary'} disabled={mutation.isPending}>
          {mutation.isPending ? '提交中…' : action.type === 'remove' ? '确认移除' : action.type === 'edit' ? '保存' : '添加'}
        </button>
      </div>
    </form>
  </Dialog>
}
