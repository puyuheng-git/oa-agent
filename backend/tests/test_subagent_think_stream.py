import time
from types import SimpleNamespace

from oa_agent.runtime.llm import ModelConfig, ThinkOnlyStream, invoke_json, invoke_json_failover, invoke_json_with_repair
from tests.test_chat import chat, office  # noqa: F401  SSE 直连用例需要 chat 夹具


class _Rec:
    def __init__(self):
        self.model_call_count = 0
        self.model_logs = []
        self.usages = []
        self.events = []

    def event(self, *a, **k):
        self.events.append((a, k))


def test_think_only_stream_emits_think_not_json_body():
    pieces = []
    s = ThinkOnlyStream(pieces.append)
    s.feed("<think>先想")
    s.feed("一下</think>\n{\"status\":\"done\",\"result\":\"机密结论\"}")
    joined = "".join(pieces)
    assert "先想" in joined and "一下" in joined
    assert "机密结论" not in joined
    assert "status" not in joined


def test_invoke_json_on_think_records_ttft_without_main_delta():
    class _Stream:
        def stream(self, messages):
            time.sleep(0.05)
            yield SimpleNamespace(
                content="",
                additional_kwargs={"reasoning_content": "分析页面"},
                usage_metadata=None,
                response_metadata={},
            )
            yield SimpleNamespace(
                content='{"status":"done","result":"ok","facts":[]}',
                additional_kwargs={},
                usage_metadata={"input_tokens": 1, "output_tokens": 2},
                response_metadata={},
            )

    rec = _Rec()
    cfg = ModelConfig("p", "http://x", None, 10, "m", {})
    thinks, deltas = [], []
    out = invoke_json(
        _Stream(), cfg, [("human", "q")], rec, "subagent",
        on_delta=None,
        on_think=thinks.append,
    )
    assert out.get("status") == "done" or "result" in out
    joined_thinks = "".join(thinks)
    assert "分析页面" in joined_thinks
    assert '"status"' not in joined_thinks
    assert '"result"' not in joined_thinks
    assert deltas == []  # 未接 on_delta
    log = rec.model_logs[-1]
    assert isinstance(log.get("ttft_ms"), int)
    assert log["ttft_ms"] >= 40


class _InvokeOnly:
    def __init__(self, content='{"status":"done","result":"ok"}'):
        self.content = content

    def invoke(self, messages):
        return SimpleNamespace(
            content=self.content,
            response_metadata={"token_usage": {"prompt_tokens": 1, "completion_tokens": 1}},
            additional_kwargs={},
            usage_metadata=None,
        )


class _Boom:
    def invoke(self, messages):
        raise ConnectionError("down")


def test_invoke_json_call_meta_marks_subagent():
    rec = _Rec()
    cfg = ModelConfig("p", "http://x", None, 10, "m", {})
    meta = {"call_kind": "subagent", "subagent_label": "表格工人", "subagent_type": None, "subagent_id": "w1"}
    invoke_json(_InvokeOnly(), cfg, [("human", "q")], rec, "subagent", call_meta=meta)
    log = rec.model_logs[-1]
    assert log["call_kind"] == "subagent"
    assert log["subagent_label"] == "表格工人"
    assert log["subagent_id"] == "w1"
    assert "subagent_type" not in log


def test_call_meta_copied_onto_failover_and_repair_attempts():
    rec = _Rec()
    primary = ModelConfig("p", "http://x", None, 10, "m1", {}, 1)
    backup = ModelConfig("p", "http://x", None, 10, "m2", {}, 2)
    meta = {"call_kind": "subagent", "subagent_label": "查表"}
    out = invoke_json_failover(
        [(_Boom(), primary), (_InvokeOnly('{"reply":"hi"}'), backup)],
        [("human", "q")], rec, "subagent", call_meta=meta,
    )
    assert out.get("reply") == "hi"
    assert [row.get("call_kind") for row in rec.model_logs] == ["subagent", "subagent"]
    assert rec.model_logs[-1]["subagent_label"] == "查表"

    class _FixOnRetry:
        def __init__(self):
            self.n = 0

        def invoke(self, messages):
            self.n += 1
            content = "not json" if self.n == 1 else '{"reply":"ok"}'
            return SimpleNamespace(
                content=content,
                response_metadata={},
                additional_kwargs={},
                usage_metadata=None,
            )

    rec2 = _Rec()
    repaired = invoke_json_with_repair(
        [(_FixOnRetry(), primary)],
        [("human", "q")], rec2, "subagent", max_repairs=1, call_meta=meta,
    )
    # 第一次非法 JSON 失败，纠错后再成功；两次 log 都带标记
    assert repaired.get("reply") == "ok"
    assert len(rec2.model_logs) == 2
    assert all(row.get("call_kind") == "subagent" for row in rec2.model_logs)


def test_call_meta_whitelists_and_truncates_to_column_limits():
    rec = _Rec()
    cfg = ModelConfig("p", "http://x", None, 10, "m", {})
    meta = {
        "call_kind": "subagent-extra-long-kind",
        "subagent_label": "标" * 80,
        "subagent_type": "t" * 40,
        "subagent_id": "i" * 90,
        "secret": "机密结论",
        "node_name": "hijack",
        "subagent_extra": "nope",
    }
    invoke_json(_InvokeOnly(), cfg, [("human", "q")], rec, "subagent", call_meta=meta)
    log = rec.model_logs[-1]
    assert log["call_kind"] == "subagent-extra-l"
    assert len(log["call_kind"]) == 16
    assert log["subagent_label"] == "标" * 64
    assert log["subagent_type"] == "t" * 32
    assert log["subagent_id"] == "i" * 64
    assert log["node_name"] == "subagent"
    assert "secret" not in log
    assert "subagent_extra" not in log
    assert "机密结论" not in log.values()


def test_flush_clips_call_meta_columns():
    from oa_agent.observability.conversation import _call_meta_columns

    meta = _call_meta_columns({
        "call_kind": "x" * 30,
        "subagent_label": "标" * 90,
        "subagent_type": None,
        "extra": "nope",
    })
    assert meta["call_kind"] == "x" * 16
    assert meta["subagent_label"] == "标" * 64
    assert "subagent_type" not in meta
    assert "extra" not in meta


class _ThinkThenJson:
    """流式：思考段之后才是含机密 result 的 JSON。"""

    def stream(self, messages):
        yield SimpleNamespace(
            content="",
            additional_kwargs={"reasoning_content": "先看表头"},
            usage_metadata=None,
            response_metadata={},
        )
        yield SimpleNamespace(
            content='{"status":"done","result":"机密结论","facts":[]}',
            additional_kwargs={},
            usage_metadata={"input_tokens": 1, "output_tokens": 2},
            response_metadata={},
        )


class _AskCtx:
    def __init__(self, model):
        from oa_agent.runtime.graphs.oa_assistant import RunContext

        self.recorder = _Rec()
        self.payloads: list[dict] = []
        self.on_subagent_delta = self.payloads.append
        self._model = model
        self._cfg = ModelConfig("p", "http://x", None, 10, "m", {})
        self.emit_subagent_delta = RunContext.emit_subagent_delta.__get__(self, _AskCtx)

    def candidates(self, router=False):
        return [(self._model, self._cfg)]

    def num(self, key):
        return 0


def test_make_ask_json_streams_think_without_result_and_marks_log():
    from oa_agent.runtime.subagents.api import make_ask_json

    ctx = _AskCtx(_ThinkThenJson())
    record = SimpleNamespace(
        subagent_id="i" * 90,
        type="page",
        label="页" * 80,
    )
    out = make_ask_json(ctx, record)([("human", "看这页")])
    assert out.get("status") == "done"
    assert out.get("result") == "机密结论"
    joined = "".join(p["text"] for p in ctx.payloads)
    assert ctx.payloads
    assert "先看表头" in joined
    assert "机密结论" not in joined
    assert '"result"' not in joined
    assert all(p["type"] == "page" and p["subagent_id"] == record.subagent_id for p in ctx.payloads)
    assert ctx.payloads[0]["label"] == "页" * 80
    log = ctx.recorder.model_logs[-1]
    assert log["node_name"] == "subagent"
    assert log["call_kind"] == "subagent"
    assert log["subagent_type"] == "page"
    assert log["subagent_label"] == "页" * 64
    assert log["subagent_id"] == "i" * 64
    assert "机密结论" not in (log.get("subagent_label") or "")


def test_emit_subagent_delta_skips_empty_and_unwired():
    from oa_agent.runtime.graphs.oa_assistant import RunContext

    payloads = []
    ctx = SimpleNamespace(on_subagent_delta=payloads.append)
    RunContext.emit_subagent_delta(ctx, subagent_id="sa1", type_name="page", label="", text="想")
    RunContext.emit_subagent_delta(ctx, subagent_id="sa1", type_name="page", label="页面", text="")
    assert payloads == [{"subagent_id": "sa1", "type": "page", "label": "page", "text": "想"}]
    silent = SimpleNamespace(on_subagent_delta=None)
    RunContext.emit_subagent_delta(silent, subagent_id="sa1", type_name="page", label="页面", text="想")


def test_execute_run_publishes_subagent_delta(monkeypatch):
    import threading
    from types import SimpleNamespace as NS

    from oa_agent.chat import service
    from oa_agent.runtime.run_stream import MemoryRunStream, subscribe

    stream = MemoryRunStream()
    run = NS(run_id="run-1", thread_id="thr-1", oa="zhangsan", run_status="running", started_at=None)
    received: list[tuple[str, dict]] = []

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def scalar(self, *args, **kwargs):
            return run

    rt = NS(
        session=lambda: _DB(),
        tenant_id="dscpa",
        engine=NS(sink=None, runs=NS(transition=lambda *a, **k: None)),
        run_stream=stream,
    )

    def fake_drive(*args, **kwargs):
        kwargs["on_subagent_delta"]({
            "subagent_id": "sa1",
            "type": "page",
            "label": "页面理解",
            "text": "先看表头",
        })
        return {"run_id": "run-1"}

    monkeypatch.setattr(service, "employee_session", lambda _rt, _run: (NS(), {"message": "hi"}, ""))
    monkeypatch.setattr(service, "current_release", lambda _rt: NS(config={}))
    monkeypatch.setattr(service.multi_agent, "domains_from_config", lambda config: [])
    monkeypatch.setattr(service.multi_agent, "pick_domain", lambda message, domains: NS(name="general"))
    monkeypatch.setattr(service, "attach_progress", lambda *a, **k: None)
    monkeypatch.setattr(service, "_drive", fake_drive)

    def reader() -> None:
        for event, data in subscribe(stream, "run-1", heartbeat_sec=30):
            if event:
                received.append((event, data))
            if event == "subagent_delta":
                return

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    for _ in range(50):
        if stream.subscriber_count("run-1") > 0:
            break
        threading.Event().wait(0.02)
    service.execute_run(rt, "run-1", {})
    t.join(timeout=2)
    assert not t.is_alive()
    assert received[0][0] == "subagent_delta"
    assert received[0][1]["text"] == "先看表头"
    assert "机密结论" not in received[0][1]["text"]


def test_direct_sse_forwards_subagent_delta(chat, monkeypatch):
    import json
    import uuid

    from oa_agent.chat import service as chat_service
    from tests.test_chat import open_chat

    def fake_handle(*args, **kwargs):
        cb = kwargs.get("on_subagent_delta")
        assert cb is not None
        cb({
            "subagent_id": "sa1",
            "type": "page",
            "label": "页面理解",
            "text": "先看表头",
        })
        return {
            "run_id": "run_sse",
            "run_status": "succeeded",
            "reply": {"type": "text", "content": "ok", "data": None},
        }

    monkeypatch.setattr(chat_service, "_queue_enabled", lambda rt: False)
    monkeypatch.setattr("oa_agent.chat.router.handle_message", fake_handle)
    r = chat.post(
        "/v1/chat/messages/stream",
        headers=open_chat(chat),
        json={"message": "看这页", "client_msg_id": uuid.uuid4().hex},
    )
    assert r.status_code == 200, r.text
    events = []
    for block in r.text.split("\n\n"):
        lines = [x for x in block.splitlines() if x and not x.startswith(":")]
        if len(lines) < 2:
            continue
        events.append((lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: "))))
    kinds = [e for e, _ in events]
    assert "subagent_delta" in kinds
    payload = next(d for e, d in events if e == "subagent_delta")
    assert payload["text"] == "先看表头"
    assert payload["subagent_id"] == "sa1"
    assert "机密结论" not in payload["text"]
    assert kinds[-1] == "done"