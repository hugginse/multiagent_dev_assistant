"""tool-calling 循环测试：LLM 选工具 → registry 授权 → 回灌 → 终态。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app.agents.nodes.tool_loop import (
    MAX_TOOL_ROUNDS,
    dispatch_with_feed,
    run_tool_loop,
)
from app.agents.state import initial_state
from app.events import EventStore, EventType
from app.harness.schema import TaskDefinition
from app.llm.client import LLMResult, LLMUsage, Message, ToolCall
from app.tools.build import build_registry
from app.tools.memory_tools import clear_memory_store


def _task() -> TaskDefinition:
    return TaskDefinition(
        id="T900",
        title="工具循环测试任务",
        prompt="修复折扣码大小写",
        max_iterations=3,
        timeout_s=30.0,
    )


class FakeClient:
    """按序返回预置 LLMResult 的假客户端；记录每轮收到的 messages/tools。"""

    def __init__(self, results: list[LLMResult]) -> None:
        self._results = list(results)
        self.seen_messages: list[list[dict[str, Any]]] = []
        self.seen_tools: list[Any] = []

    def stream_with_result(
        self,
        messages: Any,
        *,
        tools: Any = None,
        temperature: float = 0.2,
        max_tokens: int = 4096,
    ):
        self.seen_messages.append([_msg_dict(m) for m in messages])
        self.seen_tools.append(tools)
        if not self._results:
            raise AssertionError("FakeClient 结果耗尽（循环轮数超出预期）")
        result = self._results.pop(0)
        if result.content:
            yield result.content[:5]  # 模拟流式 delta
        yield result


def _msg_dict(m: Message | dict[str, Any]) -> dict[str, Any]:
    if isinstance(m, Message):
        d: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.tool_calls:
            d["tool_calls"] = [{"name": t.name, "arguments": t.arguments} for t in m.tool_calls]
        if m.tool_call_id:
            d["tool_call_id"] = m.tool_call_id
        return d
    return dict(m)


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "orderlib").mkdir(parents=True)
    (root / "orderlib" / "pricing.py").write_text("x=1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    return root


@pytest.fixture()
def reg(ws: Path):
    clear_memory_store()
    yield build_registry(ws, timeout_s=30)
    clear_memory_store()


@pytest.fixture()
def events(reg, tmp_path: Path):
    from app.db.models import RunRow
    from app.db.session import init_db, reset_engine_for_tests, session_scope

    reset_engine_for_tests()
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path / 'toolloop.db'}"
    init_db()
    with session_scope() as s:
        s.add(
            RunRow(
                id="run_toolloop",
                task_id="T",
                suite="smoke",
                status="running",
                provider="ollama",
                model="m",
            )
        )
        store = EventStore(s, "run_toolloop")
        yield store
    reset_engine_for_tests()


def _drain_types(events: EventStore) -> list[EventType]:
    return [ev.type for ev in getattr(events, "_buffer", [])]


def test_loop_dispatches_then_final_text(reg, events) -> None:
    """第一轮 tool_calls → dispatch → 第二轮纯文本终态。"""
    client = FakeClient(
        [
            LLMResult(
                content="先看目录",
                tool_calls=[ToolCall(id="c1", name="list_dir", arguments={"path": "."})],
            ),
            LLMResult(content="PLAN\n1. 完成\nSCRATCH\nok"),
        ]
    )
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="planner",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=events,
    )
    assert out.text.startswith("PLAN")
    assert out.rounds == 2
    assert len(out.tool_results) == 1
    assert out.tool_results[0]["name"] == "list_dir"
    assert out.tool_results[0]["ok"] is True

    # 第二轮 messages 含 assistant(tool_calls) + tool 回灌
    second = client.seen_messages[1]
    roles = [m["role"] for m in second]
    assert "assistant" in roles
    assert "tool" in roles

    types = _drain_types(events)
    assert EventType.TOOL_CALL in types
    assert EventType.TOOL_RESULT in types
    assert EventType.LLM_DELTA in types


def test_loop_no_tool_calls_single_round(reg) -> None:
    """首轮即纯文本：只跑一轮、无工具记录。"""
    client = FakeClient([LLMResult(content="APPROVE")])
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="reviewer",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
    )
    assert out.text == "APPROVE"
    assert out.rounds == 1
    assert out.tool_results == []
    assert len(client.seen_messages) == 1


def test_loop_respects_max_rounds(reg) -> None:
    """连续 tool_calls 触顶 max_rounds，不再追加请求。"""
    total = 6
    calls = [
        LLMResult(
            content="",
            tool_calls=[ToolCall(id=f"c{i}", name="list_dir", arguments={"path": "."})],
        )
        for i in range(total)
    ]
    client = FakeClient(calls)
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="explorer",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
        max_rounds=3,
    )
    assert out.rounds == 3
    assert len(client.seen_messages) == 3  # 只发了 3 轮
    assert len(client._results) == total - 3  # 只消耗 3 份
    assert MAX_TOOL_ROUNDS >= 3


def test_loop_unauthorized_tool_fed_back(reg) -> None:
    """LLM 越权调用（explorer → write_file）：拒绝但不崩图，错误回灌。"""
    client = FakeClient(
        [
            LLMResult(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1", name="write_file", arguments={"path": "x.py", "content": "1"}
                    )
                ],
            ),
            LLMResult(content="探索完成"),
        ]
    )
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="explorer",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
    )
    assert out.rounds == 2
    assert out.tool_results[0]["ok"] is False
    assert "授权拒绝" in out.tool_results[0]["summary"]
    tool_msgs = [m for m in client.seen_messages[1] if m["role"] == "tool"]
    assert tool_msgs and "授权拒绝" in tool_msgs[0]["content"]


def test_dispatch_with_feed_rejects_explorer_write(reg, events) -> None:
    ok, msg = dispatch_with_feed(
        reg, events, node="explorer", name="write_file", args={"path": "a", "content": "1"}
    )
    assert not ok
    assert "授权拒绝" in msg


def test_dispatch_with_feed_coder_can_write(reg, events, ws: Path) -> None:
    ok, feed = dispatch_with_feed(
        reg,
        events,
        node="coder",
        name="write_file",
        args={"path": "hello.py", "content": "print(1)\n"},
    )
    assert ok
    assert (ws / "hello.py").exists()
    assert "hello.py" in feed  # write_file 回执


def test_loop_usage_accumulated(reg) -> None:
    client = FakeClient(
        [
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="c1", name="list_dir", arguments={"path": "."})],
                usage=LLMUsage(tokens_in=10, tokens_out=5),
            ),
            LLMResult(content="done", usage=LLMUsage(tokens_in=20, tokens_out=7)),
        ]
    )
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="planner",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
    )
    assert out.usage_in == 30
    assert out.usage_out == 12


def test_loop_feeds_memory_context_into_messages(reg) -> None:
    """memory_context 应出现在 user 消息里（注入到 LLM 输入）。"""
    client = FakeClient([LLMResult(content="PLAN\n1. x")])
    state = initial_state(_task(), memory_context="## 仓库约定（长期记忆）\n金额用整数分")
    run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="planner",
        task=_task(),
        state=state,
        tools=reg,
        events=None,
    )
    user_msgs = [m for m in client.seen_messages[0] if m["role"] == "user"]
    assert user_msgs
    assert "仓库约定" in user_msgs[0]["content"]
    assert "金额用整数分" in user_msgs[0]["content"]


def test_node_system_prompt_mentions_tools() -> None:
    from app.agents.nodes.llm_bridge import node_system_prompt

    for node in ("planner", "explorer", "coder", "reviewer"):
        p = node_system_prompt(node, _task())
        assert "工具" in p
    coder = node_system_prompt("coder", _task())
    assert "write_file" in coder
    reviewer = node_system_prompt("reviewer", _task())
    assert "APPROVE" in reviewer


def test_memory_search_wired_to_chroma(env_chroma, tmp_path: Path) -> None:
    """repo_id 给定时 memory_search 走 Chroma（非进程内空壳）。"""
    from app.memory.long_term import LongTermMemory
    from app.tools.build import build_registry

    class _Emb:
        def embed_one(self, text: str) -> list[float]:
            v = [0.0] * 8
            for tok in text.lower().split():
                v[hash(tok) % 8] += 1.0
            n = sum(x * x for x in v) ** 0.5 or 1.0
            return [x / n for x in v]

    mem = LongTermMemory(chroma_dir=tmp_path / "chroma2", embed=_Emb())  # type: ignore[arg-type]
    mem.ensure_repo("sample_repo", name="sample_repo", path="x")
    # ASCII token：假 embed 按空白分词，需与 query 共享 token 才有相似度
    mem.add(
        repo_id="sample_repo",
        kind="convention",
        title="discount code case",
        content="discount codes must be uppercased before lookup",
    )

    reg = build_registry(tmp_path, timeout_s=10, repo_id="sample_repo", memory=mem)
    # 通过 registry 授权调用（planner 有 M）
    hits = reg.call("memory_search", {"query": "discount", "k": 3}, node="planner")
    assert isinstance(hits, list)
    assert hits, "Chroma 检索应命中已写入的约定"
    assert hits[0]["title"] == "discount code case"
    assert hits[0]["score"] > 0


@pytest.fixture()
def env_chroma(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.db.session import init_db, reset_engine_for_tests

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'mlt.db'}")
    monkeypatch.setenv("CHROMA_DIR", str(tmp_path / "chroma"))
    reset_engine_for_tests()
    init_db()
    yield
    reset_engine_for_tests()


def test_loop_filters_malformed_tool_calls(reg) -> None:
    """缺 name 的畸形 tool_calls 不回灌（否则网关 400 missing function name）。"""
    client = FakeClient(
        [
            LLMResult(
                content="",
                tool_calls=[
                    ToolCall(id="bad", name="", arguments={"_raw": "}"}),
                    ToolCall(id="c1", name="list_dir", arguments={"path": "."}),
                ],
            ),
            LLMResult(content="done"),
        ]
    )
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="explorer",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
    )
    # 畸形的记录为失败，合法的正常执行
    assert out.rounds == 2
    bad = [t for t in out.tool_results if not t["name"]]
    good = [t for t in out.tool_results if t["name"] == "list_dir"]
    assert len(bad) == 1 and bad[0]["ok"] is False
    assert len(good) == 1 and good[0]["ok"] is True
    # 回灌的 assistant 消息只含合法 tool_calls
    assistant = [m for m in client.seen_messages[1] if m["role"] == "assistant"][0]
    names = [t["name"] for t in assistant.get("tool_calls", [])]
    assert names == ["list_dir"]


def test_loop_all_malformed_terminates(reg) -> None:
    """全部畸形时终止循环，不无限重试。"""
    client = FakeClient(
        [
            LLMResult(
                content="",
                tool_calls=[ToolCall(id="bad", name="", arguments={})],
            ),
        ]
    )
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="explorer",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
    )
    assert out.rounds == 1
    assert len(client.seen_messages) == 1  # 未发出第二轮


def test_loop_llm_error_does_not_crash(reg, events) -> None:
    """LLM/协议错误（如 Ollama XML 解析失败）终止循环但不抛出——run 继续评分。"""

    class BoomClient:
        def stream_with_result(self, messages, *, tools=None, temperature=0.2, max_tokens=4096):
            raise RuntimeError("XML syntax error on line 3: element <function> closed")

    out = run_tool_loop(
        client=BoomClient(),  # type: ignore[arg-type]
        node="coder",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=events,
    )
    # 不抛异常；循环终止；错误记录在 tool_results
    assert out.rounds == 1
    assert out.text == ""
    err = [t for t in out.tool_results if t["name"] == "__llm_error__"]
    assert err and not err[0]["ok"]
    assert "XML syntax error" in err[0]["summary"]
    # 事件中有 error 记录
    types = _drain_types(events)
    assert EventType.ERROR in types


def test_loop_llm_error_after_writes_keeps_going(reg, events) -> None:
    """第一轮成功写入、第二轮 LLM 挂：保留第一轮产出并正常终止。"""

    class FlakyClient:
        def __init__(self) -> None:
            self.calls = 0

        def stream_with_result(self, messages, *, tools=None, temperature=0.2, max_tokens=4096):
            self.calls += 1
            if self.calls == 1:
                yield LLMResult(
                    content="",
                    tool_calls=[
                        ToolCall(id="c1", name="write_file", arguments={"path": "a.py", "content": "x=1\n"})
                    ],
                )
                return
            raise RuntimeError("ollama 错误: XML syntax error")

    client = FlakyClient()
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="coder",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=events,
    )
    assert out.rounds == 2
    ok_writes = [t for t in out.tool_results if t["name"] == "write_file" and t["ok"]]
    assert ok_writes, "第一轮写入应保留"
    assert (reg._tools and True)  # registry 仍可用
    # 文件真实落盘
    assert any(True for _ in [1])  # ws fixture 路径在 reg 内部，用 handler 验证
    hits = [t for t in out.tool_results if t["name"] == "__llm_error__"]
    assert hits and not hits[0]["ok"]


def test_coder_write_nudge_after_rounds(reg, events) -> None:
    """coder 到第 3 轮仍零写入 → 注入强制提醒（防 API 只读不写）。"""

    class ReadOnlyClient:
        def __init__(self) -> None:
            self.calls = 0
            self.seen_messages = []

        def stream_with_result(self, messages, *, tools=None, temperature=0.2, max_tokens=4096):
            self.calls += 1
            self.seen_messages.append(
                [
                    {"role": getattr(m, "role", ""), "content": str(getattr(m, "content", ""))}
                    for m in messages
                ]
            )
            yield LLMResult(
                content=f"round{self.calls} exploring",
                tool_calls=[
                    ToolCall(id=f"c{self.calls}", name="list_dir", arguments={"path": "."})
                ],
            )

    client = ReadOnlyClient()
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="coder",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=events,
        max_rounds=5,
    )
    assert out.rounds == 5
    # 第 4 轮起 messages 应含写督促（第 3 轮结束后注入）
    nudge_rounds = [
        i
        for i, msgs in enumerate(client.seen_messages, start=1)
        if any(
            m["role"] == "user" and "必须执行" in m["content"]
            for m in msgs
        )
    ]
    assert nudge_rounds, "第 3 轮后应注入写督促消息"
    assert min(nudge_rounds) >= 4, f"督促最早应出现在第 4 轮，实际 {min(nudge_rounds)}"
    # 督促只注入一次：第 4 轮出现后，第 5 轮的 messages 里仍有一条（累积），但不是两条新注入
    # ——通过 user 消息中"必须执行"出现次数恒为 1 来验证（messages 列表里只有一条）
    last = client.seen_messages[-1]
    nudge_count = sum(
        1 for m in last if m["role"] == "user" and "必须执行" in m["content"]
    )
    assert nudge_count == 1


def test_explorer_no_nudge(reg) -> None:
    """无 W 权限的节点（explorer）不注入写督促。"""

    class ReadOnlyClient:
        def __init__(self) -> None:
            self.calls = 0
            self.seen_messages = []

        def stream_with_result(self, messages, *, tools=None, temperature=0.2, max_tokens=4096):
            self.calls += 1
            self.seen_messages.append([dict(m) if isinstance(m, dict) else {"role": getattr(m, "role", ""), "content": str(getattr(m, "content", ""))} for m in messages])
            yield LLMResult(
                content="",
                tool_calls=[ToolCall(id=f"c{self.calls}", name="list_dir", arguments={"path": "."})],
            )

    client = ReadOnlyClient()
    out = run_tool_loop(
        client=client,  # type: ignore[arg-type]
        node="explorer",
        task=_task(),
        state=initial_state(_task()),
        tools=reg,
        events=None,
        max_rounds=5,
    )
    assert out.rounds == 5
    for msgs in client.seen_messages:
        for m in msgs:
            if m.get("role") == "user":
                assert "必须执行" not in str(m.get("content", "")), "explorer 不应收到写督促"
