import { describe, expect, it } from 'vitest'
import {
  buildTimeline,
  calcOutputTps,
  formatModelStat,
  formatTps,
  modelCallTitle,
  outputTokens,
  type ConversationMessage,
  type ModelCall,
} from './conversations'

function msg(id: string, run: string, role: 'user' | 'assistant'): ConversationMessage {
  return { message_id: id, run_id: run, role, content: id, reply_type: null, data: null, error_code: null, created_at: '' }
}

function call(id: string, run: string, extra: Partial<ModelCall> = {}): ModelCall {
  return {
    call_id: id, run_id: run, node_name: 'understand', provider: 'p', model: 'm', messages: [],
    output_text: null, parsed: null, usage: null, status: 'ok', error_summary: null,
    duration_ms: null, ttft_ms: null, created_at: '', ...extra,
  }
}

describe('buildTimeline', () => {
  it('模型调用排在所属运行的员工消息之后', () => {
    const items = buildTimeline({
      messages: [msg('u1', 'r1', 'user'), msg('a1', 'r1', 'assistant'), msg('u2', 'r2', 'user'), msg('a2', 'r2', 'assistant')],
      model_calls: [call('c2', 'r2'), call('c1', 'r1')],
    })
    expect(items.map((i) => i.key)).toEqual(['u1', 'c1', 'a1', 'u2', 'c2', 'a2'])
  })

  it('没有对应员工消息的模型调用放在最后，不丢失', () => {
    const items = buildTimeline({ messages: [msg('u1', 'r1', 'user')], model_calls: [call('cx', 'rx')] })
    expect(items.map((i) => i.key)).toEqual(['u1', 'cx'])
  })
})

describe('modelCallTitle', () => {
  it('子 Agent 用称呼，缺省回退类型或「子任务」', () => {
    expect(modelCallTitle(call('c', 'r', {
      call_kind: 'subagent', subagent_label: '表格工人', provider: 'deepseek', model: 'v3',
    }))).toBe('子 Agent · 表格工人 · deepseek / v3')
    expect(modelCallTitle(call('c', 'r', { call_kind: 'subagent', subagent_type: 'sheet' }))).toBe('子 Agent · sheet · p / m')
    expect(modelCallTitle(call('c', 'r', { call_kind: 'subagent' }))).toBe('子 Agent · 子任务 · p / m')
    expect(modelCallTitle(call('c', 'r'))).toBe('模型调用 · p / m')
  })
})

describe('model call latency stats', () => {
  it('outputTokens 兼容两套键', () => {
    expect(outputTokens({ completion_tokens: 10 })).toBe(10)
    expect(outputTokens({ output_tokens: 8 })).toBe(8)
    expect(outputTokens({ prompt_tokens: 3 })).toBeNull()
    expect(outputTokens(null)).toBeNull()
  })

  it('calcOutputTps 扣 TTFT', () => {
    expect(calcOutputTps(5000, 1000, { completion_tokens: 40 })).toBe(10)
    expect(calcOutputTps(5000, null, { completion_tokens: 40 })).toBeNull()
    expect(calcOutputTps(1000, 1000, { completion_tokens: 40 })).toBeNull()
    expect(calcOutputTps(5000, 1000, { completion_tokens: 0 })).toBeNull()
  })

  it('缺数据显示破折号', () => {
    expect(formatModelStat(null)).toBe('—')
    expect(formatModelStat(4490)).toBe('4.49 s')
    expect(formatTps(null)).toBe('—')
    expect(formatTps(45.26)).toBe('45.3 tok/s')
  })
})