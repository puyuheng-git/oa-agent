## Why

对照 Cursor Agent 控制面，当前 OA 助手 Skill 多为软提示、子 Agent 仅 `page|general`、无 Plan/Execute 闸、无动态 Todo、完成前缺少证据校验，复杂多步易幻觉与假完成。需要把「硬门禁 + 可验收执行」做成一等运行时能力。

## What Changes

- **Skill 硬门禁**：意图匹配后强制注入/加载 Skill 正文，未满足则拦截依赖该 Skill 的工具/脚本路径。
- **Plan / Execute 闸**：发布配置 `agent_mode`（`auto` | `plan_first` | `execute`）；多步/写路径先出计划，经既有 `user_confirm` 后再执行。
- **动态 Todo 状态**：Run state 维护可更新任务清单，进度 SSE 推送；完成前扫描未完成项。
- **完成前验证**：`respond` 前校验引用字段/数字/导出内容须来自本轮 observation；失败则 replan 或追问。
- **专精子 Agent 类型**：在现有 spawn/resume/destroy 上扩展类型（至少 `explore` / `sheet` / `verify`），独立 prompt、工具白名单、轮次与可选模型。
- Non-goals（本期不做）：租户/域/页面 Rules 分层引擎、后台长任务异步 worker 员工推送、子 Agent 嵌套、云端隔离执行、精确 tokenizer。

## Capabilities

### New Capabilities

- `skill-hard-gate`: Skill 匹配、强制注入与未加载拦截
- `agent-plan-gate`: Plan/Execute 模式与员工确认后执行
- `run-todo-state`: 运行内动态 Todo 与进度暴露
- `completion-verify`: 完成前证据校验与失败回环
- `subagent-specialized-types`: 专精子 Agent 类型契约与白名单

### Modified Capabilities

- （无主库 `openspec/specs/`；行为以本 change 新 capability 为准）

## Impact

- **oa-langGraph**：`runtime/graphs/oa_assistant.py`、`runtime/subagents/*`、`runtime/confirmation.py`、`observability/progress*`、`runtime/releases` / 发布默认配置、Skill 路由相关、测试
- **oa-agent-chat**：计划确认卡、Todo/进度展示（Agent API 就绪后跟进）
- 风险：Plan 闸增加一轮确认延迟；Skill 误匹配需可配置阈值与审计日志
