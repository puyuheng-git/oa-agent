## Context

主对话图在 `understand` 首轮对含 `OA_PAGE_SNAPSHOT_V1` 的消息自动 `maybe_auto_spawn_page`，完整 page 子 Agent 与主 Agent 串行；主模型 human 仍携带整页快照，与子结论双份入模。子 Agent 有 `MAX_PARALLEL=2` 但 `spawn_and_run` 同步阻塞。已有 `context_budget.fit_messages` 只做窗口压缩。权威叙事见 `docs/superpowers/specs/2026-12-10-agent-material-orchestrator-design.md`。

## Goals / Non-Goals

**Goals:**

- Ready Context View：分区材料、主侧无 raw 快照、禁止摘要+全文双份
- page L0→L1→L2 分级；默认不上一轮重 reasoning L2
- Material Orchestrator：材料 DAG（并行、超时、降级、进度）
- Fan-out Scheduler：`spawn_batch`/`await`、依赖、并行度、超时、取消；与材料槽共享全局并发
- 分阶段 P0–P3 可开关回滚

**Non-Goals:**

- 精确 tokenizer、前端 token 条
- 子 Agent 嵌套、云隔离、独立微服务
- 整图纯 DAG 替代 ReAct / Domain 路由
- 改 OA/Service 业务接口；chat 壳进度 UI 可二期

## Decisions

1. **混合控制面（方案 2）**  
   材料准备走 Orchestrator；探索类由主 Agent 按需 fan-out。相对「只剥快照」治本；相对「全图编排中心」保留 ReAct/确认卡。

2. **Ready Context View 在 `fit_messages` 之前组装**  
   从源头减负；budget 仍作最后保险。每条材料 `material_id` + `kind` + `digest` + 可选 `blob_ref`。

3. **page 三级默认停在 L1**  
   L0 规则摘录 → L1 小模型短输出 → L2 现有 page 子循环。自动 L2 每 run 至多一次。

4. **进程内线程池 Scheduler**  
   与 `sheet_agents` 同档；不新开服务。失败降级串行并打点 `scheduler_degraded`。

5. **工具演进而非替换**  
   保留 `subagent_spawn/message/destroy`；新增 `subagent_spawn_batch`、`subagent_await`。page 默认不进 batch。

6. **统一全局并行槽**  
   材料任务与探索任务共享并发上限，避免双轨打满模型配额。

7. **配置开关**  
   `page_tier_enabled` / `scheduler_enabled` 等进发布配置；首期可不加新 DB 表。

## Risks / Trade-offs

- [L0/L1 丢关键列] → 升阶偏保守；主 Agent 可按 `material_id` 加深或显式 L2  
- [并行打满配额] → 全局槽 + 可配置上限 + 超时  
- [与 ReAct/确认卡纠缠] → Orchestrator 不终答、不写；Scheduler 只读、禁止嵌套  
- [范围过大] → 严格 P0→P3；每阶段可关配置回滚  
- [降级串行掩盖故障] → 必须打点 `scheduler_degraded`，验收看比率

## Migration Plan

1. **P0**：View + 剥快照 + Material 骨架 + 默认 L0→L1（L2 可配）  
2. **P1**：升阶规则、L1 模型绑定、附件进 View  
3. **P2**：batch/await、线程池、超时/取消  
4. **P3**：材料 DAG 强化与调度可观测（**已实现**：DAG 并行/超时降级、`material_progress` / `scheduler_progress` / `scheduler_degraded` 稳定 metadata；admin 批次延迟聚合留 4.3 可选）  
5. **回滚**：关 `page_tier_enabled` / `scheduler_enabled`；保留旧单 spawn 路径

### 实现状态（2026-12-10）

| 阶段 | 状态 |
|------|------|
| P0 Ready Context View + 剥快照 | 已落地 |
| P1 分阶 / 附件 / 升阶 | 已落地 |
| P2 Fan-out batch/await | 已落地 |
| P3 可观测 + 契约文档 | 已落地（4.3 stats 钩子待选做） |

## Open Questions

- L1 默认绑定哪条 `llm_model_id`（发布环境需指定快/小模型）——实现 P1 前由管理员选定  
- chat 壳是否展示 `material_progress`——默认二期，Agent 事件先落库即可
