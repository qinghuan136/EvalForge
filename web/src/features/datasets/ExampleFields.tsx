import type { ExampleInput, JsonObject } from './api'

const fields = [['input', '请求输入'], ['output', '参考输出'], ['metadata', '样本元数据']] as const
export type ExampleText = Partial<Record<keyof ExampleInput, string>>

export function isJsonObject(value: unknown): value is JsonObject {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function stringifyObject(value: unknown) {
  return JSON.stringify(value, null, 2) ?? '{}'
}

export function readObject(text: string, label: string) {
  let value: unknown
  try { value = JSON.parse(text) } catch { throw new Error(`${label}的 JSON 格式不正确。`) }
  if (!isJsonObject(value)) throw new Error(`${label}必须是 JSON 对象。`)
  return value
}

export function readExampleFields(form: FormData, unchanged?: ExampleText) {
  const result: Partial<ExampleInput> = {}
  for (const [name, label] of fields) {
    const entered = form.get(name)
    if (typeof entered === 'string' && entered !== unchanged?.[name]) result[name] = readObject(entered, label)
  }
  return result
}

export function ExampleFields({ initial, includeMetadata = true, disabled }: {
  initial: ExampleText; includeMetadata?: boolean; disabled: boolean
}) {
  return (includeMetadata ? fields : fields.slice(0, 2)).map(([name, label]) => (
    <label className="field" key={name}>{label}
      <textarea className="dataset-json" name={name} defaultValue={initial[name] ?? '{}'} rows={4} spellCheck={false} disabled={disabled} />
    </label>
  ))
}
