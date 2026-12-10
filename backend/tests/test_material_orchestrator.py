import threading
import time
from types import SimpleNamespace

from oa_agent.runtime.material.orchestrator import prepare_materials
from oa_agent.runtime.material.page_tiers import PageL1Failed
from oa_agent.runtime.subagents.snapshot import PAGE_SNAPSHOT_END, PAGE_SNAPSHOT_START


class _Rec:
    def __init__(self):
        self.events = []

    def event(self, *a, **k):
        self.events.append((a, k))


def _snap_msg(employee: str, body: str) -> str:
    return f"{employee}\n\n{PAGE_SNAPSHOT_START}\n{body}\n{PAGE_SNAPSHOT_END}"


def test_material_progress_metadata_stable(monkeypatch):
    def fake_l1(*a, **k):
        from oa_agent.runtime.material.view import MaterialEntry, new_material_id

        return MaterialEntry(material_id=new_material_id(), kind="page_l1", digest="L1")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", fake_l1)
    msg = _snap_msg("问", "# T\n|a|\n")
    rec = _Rec()
    ctx = SimpleNamespace(config={"page_tier_enabled": True}, recorder=rec)
    prepare_materials(ctx, msg)
    material_events = [k for a, k in rec.events if a and a[0] == "material_progress"]
    assert material_events, "应有 material_progress"
    for payload in material_events:
        meta = payload.get("metadata") or {}
        assert meta.get("kind") == "material"
        assert meta.get("node")
        assert meta.get("status")
        assert payload.get("status") == meta.get("status")


def test_prepare_l1_success(monkeypatch):
    l2_calls = {"n": 0}

    def boom(*a, **k):
        l2_calls["n"] += 1
        raise AssertionError("L2 must not run by default")

    monkeypatch.setattr("oa_agent.runtime.subagents.api.spawn_and_run", boom)

    def fake_l1(*a, **k):
        from oa_agent.runtime.material.view import MaterialEntry, new_material_id

        return MaterialEntry(material_id=new_material_id(), kind="page_l1", digest="L1摘要")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", fake_l1)
    msg = _snap_msg("看看排名", "# T\n|a|b|\n|1|2|\n")
    ctx = SimpleNamespace(
        config={"page_tier_enabled": True, "page_auto_l2": False},
        recorder=_Rec(),
    )
    view = prepare_materials(ctx, msg)
    assert view.employee == "看看排名"
    assert view.page is not None and view.page.kind == "page_l1"
    assert l2_calls["n"] == 0


def test_prepare_l1_error_keeps_l0(monkeypatch):
    monkeypatch.setattr(
        "oa_agent.runtime.subagents.api.spawn_and_run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no l2")),
    )

    def fail_l1(*a, **k):
        raise PageL1Failed("mock")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", fail_l1)
    msg = _snap_msg("问", "# 标题\n|x|\n")
    ctx = SimpleNamespace(config={"page_tier_enabled": True}, recorder=_Rec())
    view = prepare_materials(ctx, msg)
    assert view.page is not None and view.page.kind == "page_l0"
    assert "标题" in view.page.digest


def test_prepare_escalate_runs_l2_once(monkeypatch):
    monkeypatch.setattr(
        "oa_agent.runtime.material.orchestrator.run_page_l1",
        lambda *a, **k: (_ for _ in ()).throw(PageL1Failed("skip")),
    )
    calls = {"n": 0}

    def fake_spawn(*a, **k):
        calls["n"] += 1
        return {"text": "深层理解"}

    monkeypatch.setattr("oa_agent.runtime.subagents.api.spawn_and_run", fake_spawn)
    rows = "|a|b|\n" + "\n".join(f"|{i}|x|" for i in range(90))
    msg = _snap_msg("核对全部", rows)
    ctx = SimpleNamespace(
        config={"page_tier_enabled": True, "page_auto_l2": True, "page_escalate_row_threshold": 80},
        recorder=_Rec(),
    )
    view = prepare_materials(ctx, msg)
    assert view.page.kind == "page_l2"
    assert calls["n"] == 1
    mid = view.page.material_id
    view2 = prepare_materials(ctx, msg)
    assert calls["n"] == 1
    assert view2.page.kind == "page_l2"
    assert view2.page.material_id == mid


def test_prepare_no_snapshot():
    ctx = SimpleNamespace(config={}, recorder=None)
    view = prepare_materials(ctx, "你好")
    assert view.employee == "你好"
    assert view.page is None


def test_page_l1_timeout_degrades_to_l0(monkeypatch):
    import time

    def slow_l1(*a, **k):
        time.sleep(0.2)
        from oa_agent.runtime.material.view import MaterialEntry, new_material_id

        return MaterialEntry(material_id=new_material_id(), kind="page_l1", digest="不应出现")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", slow_l1)
    msg = _snap_msg("问", "# 标题\n|x|\n")
    ctx = SimpleNamespace(
        config={
            "page_tier_enabled": True,
            "material_node_timeout_ms": 50,
            "material_max_parallel": 2,
        },
        recorder=_Rec(),
    )
    view = prepare_materials(ctx, msg)
    assert view.page is not None and view.page.kind == "page_l0"
    assert "标题" in view.page.digest


def test_prepare_materials_respects_run_cancel(monkeypatch):
    """run 取消应传入 DAG await，阻止后续节点长时间占用。"""
    cancel = threading.Event()
    started = threading.Event()

    def slow_l1(*a, **k):
        started.set()
        time.sleep(0.3)
        from oa_agent.runtime.material.view import MaterialEntry, new_material_id

        return MaterialEntry(material_id=new_material_id(), kind="page_l1", digest="不应完成")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", slow_l1)
    msg = _snap_msg("问", "# 标题\n|x|\n")
    ctx = SimpleNamespace(
        config={
            "page_tier_enabled": True,
            "material_node_timeout_ms": 60_000,
            "material_max_parallel": 1,
        },
        recorder=_Rec(),
        should_cancel=cancel.is_set,
    )
    result: dict = {}

    def run() -> None:
        result["view"] = prepare_materials(ctx, msg)

    worker = threading.Thread(target=run)
    worker.start()
    assert started.wait(timeout=3.0), "L1 应已启动"
    cancel.set()
    worker.join(timeout=8.0)
    assert not worker.is_alive()
    view = result.get("view")
    assert view is not None
    assert view.page is not None
    assert view.page.digest != "不应完成"


def test_idempotent_material_id_same_snapshot(monkeypatch):
    def fake_l1(*a, **k):
        from oa_agent.runtime.material.view import MaterialEntry, new_material_id

        return MaterialEntry(material_id=new_material_id(), kind="page_l1", digest="L1稳")

    monkeypatch.setattr("oa_agent.runtime.material.orchestrator.run_page_l1", fake_l1)
    msg = _snap_msg("同页", "# H\n|a|\n")
    ctx = SimpleNamespace(config={"page_tier_enabled": True}, recorder=_Rec())
    v1 = prepare_materials(ctx, msg)
    v2 = prepare_materials(ctx, msg)
    assert v1.page.material_id == v2.page.material_id
    assert v2.page.kind == "page_l1"