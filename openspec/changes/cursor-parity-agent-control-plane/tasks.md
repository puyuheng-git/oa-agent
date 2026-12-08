## 1. 发布配置与脚手架

- [x] 1.1 在 `DEFAULT_CONFIG` / releases schema 增加 `agent_mode`、`skill_gate_threshold`、`todo_strict`、`verify_before_respond`、子 Agent 类型覆盖项（含默认值）
- [x] 1.2 管理端或配置校验：非法 `agent_mode` 拒绝；文档注释同步
- [x] 1.3 单元测试：默认配置合并与非法值

## 2. Skill 硬门禁

- [x] 2.1 新增 `runtime/skill_gate.py`：匹配打分、注入决策、`forced_skill_content` 优先
- [x] 2.2 接入 `oa_assistant` understand / 工具调用前：未加载则拦截 `skill_exec` 与包依赖工具
- [x] 2.3 记录 `skill_gate` 审计事件（匹配包、拦截工具）
- [x] 2.4 测试：命中注入、未加载拦截、`/name` 直注优先

## 3. Plan / Execute 闸

- [x] 3.1 实现计划 payload 生成（步骤摘要、工具名、风险）与 `user_confirm` 签发
- [x] 3.2 `auto`：单步只读直跑；多步/写副作用走确认；`plan_first` / `execute` 分支
- [x] 3.3 resume：确认后继续执行；拒绝/过期不跑计划内工具
- [x] 3.4 测试：auto 写拦截、单读放行、reject 不执行

## 4. Run Todo 状态

- [x] 4.1 图 State 增加 `todos`；校验 `todo_ops`（create/update/cancel）
- [x] 4.2 进度通道写入 `todos` 快照
- [x] 4.3 `todo_strict` 下未完成项阻止成功收尾
- [x] 4.4 测试：合法更新、未知 id 拒绝、strict 阻断

## 5. 完成前验证

- [x] 5.1 新增 `runtime/react/verify.py`：导出/写完成/业务数字证据规则
- [x] 5.2 接入 respond 前；失败 → replan 或 ask，并记事件
- [x] 5.3 闲聊无硬声明可放行
- [x] 5.4 测试：假导出失败、数字有 observation 通过、纯聊天通过

## 6. 专精子 Agent 类型

- [x] 6.1 扩展 `ALLOWED_TYPES` 与类型注册（prompt / allowlist / max_rounds / 可选 model）
- [x] 6.2 实现 `explore` / `sheet` / `verify` 策略；保留禁止嵌套与写工具
- [x] 6.3 `verify` 回传 pass/fail + 理由给主 Agent
- [x] 6.4 测试：未知类型拒绝、verify 拒写、fail 结果可见

## 7. 对话壳与收尾（双仓）

- [x] 7.1 Agent：确认卡绑定 plan 文本字段（复用既有 user_confirm UI 数据）
- [x] 7.2 oa-agent-chat：TodoListCard + 计划确认卡（`agent_plan`）+ progress.todos 映射
- [x] 7.3 补充 README 或运营说明：新配置项与默认行为
- [x] 7.4 跑相关 pytest；`openspec validate`（若可用）自检本 change
