"""sub-agent：用**副模型**跑一段独立的、有边界的工作，然后只把结论带回来。

它和主循环的区别：
  - 用副模型（便宜一档），不占主对话的上下文
  - 自己的消息数组，跑完就丢，只有最终文本回到主循环
  - 工具集是调用方指定的子集，可以是空（纯判断，比如 critic）

**这不是主循环里的一个阶段。** 主循环不知道 sub-agent 存在；
它是被某个工具（critic / subagent）调起来的。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from app.chat.provider import AnthropicProvider, ProviderError
from app.tools.base import ToolResult, ToolSet

log = logging.getLogger("agentos.subagent")

MAX_ROUNDS = 12
MAX_TOOL_CALLS = 30


@dataclass
class SubagentResult:
    text: str
    tool_calls: list[tuple[str, bool]] = field(default_factory=list)
    rounds: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None


def run_subagent(
    provider: AnthropicProvider,
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    toolsets: list[ToolSet] | None = None,
    ctx: Any = None,
    max_rounds: int = MAX_ROUNDS,
    effort: str = "medium",
) -> SubagentResult:
    """跑一个 sub-agent。任何异常都收成 SubagentResult.error，不往上抛。"""
    toolsets = toolsets or []
    functions = {fn.name: (ts, fn) for ts in toolsets for fn in ts.functions}
    schemas = [fn.to_api_schema() for _ts, fn in functions.values()]

    conversation: list[dict[str, Any]] = list(messages)
    result = SubagentResult(text="")
    calls = 0

    for round_index in range(1, max_rounds + 1):
        result.rounds = round_index
        try:
            response = provider.complete(
                model=model,
                system=system,
                messages=conversation,
                tools=schemas or None,
                effort=effort,
            )
        except ProviderError as exc:
            result.error = str(exc)
            return result
        except Exception as exc:  # pragma: no cover
            log.exception("sub-agent 调用失败")
            result.error = str(exc)
            return result

        usage = getattr(response, "usage", None)
        if usage is not None:
            result.input_tokens += int(getattr(usage, "input_tokens", 0) or 0)
            result.output_tokens += int(getattr(usage, "output_tokens", 0) or 0)

        blocks = [
            b.model_dump(mode="json", exclude_none=True) if hasattr(b, "model_dump") else dict(b)
            for b in response.content
        ]
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")

        if response.stop_reason != "tool_use":
            result.text = text.strip()
            return result

        conversation.append({"role": "assistant", "content": blocks})
        tool_results: list[dict[str, Any]] = []
        for block in response.content:
            if getattr(block, "type", "") != "tool_use":
                continue
            calls += 1
            entry = functions.get(block.name)
            if entry is None or calls > MAX_TOOL_CALLS:
                content = (
                    f"Error: '{block.name}' is not available to you."
                    if entry is None
                    else "Error: too many tool calls; summarise what you have."
                )
                ok = False
            else:
                _ts, fn = entry
                try:
                    outcome = fn.execute(ctx, **(block.input or {}))
                except Exception as exc:
                    outcome = ToolResult(content=f"Error: {exc}", is_error=True)
                content = (
                    outcome.content if isinstance(outcome.content, str)
                    else "\n".join(
                        b.get("text", "") for b in outcome.content if b.get("type") == "text"
                    )
                )
                ok = not outcome.is_error
                # sub-agent 里的副作用不执行：它不该往主对话里塞附件消息
            result.tool_calls.append((block.name, ok))
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": [{"type": "text", "text": content}],
                **({"is_error": True} if not ok else {}),
            })
        conversation.append({"role": "user", "content": tool_results})

    result.text = "（sub-agent 达到轮次上限，没有给出结论。）"
    result.error = "max rounds reached"
    return result
