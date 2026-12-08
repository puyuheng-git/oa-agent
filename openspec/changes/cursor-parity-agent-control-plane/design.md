## Context

OA 助手已有：Skill 包目录 + `builtin.skill*`、子 Agent（`page|general`、并行上限 2、禁止嵌套）、`user_confirm` 确认令牌、ReAct 预算、进度 SSE、observation ledger。缺口在「控制面」：Skill 加载是软提示；无 Plan 闸；进度是固定四步而非动态 Todo；`respond` 前无证据硬校验；子类型过粗。

约束：业务数据仍只经已配置 HTTP 上游；写操作须确认；单 worker 兼容保留；双仓时 Agent API 先行。

## Goals / Non-Goals

**Goals:**
- Skill 匹配后强制正文入上下文或强制先 load，再放行依赖工具
- `agent_mode` 驱动 Plan → 确认 → Execute
- Run 内 Todo 可更新并进入进度通道
- `respond` 前 verify：引用/数字/导出须有本轮证据
- 扩展子 Agent 类型契约（prompt / allowlist / rounds / 可选模型）

**Non-Goals:**
- Rules 分层引擎、异步长任务推送、子 Agent 嵌套、云隔离、精确 tokenizer

## Decisions

1. **Skill Router 模块** `runtime/skill_gate.py`  
   - 输入：员工原文、附件标记、可用 `skill_packs`、发布阈值。  
   - 输出：`matched_packs[]`、`injected_content`、`blocked_tools`。  
   - 一期匹配：`description` / name / 配置 keywords 规则打分；命中分 ≥ 阈值则注入摘要或全文（受 context_budget）。  
   - 拦截：`builtin.skill_exec` / 包声明的危险工具在「未注入且未本轮 load」时拒绝并要求先 load。  
   - 保留 `/name` 与 `forced_skill_content` 为最高优先级直注。

2. **Plan 闸复用 Intervention**  
   - 发布默认 `agent_mode=auto`：单步只读直跑；多步（≥2）、写副作用、或显式 `plan_first` → 产出 `plan` payload（步骤摘要、工具名、风险），`issue` user_confirm；确认后 `Command(resume)` 继续。  
   - `execute`：跳过计划（仅管理员/调试）。  
   - 计划不执行写工具；确认过期走既有 expire。

3. **Todo 进图 State**  
   - `todos: list[{id,title,status,evidence?}]`，`status ∈ pending|in_progress|done|cancelled`。  
   - 模型决策 JSON 可带 `todo_ops`；服务端校验后写入 state。  
   - `progress` 增加 `todos` 字段；前端可选渲染（chat 仓二期）。  
   - `finish`/`respond` 前若仍有非 cancelled 未 done → 触发 verify 失败或追问（可配置 `todo_strict`）。

4. **Verify 节点** `runtime/react/verify.py`  
   - 规则：回复中声明的业务数字/ID 须出现在本轮 observation（或 ledger）；`builtin.export` 的 content 非空且来自步骤引用或正文；「已办理/已导出」类话术若无对应成功 observation 则失败。  
   - 失败：`replan=true` 或 `ask` 员工，不进入最终 respond 成功路径。

5. **子 Agent 类型注册表**  
   - `ALLOWED_TYPES` 扩展：`page`、`general`、`explore`、`sheet`、`verify`。  
   - 每类型：`system_prompt`、`tool_filter`、`max_rounds`、`llm_model_id?`。  
   - `verify` 类型只读 + 目标为核对主 Agent 材料；结果 `need_parent` 可带 `pass|fail`。  
   - 仍禁止嵌套；并行上限保持 2（可配置，默认不变）。

6. **配置面**  
   - `DEFAULT_CONFIG` 增加：`agent_mode`、`skill_gate_threshold`、`todo_strict`、`verify_before_respond`（默认 true）、`subagent_types` 覆盖项。  
   - 无新 DB 表；计划确认复用 `InterventionTask`。

## Risks / Trade-offs

- [Skill 误匹配挡工具] → 阈值可调；审计事件 `skill_gate`；员工 `/name` 可强制  
- [Plan 多一轮延迟] → `auto` 仅多步/写触发；只读单步不打断  
- [Verify 误杀合法概括] → 先校验「硬声明」（导出/已提交/具体数字），允许无数字闲聊  
- [Todo 膨胀上下文] → 只保留标题+status；evidence 截断；进 budget 压缩

## Migration Plan

1. 默认 `agent_mode=auto`、`verify_before_respond=true`，行为增量兼容。  
2. 旧客户端忽略新进度字段仍可用。  
3. 回滚：配置关 verify / 改 `execute` / 提 threshold 即可，无强制 schema 迁移。

## Open Questions

- chat 壳计划确认卡是否本期必做，还是 Agent 先用既有确认卡通用 UI？（默认：复用既有确认卡，chat 仅展示 plan 文本字段）
