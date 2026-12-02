"""评测/运行前连通性探针：一次最小请求验证 provider 可达。

背景：B 组（k=1/on）曾因 SSL 中断整批 15 个任务全部 error 白跑。
探针失败 → 显式退出（code 2），不进入批量循环。
"""

from __future__ import annotations

from app.config import Settings


def preflight(provider: str, settings: Settings, *, timeout_s: float = 30.0) -> str | None:
    """返回 None 表示连通；否则返回可读错误信息。"""
    import httpx

    try:
        if provider == "ollama":
            r = httpx.get(
                settings.ollama_host.rstrip("/") + "/api/tags", timeout=timeout_s
            )
            if r.status_code >= 400:
                return f"ollama HTTP {r.status_code}: {r.text[:200]}"
            return None

        if provider == "openai":
            r = httpx.post(
                settings.openai_base_url.rstrip("/") + "/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {settings.openai_api_key}",
                },
                json={
                    "model": settings.openai_model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                    "stream": False,
                },
                timeout=timeout_s,
            )
            if r.status_code >= 400:
                return f"openai HTTP {r.status_code}: {r.text[:300]}"
            return None

        if provider == "anthropic":
            r = httpx.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": settings.anthropic_api_key,
                    "anthropic-version": "2023-06-01",
                },
                json={
                    "model": settings.anthropic_model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                },
                timeout=timeout_s,
            )
            if r.status_code >= 400:
                return f"anthropic HTTP {r.status_code}: {r.text[:300]}"
            return None

        return None  # 未知 provider 不拦（由客户端构造时报错）
    except Exception as e:  # noqa: BLE001 — 探针的唯一职责就是捕获连接类错误
        return f"{provider} 连通失败: {e}"
