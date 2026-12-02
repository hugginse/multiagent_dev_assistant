"""标准 LLM tool-calling 循环（architecture.md §5.1）。

LLM → tool_calls → registry 授权 dispatch → 结果回灌 → 直到无 tool_calls 或触顶。
授权仍是 registry 层硬校验：LLM 选工具，越权照样拒绝（错误回灌不崩图）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.agents.state import AgentState
from app.events import EventType
from app.harness.schema import TaskDefinition
from app.llm.client import LLMClient, LLMResult, Message, ToolCall
from app.tools.registry import NODE_TIERS, AuthorizationError, ToolError, ToolRegistry

# 单节点内工具循环上限（区别于图级 MAX_ITERATIONS）
MAX_TOOL_ROUNDS = 8
# 回灌给 LLM 的单条工具结果上限（事件摘要仍截 300）
_FEED_LIMIT = 8000
# 写督促：到该轮仍零写入则注入强制提醒（防 API 通道"只读不写"）
_WRITE_NUDGE_ROUND = 3
_NODES_WITH_W = frozenset({"coder"})
_WRITE_TOOLS = frozenset({"write_file", "edit_file"})


@dataclass(slots=True)
class ToolLoopResult:
    """一次工具循环的产出。"""

    text: str = ""
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    rounds: int = 0
    usage_in: int = 0
    usage_out: int = 0


def run_tool_loop(
    *,
    client: LLMClient,
    node: str,
    task: TaskDefinition,
    state: AgentState,
    tools: ToolRegistry,
    events: Any | None = None,
    system_prompt: str | None = None,
    max_rounds: int = MAX_TOOL_ROUNDS,
    temperature: float = 0.2,
    max_tokens: int = 4096,
) -> ToolLoopResult:
    """执行标准 tool-calling 循环，返回终态文本与工具记录。

    - 工具 schema 按 ``NODE_TIERS[node]`` 过滤后交给 LLM
    - 每轮：流式产出 llm_delta → 若有 tool_calls 则 dispatch 并回灌
    - 终态：无 tool_calls 或触顶 ``max_rounds``
    """
    from app.agents.nodes.llm_bridge import build_messages, node_system_prompt

    schemas = tools.schemas(NODE_TIERS[node])
    messages = build_messages(
        system_prompt or node_system_prompt(node, task), task, state
    )
    out = ToolLoopResult()
    final_text = ""
    _nudged = False

    for round_i in range(1, max_rounds + 1):
        out.rounds = round_i
        result: LLMResult | None = None
        try:
            for item in client.stream_with_result(
                messages, tools=schemas or None, temperature=temperature, max_tokens=max_tokens
            ):
                if isinstance(item, LLMResult):
                    result = item
                elif events is not None:
                    events.emit(EventType.LLM_DELTA, {"node": node, "text": item})
        except Exception as e:  # noqa: BLE001 — LLM/协议错误回灌：终止本轮，不炸图
            # 已落盘的工具改动保留；run 继续走 tester/评分（失败也是数据）
            if events is not None:
                events.emit(
                    EventType.ERROR,
                    {"message": f"tool_loop {node} LLM 错误: {e}", "phase": "tool_loop"},
                )
            out.tool_results.append(
                {"name": "__llm_error__", "args": {}, "ok": False, "summary": str(e)[:300]}
            )
            break
        if result is None:
            break
        out.usage_in += result.usage.tokens_in
        out.usage_out += result.usage.tokens_out
        if result.content:
            final_text = result.content
        if not result.tool_calls:
            break

        # 过滤畸形 tool_calls（缺 name 等）：回灌空 name 会被 OpenAI 兼容网关
        # 以 400 "missing a function name" 拒绝整批消息
        valid_tcs = [tc for tc in result.tool_calls if tc.name]
        for tc in result.tool_calls:
            if not tc.name:
                out.tool_results.append(
                    {
                        "name": "",
                        "args": tc.arguments,
                        "ok": False,
                        "summary": "malformed tool_call: missing function name",
                    }
                )
        if not valid_tcs:
            # 全部畸形：终止循环，避免模型反复输出坏调用
            break

        messages.append(
            Message(role="assistant", content=result.content, tool_calls=valid_tcs)
        )
        for tc in valid_tcs:
            ok, feed = dispatch_with_feed(
                tools, events, node=node, name=tc.name, args=tc.arguments
            )
            out.tool_results.append(
                {"name": tc.name, "args": tc.arguments, "ok": ok, "summary": feed[:300]}
            )
            messages.append(
                Message(
                    role="tool",
                    content=feed,
                    tool_call_id=tc.id or f"call_{len(out.tool_results)}",
                    name=tc.name,
                )
            )

        # 写督促：有 W 权限的节点（coder）到 NUDGE_ROUND 仍零写入 →
        # 注入强制提醒，防"只读不写"的探索循环（API 通道 120 run 零写入教训）
        if (
            node in _NODES_WITH_W
            and round_i >= _WRITE_NUDGE_ROUND
            and not _nudged
            and not any(t["name"] in _WRITE_TOOLS for t in out.tool_results)
        ):
            _nudged = True
            messages.append(
                Message(
                    role="user",
                    content=(
                        "【必须执行】你已进行多轮探索但尚未调用任何写工具。"
                        "仅在文本中描述修改不会产生任何效果——"
                        "请立即调用 write_file 或 edit_file 将修改写入磁盘；"
                        "若确认本任务无需修改，输出 NO_CHANGES 并说明理由。"
                    ),
                )
            )

    out.text = final_text
    return out


def dispatch_with_feed(
    tools: ToolRegistry | None,
    events: Any | None,
    *,
    node: str,
    name: str,
    args: dict[str, Any] | None = None,
    feed_limit: int = _FEED_LIMIT,
) -> tuple[bool, str]:
    """同 dispatch_tool 的授权与事件语义，但返回可回灌 LLM 的较长结果。

    事件 ``tool_result.summary`` 仍截 300（控制 DB 体积）；返回值最多 ``feed_limit``。
    """
    args = args or {}
    if events is not None:
        payload: dict[str, Any] = {"name": name, "args": args, "node": node}
        if tools is not None:
            import contextlib

            with contextlib.suppress(Exception):  # 未知工具时 tier 留空
                payload["tier"] = str(tools.get(name).tier)
        events.emit(EventType.TOOL_CALL, payload)

    if tools is None:
        summary = "no registry"
        if events is not None:
            events.emit(
                EventType.TOOL_RESULT,
                {"name": name, "ok": False, "node": node, "summary": summary},
            )
        return False, summary

    try:
        spec = tools.check_authorization(name, node)
        assert spec.handler is not None
        raw = spec.handler(**dict(args))
    except AuthorizationError as e:
        if events is not None:
            events.emit(
                EventType.TOOL_RESULT,
                {
                    "name": name,
                    "ok": False,
                    "rejected": True,
                    "node": node,
                    "tier": str(e.tier),
                    "summary": str(e),
                },
            )
        return False, str(e)
    except ToolError as e:
        if events is not None:
            events.emit(
                EventType.TOOL_RESULT,
                {"name": name, "ok": False, "node": node, "summary": str(e)},
            )
        return False, str(e)
    except Exception as e:  # noqa: BLE001 — 工具错误回灌，不崩图
        msg = f"{name} failed: {e}"
        if events is not None:
            events.emit(
                EventType.TOOL_RESULT,
                {"name": name, "ok": False, "node": node, "summary": msg},
            )
        return False, msg

    feed = _stringify(raw, feed_limit)
    if events is not None:
        events.emit(
            EventType.TOOL_RESULT,
            {"name": name, "ok": True, "node": node, "summary": feed[:300]},
        )
    return True, feed


def _stringify(raw: Any, limit: int) -> str:
    if raw is None:
        return "ok"
    if isinstance(raw, str):
        return raw[:limit]
    if isinstance(raw, (int, float, bool)):
        return str(raw)
    return repr(raw)[:limit]


def tool_call_record(tc: ToolCall, ok: bool, summary: str) -> dict[str, Any]:
    return {"name": tc.name, "args": tc.arguments, "ok": ok, "summary": summary[:300]}
