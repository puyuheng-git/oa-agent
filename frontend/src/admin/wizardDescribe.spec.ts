import { describe, expect, it } from 'vitest'
import { wizardNodeFromDescribe } from './wizardDescribe'

describe('wizardNodeFromDescribe', () => {
  it('passes through properties and enum from describe', () => {
    const node = wizardNodeFromDescribe({
      type: 'object',
      label: '参数',
      properties: {
        event_type: { type: 'string', required: true, enum: ['add', 'update'], label: '事件类型' },
      },
    })
    expect(node.type).toBe('object')
    expect(node.properties?.event_type?.enum).toEqual(['add', 'update'])
    expect(node.properties?.event_type?.required).toBe(true)
  })

  it('prefers explicit properties over default inference', () => {
    const node = wizardNodeFromDescribe({
      type: 'object',
      properties: { a: { type: 'integer', required: true } },
      default: { b: 'from-default' },
    })
    expect(node.properties?.a?.type).toBe('integer')
    expect(node.properties?.b).toBeUndefined()
  })
})
