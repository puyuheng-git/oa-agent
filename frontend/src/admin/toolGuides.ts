/** 内置 Tool 实现说明（与后端 builtin_guide 对齐；接口未返回 guide 时作兜底）。 */
import type { ToolDetail, ToolGuide } from './ops'

type Param = NonNullable<ToolGuide['model_params']>[string]

function p(label: string, description = '', extra: Partial<Param> = {}): Param {
  return { type: 'string', label, description, ...extra }
}

const BUILTIN: Record<string, ToolGuide> = {
  'sys.time': {
    kind: 'builtin', builtin_id: 'sys.time', summary: '当前时间 / 时区', risk_level: 'low',
    runtime: 'BuiltinRuntime（进程内）',
    how: '在 Agent 进程内取当前时刻，按 IANA 时区格式化后返回。不访问 OA、不访问外网。',
    constraints: ['缺省时区 Asia/Shanghai', '结果经不可信数据围栏后回图'],
    model_params: { timezone: p('时区', 'IANA 时区名，如 Asia/Shanghai；缺省为平台默认时区') },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.calc': {
    kind: 'builtin', builtin_id: 'sys.calc', summary: '安全表达式计算', risk_level: 'low',
    runtime: 'BuiltinRuntime（进程内）',
    how: '用 AST 解析表达式，只允许数字与 + - * / // % ** 和括号，禁止函数调用、属性访问与变量名。',
    constraints: ['表达式最长 200 字符', '指数绝对值 ≤ 64', '结果绝对值有上限，防溢出'],
    model_params: { expression: p('表达式', '只支持数字与 + - * / // % ** 括号，如 (3+4)*2', { required: true }) },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.export': {
    kind: 'builtin', builtin_id: 'sys.export', summary: '导出文件并返回下载票据', risk_level: 'medium',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true,
    how: '把文本或表格写入本机/OSS；支持 xlsx/csv/html/md/json/txt。',
    constraints: ['内容体积有上限', '可用 format 或扩展名选格式', '文件名经清洗，禁止路径穿越'],
    model_params: {
      content: p('内容', '要导出的文本'),
      filename: p('文件名'),
      format: p('格式', 'xlsx/csv/html/md/json/txt'),
    },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.export_bundle': {
    kind: 'builtin', builtin_id: 'sys.export_bundle', summary: '打包多个文件为 zip', risk_level: 'medium',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true,
    how: '多个内容编码后打成 zip，登记一条下载票据。',
    constraints: ['最多 20 个文件', '单包体积有上限'],
    model_params: { files: p('文件列表', '[{filename,format,content}]', { required: true }), filename: p('zip 名') },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.sheet_profile': {
    kind: 'builtin', builtin_id: 'sys.sheet_profile', summary: '已索引表格 schema/样例', risk_level: 'low',
    runtime: 'BuiltinRuntime（进程内）',
    how: '读取上传表格异步索引的列、行数与样例。',
    constraints: ['仅本人上传', 'xlsx/xls/csv'],
    model_params: { file_id: p('附件 file_id', '', { required: true }) },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.sheet_query': {
    kind: 'builtin', builtin_id: 'sys.sheet_query', summary: '只读 SQL 查询已索引表格', risk_level: 'medium',
    runtime: 'BuiltinRuntime（进程内）',
    how: '对 DuckDB/Parquet 视图执行单条 SELECT，限行返回。',
    constraints: ['仅本人上传且索引 ready', '禁止写语句'],
    model_params: {
      file_id: p('附件 file_id', '', { required: true }),
      sql: p('SQL', 'SELECT ... FROM s_<sheet>', { required: true }),
    },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.memory': {
    kind: 'builtin', builtin_id: 'sys.memory', summary: '员工长期记忆', risk_level: 'medium',
    runtime: 'BuiltinRuntime（进程内）',
    how: '读写本系统 agent_employee_memory 表中的「当前员工」记忆；oa 只取服务端会话，模型无法指定他人。',
    constraints: ['仅拒绝身份证号/手机号/银行卡等高敏写入', '条数有上限', '与对话里「请记住」走同一套领域服务'],
    model_params: {
      action: p('操作', 'add 记住 / list 列出 / forget 忘记', { enum: ['add', 'list', 'forget'] }),
      text: p('内容', 'add 时为要记住的内容；forget 时为要忘记的内容关键字'),
      kind: p('类别'),
    },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.cron': {
    kind: 'builtin', builtin_id: 'sys.cron', summary: '定时触发已发布的流程或任务模板', risk_level: 'high',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true, default_enabled: false,
    how: '只在 KV 中登记「已发布 workflow 名 + cron 表达式」，本期不真正调度执行命令或脚本。',
    constraints: ['默认停用，须管理员启用', '必须配置 sandbox_policy', 'workflow 名须符合白名单字符集'],
    default_sandbox_policy: { cron_max_jobs: 20 },
    model_params: {
      action: p('操作', 'list / add / remove'), workflow: p('流程'), cron: p('cron 表达式'), job_id: p('任务 ID'),
    },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.http': {
    kind: 'builtin', builtin_id: 'sys.http', summary: '受控 HTTP 请求', risk_level: 'high',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true, default_enabled: false,
    how: '由 Agent 发起外呼 HTTP；主机须命中 Tool 沙箱或全局 runtime.http_allow_hosts；默认不跟随重定向，不带员工 Authorization。',
    constraints: ['默认停用', '无沙箱策略则调用失败（SANDBOX_REQUIRED）', '响应体限字节；HTML 会做诱导内容清洗'],
    default_sandbox_policy: { http_allow_hosts: [], http_methods: ['GET'], http_max_response_bytes: 65536 },
    model_params: { url: p('URL', '', { required: true }), method: p('方法') },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.web_search': {
    kind: 'builtin', builtin_id: 'sys.web_search', summary: '网络搜索', risk_level: 'high',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true, default_enabled: false,
    how: '调用已配置的搜索供应商 API；密钥只从 Vault 读取，不进入结果与错误信息。',
    constraints: ['默认停用', '须有 sandbox_policy', '返回条数有上限'],
    default_sandbox_policy: { search_max_results: 5 },
    model_params: { query: p('搜索词', '', { required: true }) },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.fs_read': {
    kind: 'builtin', builtin_id: 'sys.fs_read', summary: '沙箱内读文件', risk_level: 'high',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true, default_enabled: false,
    how: '只读 data/sandbox/{tenant}/ 下相对路径；resolve 后复核仍在沙箱根内，禁止 .. 穿越。',
    constraints: ['默认停用', '须有 sandbox_policy', '读取字节上限可配'],
    default_sandbox_policy: { fs_root: 'sandbox', fs_max_read_bytes: 65536 },
    model_params: { path: p('沙箱内路径', '', { required: true }) },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.fs_write': {
    kind: 'builtin', builtin_id: 'sys.fs_write', summary: '沙箱内写文件', risk_level: 'high',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true, default_enabled: false,
    how: '只写 data/sandbox/{tenant}/ 下相对路径；同样做路径规范化与沙箱根校验。',
    constraints: ['默认停用', '须有 sandbox_policy', '写入体积有上限'],
    default_sandbox_policy: { fs_root: 'sandbox' },
    model_params: {
      path: p('沙箱内路径', '', { required: true }),
      content: p('内容', '', { required: true }),
    },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
  'sys.script': {
    kind: 'builtin', builtin_id: 'sys.script', summary: '在沙箱中执行模型编写的 Python / Node 脚本',
    risk_level: 'high',
    runtime: 'BuiltinRuntime（进程内）', needs_sandbox: true, default_enabled: true,
    how: '把模型给出的源码写入租户/员工沙箱 run 目录后，用本机 Python 或 Node 执行；PATH 仅含解释器目录，默认禁网。',
    constraints: ['须有 sandbox_policy', '仅允许 python / node', '源码与输出体积、超时有上限', '本机未安装对应解释器时调用失败'],
    default_sandbox_policy: {
      script_timeout_seconds: 60,
      script_max_output_bytes: 262144,
      script_max_code_bytes: 65536,
      script_interpreters: ['python', 'node'],
    },
    model_params: {
      language: p('语言', 'python 或 node', { required: true, enum: ['python', 'node', 'py', 'js', 'javascript'] }),
      code: p('源码', '完整脚本正文', { required: true }),
      argv: p('参数', '空格分隔的命令行参数，可选'),
      stdin: p('标准输入', '可选文本'),
    },
    result: { kind: 'text', fields: ['text'], note: '执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。' },
    edit_hint: '实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。',
  },
}

function builtinIdOf(detail: ToolDetail): string | null {
  if (detail.builtin_id) return detail.builtin_id
  if (detail.guide?.builtin_id) return detail.guide.builtin_id
  const name = detail.name || ''
  if (name.startsWith('builtin.')) return `sys.${name.slice('builtin.'.length)}`
  return null
}

/** 优先用接口 guide；内置 / MCP / OA 均保证有可读说明。 */
export function resolveToolGuide(detail: ToolDetail | null): ToolGuide | null {
  if (!detail) return null
  if (detail.guide?.how) {
    const g = { ...detail.guide }
    if (!g.sandbox_policy && detail.sandbox_policy) g.sandbox_policy = detail.sandbox_policy
    return g
  }
  const kind = detail.kind || 'office'
  if (kind === 'builtin') {
    const id = builtinIdOf(detail)
    const base = (id && BUILTIN[id]) || {
      kind: 'builtin' as const,
      builtin_id: id || undefined,
      summary: detail.summary || '',
      runtime: 'BuiltinRuntime（进程内）',
      how: '内置工具由 Agent 进程 BuiltinRuntime 执行；具体算法见代码目录 builtin_catalog / builtin_runtime。',
      constraints: ['后台不能改实现代码', '可用启停与 Skill 绑定控制是否开放'],
      edit_hint: '请用列表里的启停开关。',
      result: { kind: 'text', fields: ['text'] },
    }
    return {
      ...base,
      summary: detail.summary || base.summary,
      sandbox_policy: detail.sandbox_policy || base.sandbox_policy || base.default_sandbox_policy || null,
      risk_level: detail.risk_level || base.risk_level,
    }
  }
  if (kind === 'mcp') {
    const schema = detail.current_schema || {}
    const mcp = (schema.mcp || {}) as Record<string, unknown>
    return {
      kind: 'mcp',
      summary: detail.summary || String(schema.summary || schema.description || ''),
      runtime: 'McpRuntime（出站 MCP）',
      how: '定义来自 MCP 服务器 tools/list 同步。调用时由 McpRuntime 按连接配置向远端 tools/call；结果围栏为文本块回图。',
      constraints: [
        '不能在本页改远端工具参数定义；请到「MCP 连接」改配置并重新同步',
        '默认停用，须管理员启用后才可注册到运行时',
        '员工身份不会自动注入到 MCP 参数（与 OA Tool 不同）',
      ],
      mcp_tool_name: detail.mcp_tool_name || (mcp.tool as string) || null,
      description: typeof schema.description === 'string' ? schema.description : null,
      model_params: (schema.model_params as ToolGuide['model_params']) || {},
      input_schema: (mcp.input_schema as Record<string, unknown>) || null,
      result: { kind: 'text', fields: ['text'], note: 'MCP 原始返回会围栏为 text，不走 OA 字段白名单。' },
      edit_hint: '实现在远端 MCP 服务；本系统只同步清单与启停。',
    }
  }
  const schema = detail.current_schema || {}
  if (kind === 'open_oa_invoke') {
    return {
      kind: 'open_oa_invoke',
      summary: detail.summary || String(schema.summary || ''),
      runtime: 'OpenOaClient POST /agent/invoke',
      how: '调用时由 ToolExecutor 以员工 token POST open-oa /agent/invoke，固定转发 invoke_service / invoke_method 到 Service ANew；身份由 open-oa 从 token 解析并强制本人。',
      constraints: [
        '模型不可改 service/method，不可伪造 oa',
        '参数与返回字段以 catalog 契约为准，可再从清单覆盖导入',
        '写操作须确认 + Idempotency-Key（高风险默认不启用）',
      ],
      http: {
        method: 'POST',
        path: (schema.path as string) || '/agent/invoke',
        upstream: (schema.upstream as string) || 'open_oa',
        timeout_seconds: schema.timeout_seconds as number | undefined,
        invoke_service: (schema.invoke_service as string) || null,
        invoke_method: (schema.invoke_method as string) || null,
      },
      model_params: (schema.model_params as ToolGuide['model_params']) || {},
      result: (schema.result as Record<string, unknown>) || {},
      edit_hint: '请用「接入 Export 向导」覆盖更新，或用启停开关。',
    }
  }
  return {
    kind: 'office',
    summary: detail.summary || String(schema.summary || ''),
    runtime: '业务上游 HTTP（员工 token）',
    how: '调用时由 ToolExecutor 用员工会话里的 OA token，向所选业务上游发 HTTP；路径只存相对 path。业务授权在上游 / Service，本系统不访问 OA 业务库。',
    constraints: [
      '身份字段由服务端注入，模型不可伪造 oa / token',
      '只允许契约内 method + path + 参数白名单',
      '结果按 result.fields 白名单回图',
    ],
    http: {
      method: detail.method || (schema.method as string) || null,
      path: detail.path || (schema.path as string) || null,
      upstream: detail.upstream || (schema.upstream as string) || 'office',
      timeout_seconds: schema.timeout_seconds as number | undefined,
    },
    model_params: (schema.model_params as ToolGuide['model_params']) || {},
    result: (schema.result as Record<string, unknown>) || {},
    edit_hint: '可在本页编辑 method/path/参数与结果字段，并走版本激活。',
  }
}
