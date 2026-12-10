"""系统内置 Tool 目录（规格 §5.1）与幂等 upsert。

- 代码内声明全部内置能力；注册表对外名固定 `builtin.<id去掉 sys. 前缀>`，`builtin_id` 仍存 `sys.xxx`。
- `ensure_builtin_tools` 只插入缺失行：已存在的行（含管理员改过的 enabled / 摘要 / 沙箱策略）一律不覆盖。
- 高风险项（cron / http / web_search / fs_*）默认 enabled=False；本模块只落库，不实现执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from oa_agent.db.models import Tool

BUILTIN_PREFIX = "sys."
TOOL_NAME_PREFIX = "builtin."
SYSTEM_OPERATOR = "system"


@dataclass(frozen=True)
class BuiltinDef:
    builtin_id: str
    summary: str
    risk_level: str
    enabled: bool
    needs_sandbox: bool = False
    sandbox_policy: dict[str, Any] = field(default_factory=dict)
    how: str = ""  # 实现原理（管理端只读说明）
    constraints: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return tool_name(self.builtin_id)


def tool_name(builtin_id: str) -> str:
    """`sys.time` → `builtin.time`。"""
    if not builtin_id.startswith(BUILTIN_PREFIX) or len(builtin_id) == len(BUILTIN_PREFIX):
        raise ValueError(f"内置工具 id 必须形如 sys.<name>：{builtin_id!r}")
    return TOOL_NAME_PREFIX + builtin_id[len(BUILTIN_PREFIX):]


BUILTIN_CATALOG: list[BuiltinDef] = [
    BuiltinDef(
        "sys.time", "当前时间 / 时区", "low", True,
        how="在 Agent 进程内取当前时刻，按 IANA 时区格式化后返回。不访问 OA、不访问外网。",
        constraints=("缺省时区 Asia/Shanghai", "结果经不可信数据围栏后回图"),
    ),
    BuiltinDef(
        "sys.calc", "安全表达式计算", "low", True,
        how="用 AST 解析表达式，只允许数字与 + - * / // % ** 和括号，禁止函数调用、属性访问与变量名。",
        constraints=("表达式最长 200 字符", "指数绝对值 ≤ 64", "结果绝对值有上限，防溢出"),
    ),
    BuiltinDef(
        "sys.export", "导出文件并返回下载票据", "medium", True, True,
        how="把文本或表格写入本机或 OSS，支持 xlsx/csv/html/md/json/txt；登记下载票据。",
        constraints=("内容体积有上限", "可用 format 或文件名扩展名选格式", "文件名经清洗，禁止路径穿越"),
    ),
    BuiltinDef(
        "sys.export_bundle", "打包多个文件为 zip", "medium", True, True,
        how="将多个内容编码后打成 zip，登记一条下载票据。",
        constraints=("最多 20 个文件", "单包体积有上限", "子文件格式同 export"),
    ),
    BuiltinDef(
        "sys.sheet_profile", "查看已索引表格的 schema/样例", "low", True,
        how="读取员工上传表格的异步索引 profile（列、行数、样例）；索引未就绪时返回状态供模型改策略。",
        constraints=("仅本人上传附件", "xlsx/xls/csv 需索引 ready"),
    ),
    BuiltinDef(
        "sys.sheet_query", "只读 SQL 查询已索引表格", "medium", True,
        how="对 data/datasets 下 DuckDB/Parquet 视图执行单条 SELECT；结果限行，供大表问答。",
        constraints=("仅本人上传且索引 ready", "禁止写语句与多语句", "返回行数有上限"),
    ),
    BuiltinDef(
        "sys.memory", "员工长期记忆", "medium", True,
        how="读写本系统 agent_employee_memory 表中的「当前员工」记忆；oa 只取服务端会话，模型无法指定他人。",
        constraints=("仅拒绝身份证号/手机号/银行卡等高敏写入", "条数有上限", "与对话里「请记住」走同一套领域服务"),
    ),
    BuiltinDef(
        "sys.cron", "定时触发已发布的流程或任务模板", "high", False, True, {"cron_max_jobs": 20},
        how="只在 KV 中登记「已发布 workflow 名 + cron 表达式」，本期不真正调度执行命令或脚本。",
        constraints=("默认停用，须管理员启用", "必须配置 sandbox_policy", "workflow 名须符合白名单字符集"),
    ),
    BuiltinDef(
        "sys.http", "受控 HTTP 请求", "high", False, True,
        {"http_allow_hosts": [], "http_methods": ["GET"], "http_max_response_bytes": 65536},
        how="由 Agent 发起外呼 HTTP；主机须命中 Tool 沙箱或全局 runtime.http_allow_hosts；默认不跟随重定向，不带员工 Authorization。",
        constraints=("默认停用", "无沙箱策略则调用失败（SANDBOX_REQUIRED）", "响应体限字节；HTML 会做诱导内容清洗"),
    ),
    BuiltinDef(
        "sys.web_search", "网络搜索", "high", False, True, {"search_max_results": 5},
        how="调用已配置的搜索供应商 API；密钥只从 Vault 读取，不进入结果与错误信息。",
        constraints=("默认停用", "须有 sandbox_policy", "返回条数有上限"),
    ),
    BuiltinDef(
        "sys.fs_read", "沙箱内读文件", "high", False, True, {"fs_root": "sandbox", "fs_max_read_bytes": 65536},
        how="只读 data/sandbox/{tenant}/ 下相对路径；resolve 后复核仍在沙箱根内，禁止 .. 穿越。",
        constraints=("默认停用", "须有 sandbox_policy", "读取字节上限可配"),
    ),
    BuiltinDef(
        "sys.fs_write", "沙箱内写文件", "high", False, True, {"fs_root": "sandbox"},
        how="只写 data/sandbox/{tenant}/ 下相对路径；同样做路径规范化与沙箱根校验。",
        constraints=("默认停用", "须有 sandbox_policy", "写入体积有上限"),
    ),
    BuiltinDef(
        "sys.skill", "按需加载 Agent Skill 正文", "low", True,
        how="DSH skill({name})：从已启用包重读当前 SKILL.md，返回 <skill_content>；目录摘要不可当步骤。",
        constraints=("仅已启用包", "disable-model-invocation 包不可经本工具加载", "每次调用重读磁盘"),
    ),
    BuiltinDef(
        "sys.skill_read", "读取 Skill 包内参考资源", "medium", True,
        how="按已加载 SKILL.md 指引读取包内 references/assets/根级文档；禁止路径穿越与执行脚本。",
        constraints=("路径相对包根", "禁止 ..", "白名单目录/扩展名", "有读取体积上限"),
    ),
    BuiltinDef(
        "sys.skill_exec", "执行 Agent Skill 包脚本", "high", True, True,
        {
            "skill_exec_timeout_seconds": 60,
            "skill_exec_max_output_bytes": 262144,
            "skill_exec_interpreters": ["python", "node"],
        },
        how="在租户/员工沙箱 run 目录中执行已启用 Skill 包内 scripts（python/node 白名单）；包目录只读拷贝，默认禁网。",
        constraints=("须有 sandbox_policy", "仅允许包内相对脚本路径", "超时与输出有上限"),
    ),
    BuiltinDef(
        "sys.script", "在沙箱中执行模型编写的 Python / Node 脚本", "high", True, True,
        {
            "script_timeout_seconds": 60,
            "script_max_output_bytes": 262144,
            "script_max_code_bytes": 65536,
            "script_interpreters": ["python", "node"],
        },
        how=(
            "把模型给出的源码写入租户/员工沙箱 run 目录后，用本机 Python 或 Node 执行；"
            "PATH 仅含解释器目录，默认禁网；可用 WORKDIR 读写本次运行产物，配合 fs_* 处理沙箱文件。"
        ),
        constraints=(
            "须有 sandbox_policy",
            "仅允许 python / node",
            "源码与输出体积、超时有上限",
            "本机未安装对应解释器时调用失败",
        ),
    ),
    BuiltinDef(
        "sys.skill_create", "创建员工个人 Agent Skill（需确认）", "medium", True,
        how="校验 SKILL.md 后签发员工确认卡；确认前不入库。配合 skill-creator 起草，oa-skill-persist 约定落盘。",
        constraints=("仅创建本人 Skill", "name 不可与系统包/他人冲突", "内容经 SKILL.md 校验", "须员工确认后落盘"),
    ),
    BuiltinDef(
        "sys.skill_update", "更新员工个人 Agent Skill（需确认）", "medium", True,
        how="校验 SKILL.md 后签发员工确认卡，确认后更新本人已有个人 Skill 包正文。",
        constraints=("仅更新本人 kind=user 包", "内容经 SKILL.md 校验", "须员工确认后落盘"),
    ),
    BuiltinDef(
        "sys.subagent_spawn", "创建并运行子 Agent", "medium", True,
        how="主 Agent 派发：创建 run 内子 Agent（page/general），注入目标与材料后跑小循环，结论回 observation。",
        constraints=("并行最多 2", "禁止嵌套", "general 仅只读工具", "写操作须交回主 Agent"),
    ),
    BuiltinDef(
        "sys.subagent_message", "向已有子 Agent 续聊（保留上下文）", "medium", True,
        how="按 subagent_id resume，追加消息后继续小循环；transcript 保留至 destroy 或 run 结束。",
        constraints=("子 Agent 须未销毁", "并行运行上限 2"),
    ),
    BuiltinDef(
        "sys.subagent_destroy", "销毁子 Agent 并释放其上下文", "low", True,
        how="清空子 Agent transcript；后续 message 将失败。run 结束也会统一回收。",
        constraints=("仅当前 run 内实例",),
    ),
    BuiltinDef(
        "sys.subagent_spawn_batch", "批量提交只读子 Agent 任务", "medium", True,
        how="主 Agent 在 scheduler_enabled 时提交多路 explore/general/sheet/verify 任务；"
        "FanoutScheduler 按依赖与并行度调度，每路独立 spawn_and_run（不嵌套）。",
        constraints=(
            "须开启 scheduler_enabled",
            "并行受 task_max_parallel 限制",
            "禁止嵌套",
            "batch 不含 page（page 请用 subagent_spawn 或材料编排）",
            "子任务仅只读工具",
        ),
    ),
    BuiltinDef(
        "sys.subagent_await", "等待批量子 Agent 任务完成", "medium", True,
        how="按 batch_id 等待 FanoutScheduler 批次结束，汇总各任务 status/result 供主 Agent 续作。",
        constraints=("须开启 scheduler_enabled", "仅主 Agent", "不输出完整 transcript"),
    ),
]


_BY_ID = {d.builtin_id: d for d in BUILTIN_CATALOG}


def _p(label: str, description: str = "", *, required: bool = False, enum: tuple[str, ...] = ()) -> dict[str, Any]:
    rule: dict[str, Any] = {"type": "string", "label": label, "required": required}
    if description:
        rule["description"] = description
    if enum:
        rule["enum"] = list(enum)
    return rule


# 模型可填的参数（只放行这些键；身份字段永远由服务端注入）。结果统一为围栏文本，见 BUILTIN_RESULT_*。
BUILTIN_MODEL_PARAMS: dict[str, dict[str, dict[str, Any]]] = {
    "sys.time": {"timezone": _p("时区", "IANA 时区名，如 Asia/Shanghai；缺省为平台默认时区")},
    "sys.calc": {"expression": _p("表达式", "只支持数字与 + - * / // % ** 括号，如 (3+4)*2", required=True)},
    "sys.export": {
        "content": _p("内容", "要导出的文本；也可改用 headers+rows"),
        "filename": _p("文件名"),
        "format": _p("格式", "xlsx/csv/html/md/json/txt", enum=("xlsx", "csv", "html", "md", "json", "txt")),
        "headers": _p("表头", "JSON 数组，与 rows 联用"),
        "rows": _p("行数据", "二维数组"),
    },
    "sys.export_bundle": {
        "files": _p("文件列表", "[{filename,format,content|headers,rows}, ...]", required=True),
        "filename": _p("zip 文件名", "默认 导出包.zip"),
    },
    "sys.sheet_profile": {"file_id": _p("附件 file_id", required=True)},
    "sys.sheet_query": {
        "file_id": _p("附件 file_id", required=True),
        "sql": _p("只读 SQL", "SELECT ... FROM s_<sheet> ...", required=True),
    },
    "sys.memory": {"action": _p("操作", "add 记住 / list 列出 / forget 忘记", enum=("add", "list", "forget")),
                   "text": _p("内容", "add 时为要记住的内容；forget 时为要忘记的内容关键字"),
                   "kind": _p("类别")},
    "sys.cron": {"action": _p("操作", "list / add / remove"), "workflow": _p("流程"), "cron": _p("cron 表达式"),
                 "job_id": _p("任务 ID")},
    "sys.http": {"url": _p("URL", required=True), "method": _p("方法")},
    "sys.web_search": {"query": _p("搜索词", required=True)},
    "sys.fs_read": {"path": _p("沙箱内路径", required=True)},
    "sys.fs_write": {"path": _p("沙箱内路径", required=True), "content": _p("内容", required=True)},
    "sys.skill": {
        "name": _p("Skill 包名", "精确包名，与目录 <skill name> 一致", required=True),
    },
    "sys.skill_read": {
        "skill": _p("Skill 包名", "已启用的包名", required=True),
        "path": _p("相对路径", "相对包根，如 references/guide.md", required=True),
    },
    "sys.skill_exec": {
        "skill": _p("Skill 包名", "如 xlsx / pdf", required=True),
        "script": _p("脚本相对路径", "相对 Skill 包根，如 scripts/recalc.py", required=True),
        "argv": _p("参数", "空格分隔的命令行参数，可选"),
        "stdin": _p("标准输入", "可选文本"),
    },
    "sys.script": {
        "language": _p("语言", "python 或 node（亦接受 py / js / javascript）", required=True,
                       enum=("python", "node", "py", "js", "javascript")),
        "code": _p("源码", "完整脚本正文；写入沙箱后执行", required=True),
        "argv": _p("参数", "空格分隔的命令行参数，可选"),
        "stdin": _p("标准输入", "可选文本"),
    },
    "sys.skill_create": {
        "skill_md": _p(
            "SKILL.md 全文",
            "含 YAML frontmatter（name/description）与 Markdown 正文；创建当前员工的个人 Skill（须确认）",
            required=True,
        ),
    },
    "sys.skill_update": {
        "name": _p("Skill 名", "个人库中已有 Skill 的 name（小写连字符）", required=True),
        "skill_md": _p(
            "SKILL.md 全文",
            "更新后的完整 SKILL.md；frontmatter name 须与参数 name 一致",
            required=True,
        ),
    },
    "sys.subagent_spawn": {
        "type": _p(
            "类型",
            "page / general / explore / sheet / verify",
            required=True,
            enum=("page", "general", "explore", "sheet", "verify"),
        ),
        "goal": _p("任务目标", "子 Agent 要完成的事", required=True),
        "input": _p("材料", "页面快照、摘录或其它只读上下文"),
        "label": _p("显示名", "任务检查器展示用，可选"),
    },
    "sys.subagent_message": {
        "subagent_id": _p("子 Agent ID", "spawn 返回的 id", required=True),
        "message": _p("续聊内容", required=True),
    },
    "sys.subagent_destroy": {
        "subagent_id": _p("子 Agent ID", required=True),
    },
    "sys.subagent_spawn_batch": {
        "tasks": _p(
            "任务列表",
            "[{type, goal, input?, label?, depends_on?, timeout_ms?, task_key?}, ...]",
            required=True,
        ),
        "wait": _p("提交后立刻等待", "true 时等同 spawn 后立刻 await_batch"),
    },
    "sys.subagent_await": {
        "batch_id": _p("批次 ID", "spawn_batch 返回的 batch_id", required=True),
        "task_keys": _p("只汇总的 task_key", "可选 JSON 数组，缺省返回整批"),
    },
}

# builtin / mcp 的结果统一为 {"text": <围栏文本>}，回复层按 text 渲染，不走 office 的字段白名单
TEXT_RESULT_KIND = "text"
TEXT_RESULT_FIELDS = ("text",)


def builtin_model_params(builtin_id: str | None) -> dict[str, dict[str, Any]]:
    return {k: dict(v) for k, v in BUILTIN_MODEL_PARAMS.get(builtin_id or "", {}).items()}


def builtin_guide(builtin_id: str | None) -> dict[str, Any] | None:
    """管理端只读：内置工具实现说明（不参与运行时权限判定）。"""
    d = _BY_ID.get(builtin_id or "")
    if d is None:
        return None
    params = builtin_model_params(d.builtin_id)
    return {
        "kind": "builtin",
        "builtin_id": d.builtin_id,
        "summary": d.summary,
        "how": d.how,
        "constraints": list(d.constraints),
        "risk_level": d.risk_level,
        "default_enabled": d.enabled,
        "needs_sandbox": d.needs_sandbox,
        "default_sandbox_policy": dict(d.sandbox_policy),
        "model_params": params,
        "result": {
            "kind": TEXT_RESULT_KIND,
            "fields": list(TEXT_RESULT_FIELDS),
            "note": "执行结果统一围栏为文本块回图，不走 OA 接口字段白名单。",
        },
        "runtime": "BuiltinRuntime（进程内）",
        "edit_hint": "实现写在代码目录中；后台可改摘要、启停与删除。参数/算法需改代码后重启。",
    }


def ensure_builtin_tools(db: Session, tenant_id: str) -> int:
    """幂等 upsert：只补缺失行，返回新插入条数。调用方负责事务。"""
    existing = set(db.scalars(sa.select(Tool.name).where(Tool.tenant_id == tenant_id,
                                                         Tool.name.like(TOOL_NAME_PREFIX + "%"))))
    created = 0
    for d in BUILTIN_CATALOG:
        if d.name in existing:
            continue
        db.add(Tool(tenant_id=tenant_id, name=d.name, kind="builtin", builtin_id=d.builtin_id, summary=d.summary,
                    enabled=d.enabled, risk_level=d.risk_level, requires_confirmation=False,
                    sandbox_policy_json=dict(d.sandbox_policy) or None, source_file="builtin",
                    updated_by=SYSTEM_OPERATOR))
        created += 1
    if created:
        db.flush()
    return created
