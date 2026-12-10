"""按后台 LLM 配置构造模型客户端，并把调用记录为 model_call 事件（只记提供方原始 usage）。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Callable

import sqlalchemy as sa
from sqlalchemy.orm import Session

from oa_agent.config.vault import SecretVault
from oa_agent.db.models import LlmDefaults, LlmModel, LlmProvider, LlmRoute
from oa_agent.observability.events import RunRecorder

INTENT_PURPOSE = "intent"


CAPABILITIES = ("text", "vision", "multimodal", "embedding")
TIERS = ("large", "small")
DEFAULT_MAX_FAILOVER = 3


@dataclass(frozen=True)
class ModelConfig:
    provider_name: str
    base_url: str
    api_key: str | None
    timeout: int
    model_name: str
    params: dict
    # 以下字段放在末尾并带默认值，保持旧的 6 参位置构造兼容
    model_id: int = 0
    capabilities: tuple[str, ...] = ("text",)
    model_tier: str = "large"


def _config_ok(m: LlmModel, p: LlmProvider, vault: SecretVault, db: Session) -> bool:
    """模型启用、提供方启用且已配置 API Key（设计 §4.2）。"""
    return bool(m.enabled and p.enabled and vault.reveal(db, p.secret_ref))


def _to_cfg(m: LlmModel, p: LlmProvider, vault: SecretVault, db: Session) -> ModelConfig:
    return ModelConfig(p.name, p.base_url, vault.reveal(db, p.secret_ref), p.timeout_seconds, m.model_name,
                       dict(m.params_json or {}), m.id, tuple(m.capabilities or ["text"]), m.model_tier or "large")


def _pool_ids(route: LlmRoute, after_id: int | None, by_id: dict, usable: Callable[[int], bool]) -> list[int]:
    """取池内可用候选：能力/档位须与池一致，无效条目静默跳过；after_id 在池内时只取其后。"""
    ids = list(route.model_ids or [])
    if after_id is not None and after_id in ids:
        ids = ids[ids.index(after_id) + 1:]
    out = []
    for mid in ids:
        pair = by_id.get(mid)
        if pair is None or mid == after_id or not usable(mid):
            continue
        m = pair[0]
        if route.capability in (m.capabilities or ["text"]) and (m.model_tier or "large") == route.model_tier:
            out.append(mid)
    return out


def _failover_route(routes: list[LlmRoute], model: LlmModel, capability: str | None) -> LlmRoute | None:
    """显式 model_id 的顺延池（设计 §4.4）：传了 capability 用 (capability, 模型档位)，
    否则在含该 ID 且档位一致的启用池里按 capability 固定顺序取第一条。"""
    tier = model.model_tier or "large"
    if capability:
        return next((r for r in routes if r.capability == capability and r.model_tier == tier), None)
    hits = [r for r in routes if r.model_tier == tier and model.id in (r.model_ids or [])]
    hits.sort(key=lambda r: CAPABILITIES.index(r.capability) if r.capability in CAPABILITIES else len(CAPABILITIES))
    return hits[0] if hits else None


def resolve_candidates(db: Session, vault: SecretVault, tenant_id: str, model_id: int | None = None, *,
                       capability: str | None = None, model_tier: str | None = None,
                       purpose: str = INTENT_PURPOSE) -> list[ModelConfig]:
    """按设计 §4.1 顺序给出配置可用的有序候选，长度 ≤ max_failover。
    显式 ID 可用时排首位，并追加其同池后续；不可用则跳过它走后续步骤；全部没有返回空列表。"""
    # 读取租户内模型、启用的路由池与默认配置
    defaults = db.scalar(sa.select(LlmDefaults).where(LlmDefaults.tenant_id == tenant_id))
    limit = (defaults.max_failover if defaults else None) or DEFAULT_MAX_FAILOVER
    rows = db.execute(
        sa.select(LlmModel, LlmProvider).join(LlmProvider, LlmProvider.id == LlmModel.provider_id)
        .where(LlmModel.tenant_id == tenant_id).order_by(LlmModel.id)
    ).all()
    by_id = {m.id: (m, p) for m, p in rows}
    routes = list(db.scalars(sa.select(LlmRoute).where(LlmRoute.tenant_id == tenant_id, LlmRoute.enabled.is_(True))))
    usable_cache: dict[int, bool] = {}

    def usable(mid: int) -> bool:
        if mid not in usable_cache:
            usable_cache[mid] = mid in by_id and _config_ok(*by_id[mid], vault, db)
        return usable_cache[mid]

    ordered: list[int] = []
    # 步骤 1：显式 ID（可用则首位）+ 同池后续
    if model_id is not None and model_id in by_id:
        if usable(model_id):
            ordered.append(model_id)
        pool = _failover_route(routes, by_id[model_id][0], capability)
        if pool is not None:
            ordered.extend(_pool_ids(pool, model_id, by_id, usable))
    # 步骤 2：(capability, tier) 路由池；仅当显式 ID 没产出候选时进入
    if not ordered and capability and model_tier:
        route = next((r for r in routes if r.capability == capability and r.model_tier == model_tier), None)
        if route is not None:
            ordered.extend(_pool_ids(route, None, by_id, usable))
    elif not ordered:
        # 步骤 3：全局默认；步骤 4：用途标签 → 任一启用模型
        gid = defaults.global_default_model_id if defaults else None
        if gid and usable(gid):
            ordered.append(gid)
        else:
            tagged = next((m.id for m, _ in rows if purpose in (m.purpose_tags or []) and usable(m.id)), None)
            ordered.append(tagged if tagged is not None else next((m.id for m, _ in rows if usable(m.id)), 0))
    # 去重、截断到 max_failover 并转为配置
    seen: list[int] = []
    for mid in ordered:
        if mid and mid not in seen:
            seen.append(mid)
    return [_to_cfg(*by_id[mid], vault, db) for mid in seen[:limit]]


def resolve_model(db: Session, vault: SecretVault, tenant_id: str, model_id: int | None = None,
                  purpose: str = INTENT_PURPOSE, *, capability: str | None = None,
                  model_tier: str | None = None) -> ModelConfig | None:
    """取首选候选；没有可用模型返回 None（走规则）。"""
    cands = resolve_candidates(db, vault, tenant_id, model_id, capability=capability,
                               model_tier=model_tier, purpose=purpose)
    return cands[0] if cands else None


def build_chat_model(cfg: ModelConfig):
    from langchain_openai import ChatOpenAI

    _patch_chat_openai_reasoning()
    # 超时以后台 Provider 配置为准；复杂 ReAct / 附件任务可能需要数分钟
    timeout_sec = max(1, int(cfg.timeout or 600))
    kwargs = {"model": cfg.model_name, "base_url": cfg.base_url, "api_key": cfg.api_key or "not-set",
              "timeout": timeout_sec, "max_retries": 0, "stream_usage": True}
    if "temperature" in cfg.params:
        kwargs["temperature"] = cfg.params["temperature"]
    if "max_tokens" in cfg.params:
        kwargs["max_tokens"] = cfg.params["max_tokens"]
    # 智谱 thinking / DeepSeek 等常见开关：原样塞进 extra_body，避免 ChatOpenAI 拒收未知顶层字段
    extra_body = {}
    for key in ("thinking", "enable_thinking", "reasoning"):
        if key in cfg.params:
            extra_body[key] = cfg.params[key]
    if extra_body:
        kwargs["extra_body"] = extra_body
    return ChatOpenAI(**kwargs)


def _raw_message_reasoning(response) -> str:
    """从 chat.completions 原始响里取出 reasoning_content（含 pydantic model_extra）。"""
    try:
        if isinstance(response, dict):
            choices = response.get("choices") or []
            raw = (choices[0].get("message") or {}) if choices else {}
            val = raw.get("reasoning_content")
            if val is None:
                val = raw.get("reasoning")
            return val if isinstance(val, str) else ""
        choices = getattr(response, "choices", None) or []
        if not choices:
            return ""
        raw = choices[0].message
        val = getattr(raw, "reasoning_content", None)
        if val is None:
            val = getattr(raw, "reasoning", None)
        if val is None:
            extra = getattr(raw, "model_extra", None) or {}
            val = extra.get("reasoning_content") or extra.get("reasoning")
        return val if isinstance(val, str) else ""
    except Exception:  # noqa: BLE001
        return ""


def _patch_chat_openai_reasoning() -> None:
    """给 ChatOpenAI 打补丁：保留第三方网关的 reasoning_content / reasoning。

    langchain_openai 官方只跟 OpenAI 规范，会丢掉 GLM、DeepSeek 等字段；不补的话
    `_call` 永远看不到思考增量，对话页也就没有思考过程。
    """
    from langchain_openai import ChatOpenAI

    if getattr(ChatOpenAI, "_oa_reasoning_patched", False):
        return

    orig_chunk = ChatOpenAI._convert_chunk_to_generation_chunk
    orig_result = ChatOpenAI._create_chat_result

    def convert_chunk(self, chunk, default_chunk_class, base_generation_info):
        generation_chunk = orig_chunk(self, chunk, default_chunk_class, base_generation_info)
        if generation_chunk is None:
            return None
        choices = (
            chunk.get("choices")
            or (chunk.get("chunk") or {}).get("choices")
            or []
        )
        if not choices:
            return generation_chunk
        delta = choices[0].get("delta") or {}
        reasoning = delta.get("reasoning_content")
        if reasoning is None:
            reasoning = delta.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            generation_chunk.message.additional_kwargs["reasoning_content"] = reasoning
        return generation_chunk

    def create_result(self, response, generation_info=None):
        result = orig_result(self, response, generation_info)
        reasoning = _raw_message_reasoning(response)
        if reasoning and result.generations:
            result.generations[0].message.additional_kwargs["reasoning_content"] = reasoning
        return result

    ChatOpenAI._convert_chunk_to_generation_chunk = convert_chunk  # type: ignore[method-assign]
    ChatOpenAI._create_chat_result = create_result  # type: ignore[method-assign]
    ChatOpenAI._oa_reasoning_patched = True


class ModelCallError(Exception):
    reply_emitted = False  # 失败前 reply/answer 正文是否已流式推给用户（是则不得顺延，避免重复文本）


class DecisionRepairExhausted(ModelCallError):
    """非法 JSON 等协议错误经 max_decision_repairs 次纠错仍失败。"""


REPAIR_SNIPPET_LIMIT = 500
# 小模型修 JSON 时需要看完整坏对象；过短会丢 reply 正文
JSON_FIX_SNIPPET_LIMIT = 12000
_JSON_FIX_SYSTEM = (
    "你是 JSON 语法修复器。用户给出的文本本应是单个 JSON 对象，但可能含未转义引号、"
    "字符串内换行、尾逗号或多余说明文字。"
    "请只输出修复后的单个 JSON 对象：不要 markdown 代码围栏，不要解释，不要 <think>。"
    "不得改写对象语义与字段值（仅做语法修复）。"
)


class ReplyStream:
    """增量输出对话页可见内容：`<think>…</think>`（若有）+ JSON 的 reply/answer 字段。
    无标签的英文推理不会输出；工具调用（无 reply/answer）不产生片段。"""

    FIELD = re.compile(r'"(?:reply|answer)"\s*:\s*"')
    THINK_CLOSE = re.compile(r"</think\s*>", re.I)

    def __init__(self, on_delta: Callable[[str], None], allow_text: bool = False):
        self._on_delta, self._allow_text = on_delta, allow_text
        self._buf, self._emitted = "", 0
        self.reply_emitted = False  # 是否已输出 reply/answer 正文（不含纯思考段）

    def feed(self, piece: str) -> None:
        if not piece:
            return
        self._buf += piece
        visible = self._compose(self._buf)
        if len(visible) > self._emitted:
            self._on_delta(visible[self._emitted:])
            self._emitted = len(visible)

    @property
    def emitted(self) -> bool:
        return self._emitted > 0

    def _compose(self, buf: str) -> str:
        think_part, rest = _split_think_for_stream(buf)
        answer = self._extract_answer(rest)
        if answer:
            self.reply_emitted = True
        if think_part is None and not answer:
            return ""
        if think_part is None:
            return answer
        if not answer:
            return think_part
        return f"{think_part}\n{answer}"

    def _extract_answer(self, text: str) -> str:
        body = _THINK_BLOCK_RE.sub("", text or "")
        open_at = _THINK_OPEN_RE.search(body)
        if open_at:
            body = body[: open_at.start()]
        body = re.sub(r"<[^>]*$", "", body)
        head = body.lstrip()
        if not head:
            return ""
        if self._allow_text and head[0] not in "{`":
            return head
        m = self.FIELD.search(body)
        if not m:
            return ""
        return _decode_partial(body[m.end():])


class ThinkOnlyStream:
    """流式只推送 `<think>…</think>` 可见增量；忽略 JSON 正文与 reply/answer。"""

    def __init__(self, on_think: Callable[[str], None]):
        self._on_think = on_think
        self._buf, self._emitted = "", 0

    def feed(self, piece: str) -> None:
        if not piece:
            return
        self._buf += piece
        think_part, _ = _split_think_for_stream(self._buf)
        if think_part is None:
            return
        if len(think_part) > self._emitted:
            self._on_think(think_part[self._emitted:])
            self._emitted = len(think_part)


ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _decode_partial(raw: str) -> str:
    """解码一个尚未结束的 JSON 字符串（raw 从开引号之后开始）；末尾不完整的转义先不输出。"""
    out, i = [], 0
    while i < len(raw):
        ch = raw[i]
        if ch == '"':
            break
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= len(raw):
            break
        nxt = raw[i + 1]
        if nxt == "u":
            code = raw[i + 2:i + 6]
            if len(code) < 4:
                break
            try:
                out.append(chr(int(code, 16)))
            except ValueError:
                pass
            i += 6
            continue
        out.append(ESCAPES.get(nxt, nxt))
        i += 2
    return "".join(out)


def _call(chat_model, messages: list, on_piece: Callable[[str], None] | None):
    """返回 (最终文本, usage)。有流式回调且模型支持 stream 时逐段读取，否则一次性 invoke。

    最终文本会把提供方 reasoning（GLM `reasoning_content` / 内容块 thinking）收成
    `<think>…</think>` 前缀，再接正文，供 ReplyStream 与前端思考区使用。
    """
    if on_piece is None or not hasattr(chat_model, "stream"):
        resp = chat_model.invoke(messages)
        usage = (resp.response_metadata or {}).get("token_usage") or getattr(resp, "usage_metadata", None)
        return _message_to_text(resp), usage
    parts: list[str] = []
    usage = None
    assembler = _ThinkAssembler()
    for chunk in chat_model.stream(messages):
        for piece in assembler.feed_message(chunk):
            parts.append(piece)
            on_piece(piece)
        usage = getattr(chunk, "usage_metadata", None) or usage
        meta = getattr(chunk, "response_metadata", None) or {}
        usage = meta.get("token_usage") or usage
    for piece in assembler.close():
        parts.append(piece)
        on_piece(piece)
    # 优先用拼接后的可见片段；若全程无回调片段（极端空输出），回退 assembler 全文
    return ("".join(parts) or assembler.text()), (dict(usage) if usage else None)


# agent_model_call_log 列宽：call_kind / subagent_label / subagent_type / subagent_id
_CALL_META_LIMITS = {
    "call_kind": 16,
    "subagent_label": 64,
    "subagent_type": 32,
    "subagent_id": 64,
}


def sanitize_call_meta(call_meta: dict | None) -> dict[str, str]:
    """只保留四列并按库字段长度截断；None 与名单外的键不写入。"""
    if not call_meta:
        return {}
    out: dict[str, str] = {}
    for key, limit in _CALL_META_LIMITS.items():
        value = call_meta.get(key)
        if value is None:
            continue
        text = value if isinstance(value, str) else str(value)
        out[key] = text[:limit]
    return out


def invoke_json(chat_model, cfg: ModelConfig, messages: list, rec: RunRecorder, node_name: str,
                text_fallback: Callable[[str], dict | None] | None = None,
                on_delta: Callable[[str], None] | None = None,
                on_think: Callable[[str], None] | None = None,
                on_reply_emitted: Callable[[], None] | None = None,
                call_meta: dict | None = None) -> dict:
    """调用模型并解析 JSON 输出；记录 model_call 事件。
    text_fallback：输出不是 JSON 时把纯文本转成结果（返回 None 仍按无效输出处理）。
    on_delta：流式输出 `<think>` 思考段（若有）与 JSON 的 reply/answer；无标签英文推理不推送。
    on_think：仅流式推送思考可见增量（不含 JSON 正文）；可与 on_delta 并存，且会参与 TTFT 计量。
    on_reply_emitted：当 reply/answer 正文已流式输出时回调（纯思考段不触发），供上层避免重复推送终态。
    call_meta：只写入 call_kind / subagent_label / subagent_type / subagent_id，
    并按列宽 16/64/32/64 截断；值为 None 或名单外的键跳过。
    纯文本兜底成功时，若尚未流式输出过，再整段推一次可见正文。"""
    # 故意 allow_text=False：模型先输出无标签英文推理再 JSON 时，不能整段当员工可见正文
    think_stream = ThinkOnlyStream(on_think) if on_think else None
    reply_stream = ReplyStream(on_delta, allow_text=False) if on_delta else None

    def _on_piece(piece: str) -> None:
        if think_stream is not None:
            think_stream.feed(piece)
        if reply_stream is not None:
            reply_stream.feed(piece)

    on_piece = _on_piece if (think_stream or reply_stream) else None
    call = _LoggedCall(cfg, messages, rec, node_name)
    # 子 Agent 标记只落四列并截断；failover/repair 每次新建 log，故须每次透传
    cleaned_meta = sanitize_call_meta(call_meta)
    if cleaned_meta:
        call.log.update(cleaned_meta)
    try:
        text, usage = call.run(chat_model, on_piece)
    except ModelCallError as exc:
        # 调用中途失败：标记正文是否已流出，供 invoke_json_failover 决定能否换模型
        exc.reply_emitted = bool(reply_stream is not None and reply_stream.reply_emitted)
        raise
    cleaned = _strip_think_blocks(text)
    parsed = _parse_json(cleaned)
    if parsed is None and text_fallback is not None:
        parsed = text_fallback(cleaned)
    parsed = _attach_thinking(parsed, text)
    if on_delta and parsed and reply_stream is not None and not reply_stream.emitted:
        visible = _visible_from_parsed(parsed)
        if visible:
            on_delta(visible)
            if _visible_answer_body(visible):
                reply_stream.reply_emitted = True
    if reply_stream is not None and reply_stream.reply_emitted and on_reply_emitted is not None:
        on_reply_emitted()
    return call.finish(text, usage, parsed)


_INVALID_OUTPUT_MARKERS = ("模型输出不是合法 JSON", "模型没有输出内容")


def is_provider_error(exc: BaseException) -> bool:
    """是否传输/提供方错误（可顺延）：模型已返回但输出非法 JSON/空输出不算（设计 §4.3）。"""
    if not isinstance(exc, ModelCallError):
        return True
    msg = str(exc)
    return not any(marker in msg for marker in _INVALID_OUTPUT_MARKERS)


def invoke_json_failover(pairs: list[tuple[object, ModelConfig]], messages: list, rec: RunRecorder,
                         node_name: str, **kwargs) -> dict:
    """按候选顺序调用 invoke_json：提供方错误换下一个候选；非法 JSON、正文已流出或候选耗尽直接抛出。
    顺延成功时在该次 model_log 上记 failover_from（首选模型 ID）与 attempt（第几次尝试）。
    on_think、call_meta 经 kwargs 原样透传（缺省即不传，invoke_json 侧默认 None）。"""
    if not pairs:
        raise ModelCallError("没有可用的模型候选")
    last_index = len(pairs) - 1
    for i, (chat_model, cfg) in enumerate(pairs):
        try:
            parsed = invoke_json(chat_model, cfg, messages, rec, node_name, **kwargs)
        except ModelCallError as exc:
            # 非提供方错误（输出非法）、正文已流式输出（换模型会重复文本）或已无后续候选：不再顺延
            if not is_provider_error(exc) or exc.reply_emitted or i == last_index:
                raise
            continue
        if i > 0 and rec.model_logs:
            rec.model_logs[-1]["failover_from"] = pairs[0][1].model_id
            rec.model_logs[-1]["attempt"] = i + 1
        return parsed
    raise ModelCallError("没有可用的模型候选")  # 不可达：循环内必然 return 或 raise


def _last_model_output(rec: RunRecorder) -> str:
    if not rec.model_logs:
        return ""
    return str(rec.model_logs[-1].get("output_text") or "")


def _repair_human_message(reason: str, raw_snippet: str) -> tuple[str, str]:
    """构造回灌决策模型的纠错 human 消息；原文经 redact 截断，不把堆栈推给模型。"""
    from oa_agent.observability.redact import redact

    snippet = redact(raw_snippet or "", REPAIR_SNIPPET_LIMIT)
    body = (
        "【系统纠错】上一次输出不是可解析的单个 JSON 对象（或不符合约定）。"
        f"原因：{reason}。"
        "请只输出一个 JSON 对象，不要其它文字。可选形状示例："
        '{"action":"chat","reply":"..."} 或 {"action":"tool","tool":"...","args":{...}} '
        '或 {"action":"clarify","reply":"..."}。'
        f"\n上次原文截断：\n{snippet or '(空)'}"
    )
    return ("human", body)


def _json_fix_messages(raw_snippet: str) -> list:
    """小模型修 JSON 的短对话：system 约束 + 脱敏后的坏原文。"""
    from oa_agent.observability.redact import redact

    snippet = redact(raw_snippet or "", JSON_FIX_SNIPPET_LIMIT)
    return [
        ("system", _JSON_FIX_SYSTEM),
        ("human", snippet or "(空)"),
    ]


def _try_json_fix_with_pairs(
    repair_pairs: list[tuple[object, ModelConfig]],
    raw_text: str,
    rec: RunRecorder,
    node_name: str,
) -> dict | None:
    """用小模型候选把坏输出修成 dict；失败返回 None（不抛，由上层决定是否再试）。"""
    if not repair_pairs:
        return None
    # 修 JSON 不对流式推送给员工，避免把半截修复过程当正文
    fix_kwargs = {
        "on_delta": None,
        "on_think": None,
        "on_reply_emitted": None,
        "text_fallback": None,
        "call_meta": {"call_kind": "json_fix"},
    }
    try:
        return invoke_json_failover(
            repair_pairs,
            _json_fix_messages(raw_text),
            rec,
            f"{node_name}:json_fix",
            **fix_kwargs,
        )
    except ModelCallError:
        return None


def invoke_json_with_repair(
    pairs: list[tuple[object, ModelConfig]],
    messages: list,
    rec: RunRecorder,
    node_name: str,
    *,
    max_repairs: int = 2,
    on_repair: Callable[[int, str], None] | None = None,
    repair_pairs: list[tuple[object, ModelConfig]] | None = None,
    **kwargs,
) -> dict:
    """先走 failover（解析含本地 json-repair）；非法 JSON 时优先小模型修，再回灌决策模型。
    repair_pairs：JSON 修复专用候选（通常 text/small）；空则跳过小模型，只回灌决策模型。
    有 repair_pairs 时只让小模型重试，不再无意义地重跑决策模型。
    提供方错误不走格式纠错。正文已流式输出则不再纠错（避免重复推送）。
    on_think、call_meta 经 kwargs 透传到每一次决策 failover（缺省 None）。"""
    msgs = list(messages)
    repairs = 0
    budget = max(0, int(max_repairs))
    while True:
        try:
            return invoke_json_failover(pairs, msgs, rec, node_name, **kwargs)
        except ModelCallError as exc:
            # 提供方故障：failover 已用尽，无法靠「改成合法 JSON」修好
            if is_provider_error(exc):
                raise
            if exc.reply_emitted:
                raise
            last_exc = exc
            # 有小模型：在预算内反复修语法；修不成再抛耗尽（不重跑决策）
            if repair_pairs:
                while repairs < budget:
                    repairs += 1
                    raw = _last_model_output(rec)
                    if on_repair is not None:
                        try:
                            on_repair(repairs, str(last_exc))
                        except Exception:  # noqa: BLE001 — 进度回调失败不挡纠错
                            pass
                    try:
                        rec.event(
                            "decision_repair",
                            node_name=node_name,
                            status="running",
                            metadata={
                                "attempt": repairs,
                                "reason": str(last_exc)[:200],
                                "via": "small_model",
                            },
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    fixed = _try_json_fix_with_pairs(repair_pairs, raw, rec, node_name)
                    if fixed is not None:
                        return fixed
                exhausted = DecisionRepairExhausted(str(last_exc))
                exhausted.reply_emitted = bool(last_exc.reply_emitted)
                raise exhausted from last_exc
            # 无小模型候选：回灌决策模型（兼容旧路径与单测）
            if repairs >= budget:
                exhausted = DecisionRepairExhausted(str(exc))
                exhausted.reply_emitted = bool(exc.reply_emitted)
                raise exhausted from exc
            repairs += 1
            raw = _last_model_output(rec)
            if on_repair is not None:
                try:
                    on_repair(repairs, str(exc))
                except Exception:  # noqa: BLE001 — 进度回调失败不挡纠错
                    pass
            try:
                rec.event(
                    "decision_repair",
                    node_name=node_name,
                    status="running",
                    metadata={
                        "attempt": repairs,
                        "reason": str(exc)[:200],
                        "via": "decision_reprompt",
                    },
                )
            except Exception:  # noqa: BLE001
                pass
            msgs = list(msgs)
            msgs.append(_repair_human_message(str(exc), raw))


def invoke_text(chat_model, cfg: ModelConfig, messages: list, rec: RunRecorder, node_name: str) -> str:
    """调用模型取纯文本输出（如会话摘要）；同样记录 model_call 事件。空输出视为失败。"""
    call = _LoggedCall(cfg, messages, rec, node_name)
    text, usage = call.run(chat_model, None)
    # 摘要只要正文，去掉提供方 reasoning 转成的 `<think>` 段
    text = _strip_think_blocks(text).strip()
    call.finish(text, usage, {"text": text} if text else None, "模型没有输出内容")
    return text


class _LoggedCall:
    def __init__(self, cfg: ModelConfig, messages: list, rec: RunRecorder, node_name: str):
        self.cfg, self.messages, self.rec, self.node_name = cfg, messages, rec, node_name
        self.prompt = {"messages": [{"role": role, "content": content} for role, content in messages]}
        self.meta = {"model": cfg.model_name, "provider": cfg.provider_name}
        self.log = {"node_name": node_name, "provider": cfg.provider_name, "model": cfg.model_name,
                    "messages": self.prompt["messages"], "output_text": None, "parsed": None, "usage": None,
                    "status": "error", "error_summary": None, "duration_ms": None}
        self.started = 0.0
        self.ttft_ms = None

    def _duration(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)

    def run(self, chat_model, on_piece: Callable[[str], None] | None) -> tuple[str, dict | None]:
        self.rec.model_call_count += 1
        self.rec.model_logs.append(self.log)
        self.started = time.perf_counter()
        self.ttft_ms = None

        def _mark_ttft(piece: str) -> None:
            # 首个非空流式片段记为首 token 耗时；空片段不计入
            if self.ttft_ms is None and piece:
                self.ttft_ms = self._duration()
            if on_piece is not None:
                on_piece(piece)

        wrapped = _mark_ttft if on_piece is not None else None
        try:
            text, usage = _call(chat_model, self.messages, wrapped)
        except Exception as exc:  # noqa: BLE001 —— 任意提供方错误都降级处理
            summary = f"{type(exc).__name__}: {exc}"
            self.log.update(error_summary=summary, duration_ms=self._duration(), ttft_ms=self.ttft_ms)
            err_meta = {**self.meta, "ttft_ms": self.ttft_ms}
            self.rec.event("model_call", node_name=self.node_name, status="error", input_summary=self.prompt,
                           duration_ms=self._duration(), error_code="MODEL_CALL_FAILED", error_summary=summary,
                           metadata=err_meta)
            raise ModelCallError(str(exc)) from exc
        if usage:
            self.rec.usages.append({**self.meta, "usage": usage})
        return text, usage

    def finish(self, text: str, usage: dict | None, parsed: dict | None,
               invalid: str = "模型输出不是合法 JSON") -> dict:
        ok = parsed is not None
        duration = self._duration()
        self.log.update(output_text=text, parsed=parsed, usage=usage, duration_ms=duration,
                        status="ok" if ok else "error", error_summary=None if ok else invalid,
                        ttft_ms=self.ttft_ms)
        self.rec.event("model_call", node_name=self.node_name, status="ok" if ok else "error",
                       duration_ms=duration, error_code=None if ok else "MODEL_OUTPUT_INVALID",
                       input_summary=self.prompt, output_summary=parsed if ok else text,
                       metadata={**self.meta, "usage": usage})
        if not ok:
            raise ModelCallError(invalid)
        return parsed


def complete_json(chat_model, messages: list) -> dict:
    """不属于员工运行的模型调用（如后台生成草稿）：只返回解析后的 JSON，不记运行事件。"""
    try:
        resp = chat_model.invoke(messages)
    except Exception as exc:  # noqa: BLE001
        raise ModelCallError(f"{type(exc).__name__}: {exc}") from exc
    parsed = _parse_json(_strip_think_blocks(_message_to_text(resp)))
    if not isinstance(parsed, dict):
        raise ModelCallError("模型输出不是合法 JSON 对象")
    return parsed


def _reasoning_from_message(msg) -> str:
    """从消息 additional_kwargs / response_metadata 取推理字段（流式增量或整段）。"""
    for bag in (
        getattr(msg, "additional_kwargs", None) or {},
        getattr(msg, "response_metadata", None) or {},
    ):
        for key in ("reasoning_content", "reasoning"):
            val = bag.get(key)
            if isinstance(val, str) and val:
                return val
    return ""


def _split_content(content) -> tuple[str, str]:
    """拆内容块为 (thinking, answer)。字符串整段当正文；thinking/reasoning 块进思考。"""
    if isinstance(content, str):
        return "", content
    if not isinstance(content, list):
        return "", ""
    thinks: list[str] = []
    texts: list[str] = []
    for block in content:
        if isinstance(block, str):
            texts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in ("thinking", "reasoning", "reasoning_content"):
            for key in ("thinking", "reasoning", "reasoning_content", "text"):
                val = block.get(key)
                if isinstance(val, str) and val:
                    thinks.append(val)
                    break
            continue
        if kind == "text" or (kind is None and "text" in block):
            texts.append(str(block.get("text") or ""))
    return "\n".join(thinks), "".join(texts)


def _message_to_text(msg) -> str:
    """把一条模型消息收成 `<think>…</think>` + 正文（无思考则只有正文）。"""
    block_think, answer = _split_content(getattr(msg, "content", msg))
    field_think = _reasoning_from_message(msg) if not isinstance(msg, (str, list)) else ""
    thinking = "\n".join(p for p in (block_think, field_think) if p).strip()
    return wrap_think(thinking, answer)


class _ThinkAssembler:
    """把分离的 reasoning 增量与正文增量，拼成带 `<think>` 标签的可见文本流。"""

    def __init__(self) -> None:
        self._thinking = ""
        self._answer = ""
        self._opened = False
        self._closed = False

    def feed_message(self, msg) -> list[str]:
        block_think, answer = _split_content(getattr(msg, "content", ""))
        field_think = _reasoning_from_message(msg)
        pieces: list[str] = []
        for part in (block_think, field_think):
            if part:
                pieces.extend(self._feed_thinking(part))
        if answer:
            pieces.extend(self._feed_answer(answer))
        return pieces

    def close(self) -> list[str]:
        """流结束时若只开了思考未闭合，补上 `</think>`。"""
        if self._opened and not self._closed:
            self._closed = True
            return ["</think>"]
        return []

    def text(self) -> str:
        return wrap_think(self._thinking, self._answer)

    def _feed_thinking(self, piece: str) -> list[str]:
        self._thinking += piece
        if not self._opened:
            self._opened = True
            return [f"<think>{piece}"]
        return [piece]

    def _feed_answer(self, piece: str) -> list[str]:
        out: list[str] = []
        if self._opened and not self._closed:
            self._closed = True
            out.append("</think>\n")
        self._answer += piece
        out.append(piece)
        return out


def _final_text(content) -> str:
    """兼容旧调用：只取正文（不含提供方 reasoning 块）。新逻辑请用 `_message_to_text`。"""
    return _split_content(content)[1]


_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.I | re.S)
_THINK_OPEN_RE = re.compile(r"<think\b[^>]*>", re.I)
_THINK_CLOSE_RE = re.compile(r"</think\s*>", re.I)
_THINK_WRAP_RE = re.compile(r"^<think\b[^>]*>(.*?)</think\s*>\s*(.*)$", re.I | re.S)


def _strip_think_blocks(text: str) -> str:
    """去掉模型泄漏的 `<think>…</think>` 思考段（含未闭合的开标签之后内容）。"""
    cleaned = _THINK_BLOCK_RE.sub("", text or "")
    open_at = _THINK_OPEN_RE.search(cleaned)
    if open_at:
        cleaned = cleaned[: open_at.start()]
    return cleaned.strip()


def _split_think_for_stream(buf: str) -> tuple[str | None, str]:
    """流式拆分：返回 (带标签的思考可见段或 None, 剩余文本)。思考未闭合时剩余为空，避免段内 JSON 泄漏。"""
    open_m = _THINK_OPEN_RE.search(buf or "")
    if not open_m:
        return None, re.sub(r"<[^>]*$", "", buf or "")
    after_open = buf[open_m.end():]
    close_m = _THINK_CLOSE_RE.search(after_open)
    if not close_m:
        inner = re.sub(r"<[^>]*$", "", after_open)
        return f"<think>{inner}", ""
    inner = after_open[: close_m.start()]
    rest = after_open[close_m.end():]
    before = buf[: open_m.start()]
    return f"<think>{inner}</think>", before + rest


def extract_think_inner(text: str) -> str:
    """提取已闭合 `<think>` 段正文（多段合并）。"""
    parts = [m.group(1).strip() for m in re.finditer(
        r"<think\b[^>]*>(.*?)</think\s*>", text or "", re.I | re.S)]
    return "\n\n".join(p for p in parts if p)


def peel_think_wrap(text: str) -> tuple[str, str]:
    """若文本以完整 think 包裹开头，返回 (思考正文, 其余)；否则 ("", 原文)。"""
    m = _THINK_WRAP_RE.match((text or "").lstrip())
    if not m:
        return "", text or ""
    return (m.group(1) or "").strip(), (m.group(2) or "")


def wrap_think(thinking: str, body: str) -> str:
    thinking = (thinking or "").strip()
    body = body or ""
    if not thinking:
        return body
    if not body:
        return f"<think>{thinking}</think>"
    return f"<think>{thinking}</think>\n{body}"


def _attach_thinking(parsed: dict | None, raw: str) -> dict | None:
    """把原文思考段挂到 reply/answer，供终态与历史展示；解析 JSON 仍用去思考后的正文。"""
    if not parsed:
        return parsed
    thinking = extract_think_inner(raw)
    if not thinking:
        return parsed
    out = dict(parsed)
    for key in ("reply", "answer"):
        val = out.get(key)
        if isinstance(val, str) and val.strip():
            if _THINK_OPEN_RE.match(val.lstrip()):
                return out
            out[key] = wrap_think(thinking, val)
            return out
    return out


def _visible_from_parsed(parsed: dict) -> str:
    for key in ("reply", "answer"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _visible_answer_body(visible: str) -> bool:
    _, body = peel_think_wrap(visible)
    return bool((body or "").strip())


def _iter_json_objects(text: str):
    """按花括号平衡扫描文本中的 JSON 对象候选（忽略字符串内括号）。"""
    i, n = 0, len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth, in_str, esc, j = 0, False, False, i
        while j < n:
            ch = text[j]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    yield text[i : j + 1]
                    break
            j += 1
        i = j + 1 if depth == 0 else i + 1


def _loads_dict(candidate: str) -> dict | None:
    """严格 loads；失败再用 json-repair 本地修。修复结果须为非空 dict，避免把垃圾修成 {}。"""
    try:
        value = json.loads(candidate)
    except ValueError:
        value = None
    if isinstance(value, dict):
        return value
    try:
        from json_repair import repair_json

        repaired = repair_json(candidate, return_objects=True)
    except Exception:  # noqa: BLE001 — 修复库异常视为修失败
        return None
    if isinstance(repaired, dict) and repaired:
        return repaired
    return None


def _parse_json_objects(text: str) -> dict | None:
    last: dict | None = None
    for candidate in _iter_json_objects(text or ""):
        value = _loads_dict(candidate)
        if value is not None:
            last = value
    return last


def _parse_json(text: str) -> dict | None:
    """解析模型 JSON：优先取 `</think>` 之外的对象；没有则回退到全文最后一个合法对象。
    每个候选先严格 loads，失败再 json-repair 本地修。
    未转义引号可能打乱花括号扫描时，再对去 think 后的全文做一次本地修。"""
    without_think = _THINK_BLOCK_RE.sub("", text or "")
    parsed = _parse_json_objects(without_think)
    if parsed is not None:
        return parsed
    parsed = _parse_json_objects(text)
    if parsed is not None:
        return parsed
    body = without_think.strip() or (text or "").strip()
    return _loads_dict(body) if body else None
