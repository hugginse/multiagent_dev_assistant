"""explorer 节点：按计划定位代码，产出文件摘要（tier R only）。"""

from __future__ import annotations

from typing import Any

from app.agents.nodes.tool_dispatch import dispatch_tool
from app.agents.state import AgentState
from app.events import EventType
from app.harness.schema import TaskDefinition


def _absorb_listing(exploration: dict[str, str], summary: str) -> None:
    for line in summary.splitlines():
        if "/" in line or line.endswith("/"):
            key = line.split()[0].rstrip("/")
            if key and len(key) < 120:
                exploration.setdefault(key, "listed")


def _absorb_text(exploration: dict[str, str], text: str) -> None:
    for line in text.splitlines():
        if ":" in line and not line.startswith("PLAN"):
            k, _, v = line.partition(":")
            k, v = k.strip(), v.strip()
            if k and v and len(k) < 120:
                exploration[k] = v


def explorer_node(
    state: AgentState,
    *,
    llm: Any | None = None,
    events: Any | None = None,
    tools: Any | None = None,
    workspace: Any | None = None,
    **_: Any,
) -> AgentState:
    task: TaskDefinition = state["task"]
    state["node"] = "explorer"
    if events is not None:
        events.emit(EventType.NODE_ENTER, {"node": "explorer", "iteration": state.get("iteration")})

    exploration: dict[str, str] = dict(state.get("exploration") or {})
    client = getattr(llm, "client", None)

    if client is not None and tools is not None:
        # 真实 LLM：tool-calling 循环（仅 R tier schema）
        from app.agents.nodes.tool_loop import run_tool_loop

        result = run_tool_loop(
            client=client,
            node="explorer",
            task=task,
            state=state,
            tools=tools,
            events=events,
        )
        for tr in result.tool_results:
            if tr["ok"] and tr["name"] in {"list_dir", "read_file", "grep"}:
                _absorb_listing(exploration, tr.get("summary") or "")
                path = (tr.get("args") or {}).get("path") or (tr.get("args") or {}).get("pattern")
                if path:
                    exploration.setdefault(str(path), "read")
        _absorb_text(exploration, result.text)
    else:
        # mock/stub 路径：保留旧的显式 list_dir（事件可断言）
        if tools is not None:
            ok, summary = dispatch_tool(
                tools,
                events,
                node="explorer",
                name="list_dir",
                args={"path": ".", "recursive": False},
            )
            if ok:
                _absorb_listing(exploration, summary)

        if llm is not None:
            text = llm("", task, state)
            _absorb_text(exploration, text)
        else:
            exploration.setdefault("orderlib/pricing.py", "折扣与运费计算")
            exploration.setdefault("orderlib/orders.py", "下单服务")
            exploration.setdefault("tests/", "单元测试目录")
            if events is not None:
                events.emit(
                    EventType.LLM_DELTA,
                    {"node": "explorer", "text": "explorer stub: 已索引已知模块\n"},
                )

    state["exploration"] = exploration
    if events is not None:
        events.emit(
            EventType.NODE_EXIT,
            {"node": "explorer", "files": len(exploration)},
        )
    return state
