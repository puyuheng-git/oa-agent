"""builtin subagent_spawn_batch / subagent_await（mock 调度与 spawn）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from oa_agent.executor.builtin_runtime import BuiltinRuntime
from oa_agent.executor.executor import Identity, ToolError
from oa_agent.executor.registry import ToolSpec
from oa_agent.runtime.graphs import oa_assistant as travel_query
from oa_agent.runtime.subagents.scheduler import reset_global_slot


def _ctx(*, scheduler: bool = True, recorder=None):
    cfg = dict(travel_query.DEFAULT_CONFIG)
    cfg["scheduler_enabled"] = scheduler
    return SimpleNamespace(config=cfg, should_cancel=lambda: False, recorder=recorder)


def _runtime(ctx):
    return BuiltinRuntime(resolve_run_context=lambda _rid: ctx)


def _spec(builtin_id: str) -> ToolSpec:
    name = "builtin." + builtin_id.replace("sys.", "", 1)
    return ToolSpec(
        name=name,
        method="",
        path="",
        version="builtin",
        schema_hash="",
        risk_level="medium",
        requires_confirmation=False,
        timeout_seconds=30,
        inject_identity_fields=(),
        top_level_fields=(),
        query_params_field=None,
        model_params={},
        result_kind="text",
        result_fields=("text",),
        kind="builtin",
        builtin_id=builtin_id,
    )


def _identity(run_id: str = "run_t1") -> Identity:
    return Identity(oa="u1", authorization="", run_id=run_id)


def test_spawn_batch_requires_scheduler_enabled():
    ctx = _ctx(scheduler=False)
    rt = _runtime(ctx)
    with pytest.raises(ToolError, match="调度器未启用"):
        rt.call(
            _spec("sys.subagent_spawn_batch"),
            {"tasks": [{"type": "general", "goal": "g"}]},
            identity=_identity(),
        )


def test_spawn_batch_rejects_page():
    ctx = _ctx()
    rt = _runtime(ctx)
    with pytest.raises(ToolError, match="page"):
        rt.call(
            _spec("sys.subagent_spawn_batch"),
            {"tasks": [{"type": "page", "goal": "看页面"}]},
            identity=_identity(),
        )


def test_spawn_batch_wait_invokes_spawn_and_run(monkeypatch):
    reset_global_slot()
    ctx = _ctx()
    calls: list[dict] = []

    def fake_spawn(run_ctx, *, type_name, goal, input_material="", label=""):
        assert run_ctx is ctx
        calls.append(
            {"type": type_name, "goal": goal, "input": input_material, "label": label}
        )
        idx = len(calls)
        return {
            "ok": True,
            "subagent_id": f"sa_mock_{idx}",
            "type": type_name,
            "status": "done",
            "result": f"r{idx}",
            "facts": [],
            "text": f"结论{idx}",
        }

    monkeypatch.setattr(
        "oa_agent.runtime.subagents.api.spawn_and_run",
        fake_spawn,
    )
    rt = _runtime(ctx)
    out = rt.call(
        _spec("sys.subagent_spawn_batch"),
        {
            "wait": True,
            "tasks": [
                {"type": "explore", "goal": "a", "task_key": "a"},
                {"type": "general", "goal": "b", "task_key": "b", "depends_on": ["a"]},
            ],
        },
        identity=_identity(),
    )
    assert out["batch_id"]
    assert len(out["tasks"]) == 2
    assert calls[0]["goal"] == "a"
    keys = {t["task_key"] for t in out["tasks"]}
    assert keys == {"a", "b"}
    assert all(t["status"] == "done" for t in out["tasks"])
    assert "批次" in out["text"]
    assert "text" not in out["tasks"][0]


def test_await_after_submit_without_wait(monkeypatch):
    reset_global_slot()
    ctx = _ctx()
    monkeypatch.setattr(
        "oa_agent.runtime.subagents.api.spawn_and_run",
        lambda _ctx, **kw: {
            "ok": True,
            "subagent_id": "sa_x",
            "type": kw.get("type_name"),
            "status": "done",
            "result": kw.get("goal"),
            "text": kw.get("goal"),
        },
    )
    rt = _runtime(ctx)
    submitted = rt.call(
        _spec("sys.subagent_spawn_batch"),
        {"tasks": [{"type": "verify", "goal": "核对", "task_key": "v1"}]},
        identity=_identity(),
    )
    batch_id = submitted["batch_id"]
    waited = rt.call(
        _spec("sys.subagent_await"),
        {"batch_id": batch_id, "task_keys": ["v1"]},
        identity=_identity(),
    )
    assert waited["batch_id"] == batch_id
    assert len(waited["tasks"]) == 1
    assert waited["tasks"][0]["task_key"] == "v1"
    assert waited["tasks"][0]["result"] == "核对"


def test_spawn_batch_degrades_when_scheduler_submit_fails(monkeypatch):
    reset_global_slot()
    events: list[dict] = []

    class Rec:
        def event(self, event_type, **kwargs):
            events.append({"type": event_type, **kwargs})

    ctx = _ctx(recorder=Rec())
    calls: list[str] = []

    def fake_spawn(_ctx, *, type_name, goal, input_material="", label=""):
        calls.append(goal)
        return {
            "ok": True,
            "subagent_id": f"sa_{goal}",
            "type": type_name,
            "status": "done",
            "result": goal,
            "text": "长 transcript",
            "facts": [],
        }

    monkeypatch.setattr(
        "oa_agent.runtime.subagents.api.spawn_and_run",
        fake_spawn,
    )

    rt = _runtime(ctx)
    orig_ensure = rt._ensure_fanout_scheduler

    def broken_scheduler(c):
        sched = orig_ensure(c)

        def boom(_specs):
            raise RuntimeError("parallel pool broken")

        sched.submit = boom  # type: ignore[method-assign]
        return sched

    monkeypatch.setattr(rt, "_ensure_fanout_scheduler", broken_scheduler)

    out = rt.call(
        _spec("sys.subagent_spawn_batch"),
        {
            "wait": True,
            "tasks": [
                {"type": "general", "goal": "g1", "task_key": "g1"},
                {"type": "general", "goal": "g2", "task_key": "g2"},
            ],
        },
        identity=_identity(),
    )
    assert out.get("degraded") is True
    assert len(out["tasks"]) == 2
    assert calls == ["g1", "g2"]
    assert {t["result"] for t in out["tasks"]} == {"g1", "g2"}
    assert events and events[0]["type"] == "scheduler_degraded"
    deg_meta = events[0].get("metadata") or {}
    assert deg_meta.get("kind") == "scheduler"
    assert deg_meta.get("batch_id")
    assert deg_meta.get("status") == "degraded"


def test_spawn_batch_wait_emits_scheduler_progress(monkeypatch):
    reset_global_slot()
    events: list[dict] = []

    class Rec:
        def event(self, event_type, **kwargs):
            events.append({"type": event_type, **kwargs})

    ctx = _ctx(recorder=Rec())

    def fake_spawn(_ctx, *, type_name, goal, input_material="", label=""):
        return {
            "ok": True,
            "subagent_id": "sa_1",
            "type": type_name,
            "status": "done",
            "result": goal,
            "text": goal,
            "facts": [],
        }

    monkeypatch.setattr(
        "oa_agent.runtime.subagents.api.spawn_and_run",
        fake_spawn,
    )
    rt = _runtime(ctx)
    out = rt.call(
        _spec("sys.subagent_spawn_batch"),
        {"wait": True, "tasks": [{"type": "general", "goal": "g", "task_key": "g"}]},
        identity=_identity(),
    )
    batch_id = out["batch_id"]
    prog = [e for e in events if e["type"] == "scheduler_progress"]
    assert any(e.get("metadata", {}).get("status") == "submitted" for e in prog)
    done = [e for e in prog if e.get("metadata", {}).get("status") == "batch_done"]
    assert done and done[0]["metadata"]["batch_id"] == batch_id
    task_done = [e for e in prog if e.get("metadata", {}).get("task_key") == "g"]
    assert task_done and task_done[0]["metadata"]["status"] == "done"