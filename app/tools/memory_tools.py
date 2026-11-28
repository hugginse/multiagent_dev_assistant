"""记忆工具：memory_search / memory_save（tier M）。

两态实现：
- ``repo_id`` 给定（harness 生产路径）→ LongTermMemory（SQLite + Chroma cosine）
- ``repo_id`` 为空（单测 / 未绑定仓库）→ 进程内 ``_STORE``（无网络依赖）

授权仍是 registry 层硬校验（planner/reviewer 有 M，其余节点拒绝）。
"""

from __future__ import annotations

from typing import Any

from app.memory.long_term import LongTermMemory
from app.tools.registry import Tier, ToolError, ToolRegistry, ToolSpec

# 进程内简易存储（无 repo 上下文时的回退；生产路径走 Chroma）
_STORE: list[dict[str, str]] = []


def memory_search(query: str, *, k: int = 5) -> list[dict[str, str]]:
    """进程内子串检索（repo_id 未绑定时的回退）。"""
    if not query:
        raise ToolError("query 不得为空")
    q = query.lower()
    hits = [
        m for m in _STORE if q in m.get("content", "").lower() or q in m.get("title", "").lower()
    ]
    return hits[: max(1, k)]


def memory_save(title: str, content: str, *, kind: str = "convention") -> dict[str, str]:
    """进程内写入（repo_id 未绑定时的回退）。"""
    if not title or not content:
        raise ToolError("title/content 不得为空")
    if kind not in {"convention", "episode"}:
        raise ToolError(f"kind 必须是 convention|episode，收到 {kind!r}")
    rec = {"title": title, "content": content, "kind": kind}
    _STORE.append(rec)
    return rec


def clear_memory_store() -> None:
    _STORE.clear()


def register_memory_tools(
    registry: ToolRegistry,
    *,
    repo_id: str | None = None,
    memory: Any | None = None,
) -> None:
    """注册 M 层工具。``repo_id`` 给定时接 Chroma，否则回退进程内存储。

    ``memory``：可注入的 LongTermMemory 实例（测试用统一 embed/chroma）。
    """

    def _search(query: str, *, k: int = 5) -> Any:
        if not query:
            raise ToolError("query 不得为空")
        if repo_id is None:
            return memory_search(query, k=k)
        mem = memory or LongTermMemory()
        hits = mem.search(query, repo_id=repo_id, top_k=k)
        return [h.to_dict() for h in hits]

    def _save(title: str, content: str, *, kind: str = "convention") -> Any:
        if not title or not content:
            raise ToolError("title/content 不得为空")
        if kind not in {"convention", "episode"}:
            raise ToolError(f"kind 必须是 convention|episode，收到 {kind!r}")
        if repo_id is None:
            return memory_save(title, content, kind=kind)
        mem = memory or LongTermMemory()
        mem.ensure_repo(repo_id, name=repo_id, path=repo_id)
        mid = mem.add(repo_id=repo_id, kind=kind, title=title, content=content)
        return {"id": mid, "title": title, "content": content, "kind": kind}

    registry.register(
        ToolSpec(
            name="memory_search",
            description="检索长期记忆（top-k，tier=M，planner/reviewer）。",
            tier=Tier.M,
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "k": {"type": "integer", "default": 5},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            timeout_s=15.0,
            handler=_search,
        )
    )
    registry.register(
        ToolSpec(
            name="memory_save",
            description="写入长期记忆（tier=M）。",
            tier=Tier.M,
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "kind": {"type": "string", "enum": ["convention", "episode"]},
                },
                "required": ["title", "content"],
                "additionalProperties": False,
            },
            timeout_s=15.0,
            handler=_save,
        )
    )


def memory_tool_handlers() -> dict[str, Any]:
    return {"memory_search": memory_search, "memory_save": memory_save}
