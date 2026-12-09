import time
from types import SimpleNamespace

from oa_agent.runtime.llm import ModelConfig, invoke_json


class _Rec:
    def __init__(self):
        self.model_call_count = 0
        self.model_logs = []
        self.usages = []
        self.events = []

    def event(self, *args, **kwargs):
        self.events.append((args, kwargs))


class _SlowStream:
    """先睡再吐首包，再吐 JSON 正文。"""

    def stream(self, messages):
        time.sleep(0.05)
        yield SimpleNamespace(
            content='{"action":"chat","reply":"hi"}',
            additional_kwargs={},
            usage_metadata={"input_tokens": 1, "output_tokens": 2},
            response_metadata={},
        )


def test_logged_call_records_ttft_on_first_stream_piece():
    rec = _Rec()
    cfg = ModelConfig("p", "http://x", None, 10, "m", {})
    pieces: list[str] = []
    out = invoke_json(_SlowStream(), cfg, [("human", "q")], rec, "understand", on_delta=pieces.append)
    assert out.get("reply") == "hi" or out.get("action") == "chat"
    log = rec.model_logs[-1]
    assert log["status"] == "ok"
    assert isinstance(log["ttft_ms"], int)
    assert log["ttft_ms"] >= 40
    assert log["duration_ms"] is not None
    assert log["ttft_ms"] <= log["duration_ms"]


def test_logged_call_ttft_none_on_invoke_only():
    class _InvokeOnly:
        def invoke(self, messages):
            return SimpleNamespace(
                content='{"action":"chat","reply":"x"}',
                response_metadata={"token_usage": {"prompt_tokens": 1, "completion_tokens": 1}},
                additional_kwargs={},
                usage_metadata=None,
            )

    rec = _Rec()
    cfg = ModelConfig("p", "http://x", None, 10, "m", {})
    invoke_json(_InvokeOnly(), cfg, [("human", "q")], rec, "understand")
    assert rec.model_logs[-1]["ttft_ms"] is None
