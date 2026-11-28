"""把 LLMClient.stream 桥接为 Agent 节点可用的 LLMFn（真流式 → llm_delta）。

同时提供 tool-calling 循环所需的：
- ``build_messages``：统一组装 system/user 消息（含 memory_context 注入）
- ``node_system_prompt``：按节点给 LLM 的系统提示（引导使用工具 + 节点职责）
"""

from __future__ import annotations

from collections.abc import Callable

from app.agents.state import AgentState
from app.harness.schema import TaskDefinition
from app.llm.client import LLMClient, Message

LLMDeltaEmitter = Callable[[str], None]


def build_messages(system_prompt: str, task: TaskDefinition, state: AgentState) -> list[Message]:
    """组装节点单轮对话的 messages（system + user）。

    user 包含：任务标题与 prompt、memory_context（长期记忆注入）、
    当前计划、草稿、最近测试——节点间通过黑板传递的上下文。
    """
    user_parts = [f"任务: {task.title}", "", task.prompt]

    memory_context = str(state.get("memory_context") or "")
    if memory_context:
        user_parts.append("\n" + memory_context)

    plan = state.get("plan") or []
    if plan:
        user_parts.append("\n当前计划:")
        for s in plan[:20]:
            user_parts.append(f"- {s.get('step')}. {s.get('action')}")
    scratch = state.get("scratch") or ""
    if scratch:
        user_parts.append(f"\n草稿:\n{scratch}")
    history = state.get("test_history") or []
    if history:
        user_parts.append("\n最近测试:")
        for h in history[-3:]:
            user_parts.append(
                f"- iter={h.get('iteration')} passed={h.get('passed')} "
                f"failed={h.get('failed')}"
            )
    exploration = state.get("exploration") or {}
    if exploration:
        user_parts.append("\n已探索文件:")
        for k, v in list(exploration.items())[:20]:
            user_parts.append(f"- {k}: {v}")

    return [
        Message(role="system", content=system_prompt),
        Message(role="user", content="\n".join(user_parts)),
    ]


def node_system_prompt(node: str, task: TaskDefinition) -> str:
    """按节点生成系统提示：职责 + 可用工具引导 + 输出格式。"""
    common = (
        f"你是仓库级研发助手，当前处于 {node} 阶段。"
        "你可以调用工具完成工作（工具列表由 API 提供）；"
        "读文件用 read_file/grep/list_dir，改文件用 write_file/edit_file，"
        "跑测试用 run_tests，查记忆用 memory_search。"
        "优先调用工具获取真实信息，不要凭空猜测文件内容。\n"
    )

    if node == "planner":
        return (
            common
            + "职责：理解任务、检索记忆与关键代码，产出分步计划。\n"
            "最终必须以纯文本输出（不要 Markdown 代码块）：\n"
            "PLAN\n1. 步骤...\nSCRATCH\n思考草稿\n"
            f"任务背景：{task.title}"
        )
    if node == "explorer":
        return (
            common
            + "职责：按计划定位相关文件，阅读关键实现，产出探索摘要。\n"
            "最终输出文件路径与要点（每行 \"路径: 要点\" 格式）。\n"
            f"任务背景：{task.title}"
        )
    if node == "coder":
        return (
            common
            + "职责：按计划与探索结果实际修改代码。\n"
            "**你必须调用 write_file 或 edit_file 把修改写入磁盘**——"
            "仅在文本里描述修改不算完成，不会有任何效果。\n"
            "保持公共 API 兼容，遵守仓库约定。\n"
            "写入完成后以纯文本输出：\nSCRATCH\n你做了哪些修改、为什么\n"
            f"任务背景：{task.title}"
        )
    if node == "reviewer":
        return (
            common
            + "职责：对照任务验收代码与测试结果，检查是否符合仓库约定。\n"
            "最终第一行必须是 APPROVE 或 REJECT: <理由>。\n"
            f"任务背景：{task.title}"
        )
    # tester / 其他：不需要工具循环（tester 走 on_test 真实执行）
    return common + f"任务背景：{task.title}"


def make_streaming_llm(
    client: LLMClient,
    *,
    emit_delta: LLMDeltaEmitter | None = None,
    system_prompt: str | None = None,
) -> Callable[[str, TaskDefinition, AgentState], str]:
    """返回 LLMFn：组 prompt → client.stream → 逐 delta 回调 → 返回全文。

    返回函数带 ``streamed=True``，agent_node 不再重复切片发 llm_delta。
    返回函数带 ``.client``，tool_loop 可复用同一客户端做 tool-calling。
    """

    def llm(system: str, task: TaskDefinition, state: AgentState) -> str:
        sys_p = system_prompt or system or _default_system(task)
        messages = build_messages(sys_p, task, state)

        parts: list[str] = []
        for delta in client.stream(messages, temperature=0.2, max_tokens=2048):
            parts.append(delta)
            if emit_delta is not None:
                emit_delta(delta)
        return "".join(parts)

    llm.streamed = True  # type: ignore[attr-defined]
    llm.client = client  # type: ignore[attr-defined]
    return llm


def _default_system(task: TaskDefinition) -> str:
    return (
        "你是仓库研发助手。按以下纯文本格式输出，不要用 Markdown 代码块：\n"
        "PLAN\n1. 步骤...\n"
        "SCRATCH\n你的思考草稿\n"
        "只输出这两段。"
    )
