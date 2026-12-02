"""定位 API 模型不写码的最小化探针。

实验矩阵（逐步加变量）：
A. 单工具 write_file + 最简提示        → 模型原生是否会给写调用
B. coder 全套工具 + 最简提示            → 工具集是否干扰
C. coder 全套工具 + 真实系统提示词      → 提示词是否干扰
D. C + 真实 build_messages 上下文       → 任务上下文是否干扰
E. C 非流式 complete 对照               → 流式是否丢 tool_calls

用法：uv run python tools/probe_write.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from app.agents.nodes.llm_bridge import build_messages, node_system_prompt
from app.agents.state import initial_state
from app.config import load_settings
from app.harness.schema import TaskDefinition
from app.llm.client import LLMClient, Message
from app.tools.build import build_registry
from app.tools.registry import NODE_TIERS

WRITE_TOOL = {
    "name": "write_file",
    "description": "写入文件到 workspace",
    "type": "function",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
    },
}


def _task() -> TaskDefinition:
    return TaskDefinition(
        id="PROBE",
        title="创建 hello.py",
        prompt="创建 hello.py，内容为 x = 1",
        max_iterations=3,
        timeout_s=60.0,
    )


def _summary(label: str, result) -> None:
    tcs = getattr(result, "tool_calls", None)
    if tcs is None:
        # complete() 返回 LLMResult；stream 需另行处理
        tcs = []
    names = [tc.name for tc in tcs]
    content = (getattr(result, "content", "") or "")[:150].replace("\n", " ")
    print(f"  [{label}] tool_calls={names or '无'} | content={content!r}")
    if tcs:
        for tc in tcs:
            print(f"      → {tc.name}({json.dumps(tc.arguments, ensure_ascii=False)[:100]})")


def main() -> int:
    settings = load_settings()
    if settings.llm_provider != "openai":
        # 探针默认走 .env 的 openai 通道；如需 ollama 改 .env 或参数
        pass
    client = LLMClient(settings)
    print(f"provider={client.provider} model={client.model}\n")

    ws = Path(tempfile.mkdtemp())
    reg = build_registry(ws, timeout_s=10)
    coder_schemas = reg.schemas(NODE_TIERS["coder"])
    print(f"coder tools: {[s['name'] for s in coder_schemas]}\n")

    task = _task()
    state = initial_state(task)

    # --- A: 单工具 + 最简 user 提示 ---
    print("=== A: 单 write_file 工具 + 最简提示 ===")
    try:
        r = client.complete(
            [
                Message(role="user", content="请创建 hello.py，内容为 x = 1。调用 write_file 工具。")
            ],
            tools=[WRITE_TOOL],
            max_tokens=512,
        )
        _summary("A", r)
    except Exception as e:
        print(f"  [A] ERROR: {e}")

    # --- B: coder 全套工具 + 最简提示 ---
    print("\n=== B: coder 全套工具 + 最简提示 ===")
    try:
        r = client.complete(
            [
                Message(role="user", content="请创建 hello.py，内容为 x = 1。调用 write_file 工具。")
            ],
            tools=coder_schemas,
            max_tokens=512,
        )
        _summary("B", r)
    except Exception as e:
        print(f"  [B] ERROR: {e}")

    # --- C: coder 全套工具 + 真实系统提示 ---
    print("\n=== C: coder 全套工具 + 真实系统提示词 ===")
    try:
        sys_p = node_system_prompt("coder", task)
        r = client.complete(
            [
                Message(role="system", content=sys_p),
                Message(role="user", content=f"任务: {task.title}\n\n{task.prompt}"),
            ],
            tools=coder_schemas,
            max_tokens=1024,
        )
        _summary("C", r)
    except Exception as e:
        print(f"  [C] ERROR: {e}")

    # --- D: 真实 build_messages 全上下文 ---
    print("\n=== D: 真实 build_messages 全上下文 ===")
    try:
        messages = build_messages(node_system_prompt("coder", task), task, state)
        r = client.complete(messages, tools=coder_schemas, max_tokens=1024)
        _summary("D", r)
    except Exception as e:
        print(f"  [D] ERROR: {e}")

    # --- E: C 的流式对照 ---
    print("\n=== E: C 配方走流式 stream_with_result ===")
    try:
        sys_p = node_system_prompt("coder", task)
        final = None
        for item in client.stream_with_result(
            [
                Message(role="system", content=sys_p),
                Message(role="user", content=f"任务: {task.title}\n\n{task.prompt}"),
            ],
            tools=coder_schemas,
            max_tokens=1024,
        ):
            from app.llm.client import LLMResult

            if isinstance(item, LLMResult):
                final = item
        if final:
            _summary("E", final)
        else:
            print("  [E] 无终态 LLMResult")
    except Exception as e:
        print(f"  [E] ERROR: {e}")

    client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
