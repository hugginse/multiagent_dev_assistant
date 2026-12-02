"""LLM 客户端：显式失败、消息归一化、tool_calls 解析（不打真实网络）。"""

from __future__ import annotations

import json

import pytest

from app.config import Settings
from app.llm.client import (
    LLMError,
    LLMUsage,
    Message,
    ToolCall,
    _merge_tool_call,
    _openai_tools,
    _parse_openai_tool_calls,
    _to_dict,
    create_llm_client,
)


def _settings(**kwargs: object) -> Settings:
    base: dict = {"_env_file": None}
    base.update(kwargs)
    return Settings(**base)  # type: ignore[arg-type]


def test_create_client_defaults_to_ollama_local_model() -> None:
    with create_llm_client(_settings()) as c:
        assert c.provider == "ollama"
        assert c.model == "qwen3.5:9b"


def test_openai_missing_key_raises_explicitly() -> None:
    with pytest.raises(LLMError, match="OPENAI_API_KEY"):
        create_llm_client(_settings(llm_provider="openai", openai_api_key="", openai_model="gpt-4o"))


def test_anthropic_missing_key_raises_explicitly() -> None:
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
        create_llm_client(
            _settings(llm_provider="anthropic", anthropic_api_key="", anthropic_model="claude-x")
        )


def test_openai_missing_model_raises() -> None:
    with pytest.raises(LLMError, match="OPENAI_MODEL"):
        create_llm_client(_settings(llm_provider="openai", openai_api_key="sk-x", openai_model=""))


def test_message_to_dict_roundtrip() -> None:
    m = Message(role="user", content="你好")
    d = _to_dict(m)
    assert d == {"role": "user", "content": "你好"}

    assistant = Message(
        role="assistant",
        content="",
        tool_calls=[ToolCall(id="c1", name="read_file", arguments={"path": "a.py"})],
    )
    d2 = _to_dict(assistant)
    assert d2["tool_calls"][0]["function"]["name"] == "read_file"
    assert json.loads(d2["tool_calls"][0]["function"]["arguments"]) == {"path": "a.py"}


def test_parse_openai_tool_calls_bad_json_tolerated() -> None:
    calls = _parse_openai_tool_calls(
        [{"id": "1", "function": {"name": "x", "arguments": "{not-json"}}]
    )
    assert len(calls) == 1
    assert "_raw" in calls[0].arguments


def test_openai_tools_wrapper_shape() -> None:
    tools = [
        {
            "name": "grep",
            "description": "search",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        }
    ]
    wrapped = _openai_tools(tools)
    assert wrapped is not None
    assert wrapped[0]["type"] == "function"
    assert wrapped[0]["function"]["name"] == "grep"


def test_merge_tool_call_fragments() -> None:
    acc: list[ToolCall] = []
    _merge_tool_call(acc, ToolCall(id="a", name="write_file", arguments={"path": "x"}))
    _merge_tool_call(acc, ToolCall(id="a", name="write_file", arguments={"content": "y"}))
    assert len(acc) == 1
    assert acc[0].arguments == {"path": "x", "content": "y"}


def test_usage_add() -> None:
    u = LLMUsage(tokens_in=1, tokens_out=2)
    u.add(LLMUsage(tokens_in=3, tokens_out=4))
    assert (u.tokens_in, u.tokens_out) == (4, 6)


def test_anthropic_provider_requires_model_and_key() -> None:
    with pytest.raises(LLMError):
        create_llm_client(
            _settings(
                llm_provider="anthropic",
                anthropic_api_key="sk-ant-test",
                anthropic_model="",
            )
        )


def test_client_accumulates_usage() -> None:
    """客户端生命周期内累计 usage（harness tokens 指标读取）。"""
    with create_llm_client(_settings()) as c:
        assert c.usage_in == 0 and c.usage_out == 0
        c._note_usage(LLMUsage(tokens_in=10, tokens_out=5))
        c._note_usage(LLMUsage(tokens_in=3, tokens_out=2))
        assert (c.usage_in, c.usage_out) == (13, 7)


def test_ollama_tool_args_string_to_object() -> None:
    """Ollama payload：tool_calls.arguments 字符串 → 对象（400 根因）。"""
    from app.llm.client import _ollama_tool_args

    msgs = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "list_dir", "arguments": '{"path": "orderlib"}'},
                }
            ],
        },
        {"role": "user", "content": "plain"},
    ]
    out = _ollama_tool_args(msgs)
    assert out[0]["tool_calls"][0]["function"]["arguments"] == {"path": "orderlib"}
    # 非 tool_calls 消息原样通过
    assert out[1] == msgs[1]
    # 对象形式不重复处理
    already = [{"role": "assistant", "tool_calls": [{"function": {"arguments": {"a": 1}}}]}]
    assert _ollama_tool_args(already)[0]["tool_calls"][0]["function"]["arguments"] == {"a": 1}


def test_absorb_tool_frag_string_increment() -> None:
    """OpenAI 流式分片：首片带 id/name，后续片仅 index + 字符串增量。"""
    from app.llm.client import _absorb_tool_frag, _finalize_tool_acc

    acc: dict = {}
    # 首片：id + name + 空 arguments
    _absorb_tool_frag(acc, {
        "index": 0,
        "id": "call_abc",
        "type": "function",
        "function": {"name": "read_file", "arguments": ""},
    })
    # 后续片：无 id/name，arguments 字符串增量
    _absorb_tool_frag(acc, {"index": 0, "function": {"arguments": '{"path"'}})
    _absorb_tool_frag(acc, {"index": 0, "function": {"arguments": ': "orderlib/'}})
    _absorb_tool_frag(acc, {"index": 0, "function": {"arguments": 'pricing.py"}'}})

    calls = _finalize_tool_acc(acc)
    assert len(calls) == 1
    assert calls[0].id == "call_abc"
    assert calls[0].name == "read_file"
    assert calls[0].arguments == {"path": "orderlib/pricing.py"}


def test_absorb_tool_frag_parallel_calls() -> None:
    """两个并行 tool_call 按 index 各自聚合。"""
    from app.llm.client import _absorb_tool_frag, _finalize_tool_acc

    acc: dict = {}
    _absorb_tool_frag(acc, {"index": 0, "id": "c0", "function": {"name": "read_file", "arguments": ""}})
    _absorb_tool_frag(acc, {"index": 1, "id": "c1", "function": {"name": "list_dir", "arguments": ""}})
    _absorb_tool_frag(acc, {"index": 0, "function": {"arguments": '{"path": "a.py"}'}})
    _absorb_tool_frag(acc, {"index": 1, "function": {"arguments": '{"path": "."}'}})

    calls = _finalize_tool_acc(acc)
    assert len(calls) == 2
    by_name = {c.name: c for c in calls}
    assert by_name["read_file"].arguments == {"path": "a.py"}
    assert by_name["list_dir"].arguments == {"path": "."}
    assert by_name["read_file"].id == "c0"
    assert by_name["list_dir"].id == "c1"


def test_finalize_tool_acc_bad_json() -> None:
    """arguments 拼接后仍非法 → _raw 兜底，不抛异常。"""
    from app.llm.client import _finalize_tool_acc

    acc = {0: {"id": "x", "name": "f", "args": '{"broken'}}
    calls = _finalize_tool_acc(acc)
    assert calls[0].arguments == {"_raw": '{"broken'}


def test_absorb_tool_frag_dict_arguments() -> None:
    """个别网关直接给 dict arguments：序列化后并入。"""
    from app.llm.client import _absorb_tool_frag, _finalize_tool_acc

    acc: dict = {}
    _absorb_tool_frag(acc, {"index": 0, "id": "c", "function": {"name": "w", "arguments": {"path": "x"}}})
    calls = _finalize_tool_acc(acc)
    assert calls[0].arguments == {"path": "x"}
