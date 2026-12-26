import { Cloud, RefreshCw } from 'lucide-react'
import { useLoad } from './api'
import { Badge, Load, Metrics } from './ui'

type Service = {
  configured: boolean
  enabled: boolean
  scope: string
  default_model: string
  models: string[]
  budget_cny: number | null
  remaining_cny: number | null
  reserved_cny: number | null
  estimated_cny: number | null
  reason: string | null
}

export const modelNames: Record<string, string> = {
  'deepseek-flash': 'DeepSeek Flash',
  'deepseek-v4-pro': 'DeepSeek V4 Pro',
}
export const modelName = (model?: string) => (model ? modelNames[model] || model : '—')
export function cny(value?: number | null) {
  if (value == null || !Number.isFinite(Number(value))) return '—'
  const amount = Number(value)
  if (amount > 0 && amount < 0.000001) return '< ¥0.000001'
  return '¥' + amount.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 6 })
}

export function useGeneration() {
  const state = useLoad<Service>('/generation/status')
  const service = state.data
  const models = Object.keys(modelNames).filter((key) => service?.models?.includes(key))
  const available = !!(
    service?.configured &&
    service.enabled &&
    service.scope === 'synthetic_only' &&
    models.length &&
    Number(service.remaining_cny) > 0
  )
  const reason = state.loading
    ? '正在查询 DeepSeek 状态'
    : state.error
      ? '暂时无法核实 DeepSeek 状态'
      : service?.reason ||
        (!service?.configured
          ? 'DeepSeek 尚未配置'
          : service.remaining_cny === 0
            ? 'DeepSeek 可用预算已耗尽'
            : 'DeepSeek 调用已关闭')
  return { ...state, available, reason, models }
}

export function GenerationService() {
  const generation = useGeneration()
  const service = generation.data
  return (
    <section className="panel stack">
      <div className="between">
        <div className="actions">
          <Cloud />
          <h2>DeepSeek 官方 API</h2>
          <Badge value={generation.available ? 'enabled' : 'inactive'}>
            {generation.loading ? '检查中' : generation.available ? '仅合成资料' : '不可调用'}
          </Badge>
        </div>
        <button className="ghost" disabled={generation.loading} onClick={generation.reload}>
          <RefreshCw /> 刷新状态
        </button>
      </div>
      <Load state={generation} />
      {service && (
        <>
          <div>
            <p>
              {generation.available
                ? '问答默认在本地运行。选择外部模型后，仅发送提炼后的任务、已审核的合成事实和必要模拟值。'
                : generation.reason}
            </p>
            <small>
              {service.configured ? '服务端已配置' : '服务端未配置'} · 模型登记{' '}
              {generation.models.map(modelName).join('、') || '—'} · 默认模型{' '}
              {modelName(service.default_model)}
            </small>
          </div>
          <Metrics
            items={[
              ['预算上限', cny(service.budget_cny)],
              ['已用估算', cny(service.estimated_cny)],
              ['预留额度', cny(service.reserved_cny)],
              ['剩余可用', cny(service.remaining_cny)],
            ]}
          />
          <small>
            预留额度覆盖运行中和费用未决的请求。估算按价格上界计算，实际金额以服务商账单为准。— 表示尚无计量。
          </small>
        </>
      )}
    </section>
  )
}
