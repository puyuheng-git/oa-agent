// describe 返回的形参 → SchemaNode（供 Export 向导预填）

import { normalizeNode, type SchemaNode } from './schemaTree'

export type DescribeParam = {
  type?: string
  label?: string
  required?: boolean
  description?: string
  default?: unknown
  enum?: unknown[]
  properties?: Record<string, unknown>
  items?: unknown
}

/** describe 原始参数 → SchemaNode；显式 properties/enum 优先于 default 推断。 */
export function wizardNodeFromDescribe(p: DescribeParam): SchemaNode {
  const raw: Record<string, unknown> = {
    type: p.type || 'string',
    label: p.label || '',
    required: !!p.required,
    description: p.description || '',
  }
  if (Array.isArray(p.enum) && p.enum.length) {
    raw.enum = p.enum
  }
  if (p.items !== undefined) {
    raw.items = p.items
  }
  // 后端袋内推断：显式 properties 优先，勿被 default 覆盖
  if (p.properties && typeof p.properties === 'object' && !Array.isArray(p.properties)) {
    raw.type = raw.type === 'array' ? 'object' : raw.type
    if (raw.type !== 'object') raw.type = 'object'
    raw.properties = p.properties
    if (p.default !== undefined && p.default !== null && raw.type !== 'object') {
      raw.default = p.default
    }
    return normalizeNode(raw)
  }

  const def = p.default
  // PHP 关联数组常被反射成 array：列表默认值保留 array；无结构 assoc 按自由 object
  if (raw.type === 'array' && !p.items) {
    if (Array.isArray(def)) {
      const first = def[0]
      const itemType =
        typeof first === 'number'
          ? (Number.isInteger(first) ? 'integer' : 'number')
          : typeof first === 'boolean'
            ? 'boolean'
            : 'string'
      raw.items = { type: itemType }
      raw.default = def
    } else {
      raw.type = 'object'
    }
  }
  if (raw.type === 'object' && def && typeof def === 'object' && !Array.isArray(def)) {
    const props: Record<string, unknown> = {}
    for (const [k, v] of Object.entries(def as Record<string, unknown>)) {
      const t =
        typeof v === 'number'
          ? (Number.isInteger(v) ? 'integer' : 'number')
          : typeof v === 'boolean'
            ? 'boolean'
            : 'string'
      props[k] = { type: t, default: v }
    }
    raw.properties = props
  } else if (def !== undefined && def !== null && raw.type !== 'object') {
    raw.default = def
  }
  return normalizeNode(raw)
}
