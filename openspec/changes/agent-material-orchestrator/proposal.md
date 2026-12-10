## Why

带页面快照的常见问答经常要数分钟：page 子 Agent 与主 Agent 串行重推理，且整页快照与摘要双份进入主模型。现有 context_budget 只能做窗口压缩，无法从源头消除重复材料与错误编排。需要长期的材料编排 + 并行控制面，而不是再打补丁式剥字段。

## What Changes

- 新增 **Material Orchestrator**：understand 前按 DAG 准备材料（page 分级 L0→L1→L2、附件摘要），产出 **Ready Context View**。
- 主模型输入契约：员工 human **不含** raw `OA_PAGE_SNAPSHOT_V1`；主侧只见 page/附件 digest；全文留 blob/`material_id`。
- page 默认廉价摘要，复杂页再升全量 page 子 Agent；`maybe_auto_spawn_page` 迁入该流水线。
- 新增 **Task Fan-out Scheduler** 与 `subagent_spawn_batch` / `subagent_await`（依赖、并行度、超时、取消）；保留现有单实例 `subagent_*`。
- 材料准备与探索任务共享全局并行槽；失败可降级串行。
- 发布配置增加 page 分级与调度开关（可回滚）。
- Non-goals：精确 tokenizer、子 Agent 嵌套、云隔离/微服务调度、整图纯 DAG 化、改 OA/Service 业务接口。

## Capabilities

### New Capabilities

- `ready-context-view`: 分区材料视图与主模型输入契约（不重复、可按 material_id 引用）
- `page-tier-pipeline`: 页面快照 L0/L1/L2 分级与升阶规则
- `material-orchestrator`: 材料准备 DAG（并行、超时、降级组装、进度事件）
- `subagent-fanout-scheduler`: 主 Agent 只读子任务 batch 并行调度（依赖/超时/取消）

### Modified Capabilities

- （无已归档主 specs 需 delta；行为相对现状的增量记入上述新 capability）

## Impact

- **oa-langGraph**：`runtime/subagents/*`、新建 material/orchestrator/scheduler 模块、`oa_assistant` understand 入口、`builtin_catalog`/`builtin_runtime`、`releases` 配置、观测事件与测试
- **oa-agent-chat**：首期可不改；若需展示 `material_progress` / batch 进度再跟
- 回滚：配置关闭 `page_tier_enabled` / `scheduler_enabled` 可退回接近现网行为
