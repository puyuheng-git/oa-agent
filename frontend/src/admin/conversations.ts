import { formatDuration } from './runs'

export interface ConversationMessage {
  message_id: string
  run_id: string
  role: 'user' | 'assistant'
  content: string
  reply_type: string | null
  data: unknown
  error_code: string | null
  created_at: string
}

export interface ModelCall {
  call_id: string
  run_id: string
  node_name: string
  provider: string
  model: string
  messages: { role: string; content: string }[]
  output_text: string | null
  parsed: unknown
  usage: Record<string, unknown> | null
  status: string
  error_summary: string | null
  duration_ms: number | null
  ttft_ms: number | null
  call_kind?: string | null
  subagent_label?: string | null
  subagent_type?: string | null
  subagent_id?: string | null
  created_at: string
}

/** 完整对话里模型调用折叠标题：子 Agent 带称呼，其余仍是「模型调用」。 */
export function modelCallTitle(call: Pick<ModelCall, 'call_kind' | 'subagent_label' | 'subagent_type' | 'provider' | 'model'>): string {
  const tail = `${call.provider} / ${call.model}`
  if (call.call_kind === 'subagent') {
    const who = call.subagent_label || call.subagent_type || '子任务'
    return `子 Agent · ${who} · ${tail}`
  }
  return `模型调用 · ${tail}`
}

export interface ThreadDetail {
  thread_id: string
  oa: string
  channel: string
  messages: ConversationMessage[]
  model_calls: ModelCall[]
  run_status: Record<string, string>
}

export type TimelineItem =
  | { kind: 'message'; key: string; message: ConversationMessage }
  | { kind: 'model'; key: string; call: ModelCall }

/** 按对话顺序排列，模型调用插在它所属运行的员工消息之后。 */
export function buildTimeline(detail: Pick<ThreadDetail, 'messages' | 'model_calls'>): TimelineItem[] {
  const callsByRun = new Map<string, ModelCall[]>()
  for (const c of detail.model_calls) {
    const list = callsByRun.get(c.run_id) ?? []
    list.push(c)
    callsByRun.set(c.run_id, list)
  }
  const items: TimelineItem[] = []
  for (const m of detail.messages) {
    items.push({ kind: 'message', key: m.message_id, message: m })
    if (m.role === 'user') {
      for (const c of callsByRun.get(m.run_id) ?? []) items.push({ kind: 'model', key: c.call_id, call: c })
      callsByRun.delete(m.run_id)
    }
  }
  for (const rest of callsByRun.values()) {
    for (const c of rest) items.push({ kind: 'model', key: c.call_id, call: c })
  }
  return items
}

export const ROLE_LABELS: Record<string, string> = { system: '系统提示词', human: '员工输入', ai: '模型', user: '员工' }

export function outputTokens(usage: Record<string, unknown> | null | undefined): number | null {
  if (!usage) return null
  const raw = usage.completion_tokens ?? usage.output_tokens
  const n = typeof raw === 'number' ? raw : Number(raw)
  if (!Number.isFinite(n) || n <= 0) return null
  return n
}

export function calcOutputTps(
  durationMs: number | null | undefined,
  ttftMs: number | null | undefined,
  usage: Record<string, unknown> | null | undefined,
): number | null {
  if (durationMs == null || ttftMs == null) return null
  const tokens = outputTokens(usage)
  if (tokens == null) return null
  const genMs = durationMs - ttftMs
  if (genMs <= 0) return null
  return tokens / (genMs / 1000)
}

export function formatModelStat(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—'
  return formatDuration(ms)
}

export function formatTps(tps: number | null | undefined): string {
  if (tps === null || tps === undefined || !Number.isFinite(tps)) return '—'
  return `${tps.toFixed(1)} tok/s`
}
