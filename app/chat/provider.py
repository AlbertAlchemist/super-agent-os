"""模型调用封装。**只此一处碰 anthropic SDK**（规格 01-architecture.md）。

参数是规格钉死的，改动前先用最小请求实测：
  - 模型 id 不带日期后缀
  - 一律流式，取完整结果用 stream.get_final_message()
  - thinking={"type": "adaptive"}，不要传 budget_tokens（新模型上 400）
  - output_config={"effort": "high"}
  - max_tokens=64000
  - 不要传 temperature / top_p（新一代模型上 400）
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import anthropic

from app.config import Settings

log = logging.getLogger("agentos.provider")

MAX_TOKENS = 64000


class ProviderError(RuntimeError):
    """已经渲染成人话的模型调用失败。"""


class ProviderNotConfigured(ProviderError):
    pass


@dataclass
class TextDelta:
    text: str


@dataclass
class ThinkingDelta:
    text: str


@dataclass
class ToolUseStarted:
    name: str


@dataclass
class FinalMessage:
    message: Any  # anthropic.types.Message


StreamEvent = TextDelta | ThinkingDelta | ToolUseStarted | FinalMessage


class AnthropicProvider:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: anthropic.Anthropic | None = None

    @property
    def client(self) -> anthropic.Anthropic:
        if not self._settings.anthropic_api_key:
            raise ProviderNotConfigured(
                "ANTHROPIC_API_KEY 未设置。在 .env 里填好之后 "
                "`docker compose restart backend`，再重新发送这条消息。"
            )
        if self._client is None:
            self._client = anthropic.Anthropic(
                api_key=self._settings.anthropic_api_key,
                max_retries=2,
                timeout=600.0,
            )
        return self._client

    def stream(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> Iterator[StreamEvent]:
        """流式跑一次模型调用，最后 yield 一个 FinalMessage。"""
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
        }
        if tools:
            kwargs["tools"] = tools

        try:
            with self.client.messages.stream(**kwargs) as stream:
                for event in stream:
                    etype = getattr(event, "type", "")
                    if etype == "content_block_delta":
                        delta = event.delta
                        dtype = getattr(delta, "type", "")
                        if dtype == "text_delta":
                            yield TextDelta(delta.text)
                        elif dtype == "thinking_delta":
                            yield ThinkingDelta(delta.thinking)
                    elif etype == "content_block_start":
                        block = getattr(event, "content_block", None)
                        if getattr(block, "type", "") == "tool_use":
                            yield ToolUseStarted(getattr(block, "name", "?"))
                yield FinalMessage(stream.get_final_message())
        except anthropic.APIStatusError as exc:
            raise ProviderError(_render_api_error(exc)) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(
                f"连不上 Anthropic API：{exc}。检查网络之后重试。"
            ) from exc

    def complete(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 8000,
        effort: str = "medium",
    ) -> Any:
        """非流式调用，给 sub-agent（含 critic）用：输出短，effort 低一档省钱。

        参数规矩和 stream() 一样：不传 temperature / top_p / budget_tokens。
        """
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": effort},
        }
        if tools:
            kwargs["tools"] = tools
        try:
            return self.client.messages.create(**kwargs)
        except anthropic.APIStatusError as exc:
            raise ProviderError(_render_api_error(exc)) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(f"连不上 Anthropic API：{exc}") from exc

    def generate_title(self, *, model: str, first_user_text: str) -> str | None:
        """首轮之后生成一句话标题。失败就算了，不能影响对话。"""
        try:
            resp = self.client.messages.create(
                model=model,
                max_tokens=64,
                system=(
                    "给这段对话起一个不超过 16 个字的标题，只输出标题本身，"
                    "不要引号、不要标点结尾、不要解释。用户用什么语言就用什么语言。"
                ),
                messages=[{"role": "user", "content": first_user_text[:2000]}],
            )
        except Exception as exc:
            log.warning("标题生成失败（忽略）：%s", exc)
            return None
        parts = [b.text for b in resp.content if getattr(b, "type", "") == "text"]
        title = " ".join(parts).strip().strip("「」\"'")
        return title[:60] or None


def _render_api_error(exc: anthropic.APIStatusError) -> str:
    """把 API 错误渲染成人话。规格 12 第 21 条：采样参数在新模型上是硬 400。"""
    detail = ""
    try:
        body = exc.response.json()
        detail = body.get("error", {}).get("message", "") or ""
    except Exception:
        detail = (exc.message or "").strip()

    if exc.status_code == 401:
        return "ANTHROPIC_API_KEY 无效（401）。检查 .env 里的 key。"
    if exc.status_code == 404 and "model" in detail.lower():
        return f"模型 id 不存在（404）：{detail}。模型 id 不要加日期后缀。"
    if exc.status_code == 400:
        hint = ""
        low = detail.lower()
        if "temperature" in low or "top_p" in low or "budget_tokens" in low:
            hint = "（新一代模型上 temperature / top_p / budget_tokens 是硬 400，把它们清掉）"
        return f"请求被拒绝（400）：{detail}{hint}"
    if exc.status_code == 429:
        return f"触发速率限制（429）：{detail}。稍后重试。"
    if exc.status_code >= 500:
        return f"Anthropic 服务端错误（{exc.status_code}）：{detail}。稍后重试。"
    return f"模型调用失败（{exc.status_code}）：{detail}"
