"""Agent 循环（规格 03-agent-loop.md）。

硬规则（每一条都是踩过的坑，别改）：
 1. 所有 tool_result 必须放进同一条 user message。拆成多条会让模型以后不再并行调用。
 2. 失败的工具也要回 tool_result（is_error），丢了模型会卡住。
 3. CLI 工具串行执行：它们共享沙箱目录，同一轮并行会互相覆盖文件。
 4. 每个 toolset 分别计数超限；另设全局上限 60 次调用 / 15 分钟。
 5. execute_one 里任何未捕获异常都要转成 tool_result(is_error)，绝不冒泡成 HTTP 500。
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.chat import policy as policy_module
from app.chat import prompt as prompt_module
from app.chat.history import rebuild_messages
from app.chat.provider import (
    AnthropicProvider,
    FinalMessage,
    ProviderError,
    TextDelta,
    ThinkingDelta,
    ToolUseStarted,
)
from app.config import Settings
from app.models import Conversation, Message
from app.security import LOCAL_USER
from app.tools.base import ToolFunction, ToolResult, ToolSet
from app.tools.registry import enabled_tools, toolsets_for

log = logging.getLogger("agentos.loop")

GLOBAL_MAX_TOOL_CALLS = 60
GLOBAL_TIME_LIMIT_SECONDS = 15 * 60
MAX_MODEL_ROUNDS = 40


@dataclass
class ChatContext:
    """execute() 拿到的上下文。"""

    conversation: Conversation
    user: str
    message: Message
    enabled_tool_slugs: list[str]
    language: str
    db: Session
    settings: Settings
    # 工具的 callback 想推给前端的事件（附件消息等）
    pending_events: list[dict[str, Any]] = field(default_factory=list)
    # 本轮真正产出的文件，结果审查要看它们
    delivered: list[Any] = field(default_factory=list)
    # 本轮的工具调用 (函数名, 是否成功)，critic 工具要读
    tool_calls: list[tuple[str, bool]] = field(default_factory=list)
    # sub-agent / critic 要用副模型再发请求
    provider: Any = None

    def emit(self, event: dict[str, Any]) -> None:
        self.pending_events.append(event)


def _tool_result_block(
    tool_use_id: str,
    content: str | list[dict[str, Any]],
    *,
    is_error: bool = False,
) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": content if isinstance(content, list) else [{"type": "text", "text": content}],
    }
    if is_error:
        block["is_error"] = True
    return block


def _text_of(content: str | list[dict[str, Any]]) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
        elif block.get("type") == "image":
            parts.append("[image]")
    return "\n".join(parts)


def _serialize_blocks(message: Any) -> list[dict[str, Any]]:
    out = []
    for block in message.content:
        if hasattr(block, "model_dump"):
            out.append(block.model_dump(mode="json", exclude_none=True))
        else:  # pragma: no cover
            out.append(dict(block))
    return out


class TurnRunner:
    def __init__(
        self,
        db: Session,
        provider: AnthropicProvider,
        settings: Settings,
        conversation: Conversation,
        user_message: Message,
        agent_persona: str | None = None,
    ) -> None:
        self.db = db
        self.provider = provider
        self.settings = settings
        self.conversation = conversation
        self.user_message = user_message
        self.agent_persona = agent_persona
        designated: list[str] = list(user_message.enabled_tool_slugs or [])
        self.autonomous = bool(getattr(user_message, "autonomous", True))
        self.critic_enabled = bool(getattr(user_message, "critic_enabled", True))
        # critic 不进策略：它有自己的开关，而且不算「干活的工具」——
        # 否则「锁定一个工具」这一档会因为多了个 critic 而降级成「限定两个」，执念就散了。
        self.policy = policy_module.resolve_policy(
            autonomous=self.autonomous,
            designated=[s for s in designated if s != "critic"],
            all_enabled_slugs=[t.slug for t in enabled_tools(db) if t.slug != "critic"],
        )
        # 本轮真正可用的 slug——ctx 里放这个，工具之间互相取文件时按它判断
        self.enabled_slugs: list[str] = list(self.policy.available)
        self.ctx = ChatContext(
            conversation=conversation,
            user=LOCAL_USER,
            message=user_message,
            enabled_tool_slugs=self.enabled_slugs,
            language=settings.language,
            db=db,
            settings=settings,
        )
        # critic 有自己的开关（不在工具选择器里），开着就把它并进可用集合
        if self.critic_enabled and "critic" not in self.enabled_slugs:
            if any(t.slug == "critic" for t in enabled_tools(db)):
                self.enabled_slugs.append("critic")
        self.ctx.enabled_tool_slugs = self.enabled_slugs
        self.ctx.provider = provider
        self.toolsets: list[ToolSet] = toolsets_for(db, self.enabled_slugs)
        self.fn_index: dict[str, tuple[ToolSet, ToolFunction]] = {}
        for ts in self.toolsets:
            for fn in ts.functions:
                self.fn_index[fn.name] = (ts, fn)
        self.calls_per_toolset: dict[str, int] = {ts.slug: 0 for ts in self.toolsets}
        self.total_calls = 0
        self.started_at = time.monotonic()

    # ------------------------------------------------------------------ prompt
    def system_prompt(self) -> str:
        skill_index = None
        for ts in self.toolsets:
            if ts.kind == "computer":
                getter = getattr(ts, "skill_index", None)
                if callable(getter):
                    skill_index = getter(self.ctx)
        return prompt_module.build_system_prompt(
            self.ctx,
            self.toolsets,
            skill_index=skill_index,
            tool_policy=policy_module.policy_instructions(self.policy, self.toolsets),
            agent_persona=self.agent_persona,
        )

    def available_toolsets(self) -> list[ToolSet]:
        """超限的 toolset 不再向模型提供函数定义。"""
        return [
            ts
            for ts in self.toolsets
            if self.calls_per_toolset.get(ts.slug, 0) < ts.max_consecutive_calls
        ]

    def tool_schemas(self) -> list[dict[str, Any]]:
        schemas = []
        for ts in self.available_toolsets():
            for fn in ts.functions:
                schemas.append(fn.to_api_schema())
        return schemas

    # -------------------------------------------------------------------- run
    def run(self) -> Iterator[dict[str, Any]]:
        messages = rebuild_messages(self.db, self.conversation)
        system = self.system_prompt()
        rounds = 0

        while True:
            rounds += 1
            assistant_blocks: list[dict[str, Any]] = []
            final = None
            try:
                for event in self.provider.stream(
                    model=self.conversation.model or self.settings.model,
                    system=system,
                    messages=messages,
                    tools=self.tool_schemas(),
                ):
                    if isinstance(event, TextDelta):
                        yield {"type": "text", "delta": event.text}
                    elif isinstance(event, ThinkingDelta):
                        yield {"type": "thinking", "delta": event.text}
                    elif isinstance(event, ToolUseStarted):
                        yield {"type": "tool_pending", "name": event.name}
                    elif isinstance(event, FinalMessage):
                        final = event.message
            except ProviderError as exc:
                self._save_failed_assistant(str(exc))
                yield {"type": "error", "message": str(exc)}
                return
            except Exception as exc:  # 兜底：绝不让它变成白屏
                log.exception("模型调用炸了")
                msg = f"内部错误：{exc}"
                self._save_failed_assistant(msg)
                yield {"type": "error", "message": msg}
                return

            if final is None:  # pragma: no cover
                yield {"type": "error", "message": "模型没有返回任何内容。"}
                return

            assistant_blocks = _serialize_blocks(final)
            assistant_msg = self._save_assistant(final, assistant_blocks)
            usage = getattr(final, "usage", None)
            yield {
                "type": "message_saved",
                "role": "assistant",
                "uuid": assistant_msg.uuid,
                "token_count": assistant_msg.token_count,
                # 衡量技能效果要看**累积上下文**（每次模型调用的输入相加），
                # 不是消息 token 总和（spec/12-pitfalls.md 第 32 条）。
                "input_tokens": int(getattr(usage, "input_tokens", 0) or 0) if usage else 0,
                "output_tokens": int(getattr(usage, "output_tokens", 0) or 0) if usage else 0,
                "stop_reason": final.stop_reason,
            }

            if final.stop_reason != "tool_use":
                if final.stop_reason == "max_tokens":
                    yield {
                        "type": "notice",
                        "message": "回复达到 token 上限被截断了。",
                    }
                break

            tool_uses = [b for b in final.content if getattr(b, "type", "") == "tool_use"]
            messages.append({"role": "assistant", "content": assistant_blocks})

            results: list[dict[str, Any]] = []
            callbacks: list[Callable[[], None]] = []

            # 硬规则 3：CLI 工具共享沙箱，串行执行。
            for block in tool_uses:
                yield {
                    "type": "tool_start",
                    "name": block.name,
                    "args": _json_safe(block.input),
                    "id": block.id,
                }
                result_block, callback, tool_msg = self.execute_one(block)
                results.append(result_block)
                if callback:
                    callbacks.append(callback)
                self.ctx.tool_calls.append(
                    (block.name, not result_block.get("is_error", False))
                )
                yield {
                    "type": "tool_result",
                    "name": block.name,
                    "id": block.id,
                    "ok": not result_block.get("is_error", False),
                    "content": _text_of(result_block["content"])[:4000],
                    "uuid": tool_msg.uuid if tool_msg else None,
                }

            # 硬规则 1：全部塞进一条 user message。
            messages.append({"role": "user", "content": results})

            # 副作用在结果返回之后才跑；一个失败的 callback 不能搞挂工具调用。
            for cb in callbacks:
                try:
                    cb()
                except Exception:
                    log.exception("工具 callback 失败（已忽略）")
            for event in self.ctx.pending_events:
                yield event
            self.ctx.pending_events.clear()

            stop_reason = self._should_stop(rounds)
            if stop_reason:
                messages.append({"role": "user", "content": [{"type": "text", "text": stop_reason}]})
                yield {"type": "notice", "message": stop_reason}
                # 再让模型说一句收尾的话，但不给工具了
                self.toolsets = []
                self.fn_index = {}

        self._maybe_title()
        yield {"type": "done"}

    # ------------------------------------------------------------------ 工具
    def execute_one(self, block: Any) -> tuple[dict[str, Any], Callable[[], None] | None, Message | None]:
        """跑一个 tool_use。任何异常都转成可读的 tool_result，绝不外泄。"""
        name = block.name
        args = block.input if isinstance(block.input, dict) else {}
        entry = self.fn_index.get(name)

        if entry is None:
            content = (
                f"Error: there is no tool named '{name}' available in this conversation. "
                "Use one of the tools listed in your tool definitions."
            )
            msg = self._save_tool_message(name, block.id, args, content, failed=True)
            return _tool_result_block(block.id, content, is_error=True), None, msg

        toolset, fn = entry
        used = self.calls_per_toolset.get(toolset.slug, 0)
        if used >= toolset.max_consecutive_calls:
            content = (
                f"Error: the {toolset.slug} tools have already been called "
                f"{used} times in this turn, which is the limit. "
                "Stop calling them and tell the user what you have so far."
            )
            msg = self._save_tool_message(name, block.id, args, content, failed=True)
            return _tool_result_block(block.id, content, is_error=True), None, msg

        self.calls_per_toolset[toolset.slug] = used + 1
        self.total_calls += 1

        try:
            result = fn.execute(self.ctx, **args)
        except TypeError as exc:
            content = f"Error: bad arguments for {name}: {exc}. Check the parameter names and retry."
            msg = self._save_tool_message(name, block.id, args, content, failed=True)
            return _tool_result_block(block.id, content, is_error=True), None, msg
        except Exception as exc:
            log.exception("工具 %s 执行失败", name)
            content = f"Error: {name} failed: {exc}"
            msg = self._save_tool_message(name, block.id, args, content, failed=True)
            return _tool_result_block(block.id, content, is_error=True), None, msg

        if not isinstance(result, ToolResult):  # pragma: no cover - 实现错误
            result = ToolResult(content=str(result))

        text = _text_of(result.content)
        failed = result.is_error or text.startswith("Error:") or text.startswith("Command failed")
        msg = self._save_tool_message(
            name, block.id, args, text, failed=failed, blocks=[
                _tool_result_block(block.id, result.content, is_error=result.is_error)
            ]
        )
        return (
            _tool_result_block(block.id, result.content, is_error=result.is_error),
            result.callback,
            msg,
        )

    def _should_stop(self, rounds: int) -> str | None:
        if self.total_calls >= GLOBAL_MAX_TOOL_CALLS:
            return (
                f"Stopping: {GLOBAL_MAX_TOOL_CALLS} tool calls is the limit for one turn. "
                "Summarise what you achieved and what is still missing."
            )
        if time.monotonic() - self.started_at > GLOBAL_TIME_LIMIT_SECONDS:
            return (
                "Stopping: this turn has run for 15 minutes, which is the limit. "
                "Summarise what you achieved and what is still missing."
            )
        if rounds >= MAX_MODEL_ROUNDS:
            return (
                "Stopping: too many model rounds in one turn. "
                "Summarise what you achieved and what is still missing."
            )
        return None

    # ------------------------------------------------------------------- 落库
    def _save_assistant(self, final: Any, blocks: list[dict[str, Any]]) -> Message:
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        usage = getattr(final, "usage", None)
        tokens = 0
        if usage is not None:
            tokens = int(getattr(usage, "input_tokens", 0) or 0) + int(
                getattr(usage, "output_tokens", 0) or 0
            )
        msg = Message(
            conversation_id=self.conversation.id,
            role="assistant",
            content=text,
            blocks=blocks,
            enabled_tool_slugs=self.enabled_slugs,
            token_count=tokens,
            status="completed",
        )
        self.db.add(msg)
        self.db.commit()
        return msg

    def _save_failed_assistant(self, text: str) -> Message:
        msg = Message(
            conversation_id=self.conversation.id,
            role="assistant",
            content=text,
            blocks=[{"type": "text", "text": text}],
            enabled_tool_slugs=self.enabled_slugs,
            status="failed",
        )
        self.db.add(msg)
        self.db.commit()
        return msg

    def _save_tool_message(
        self,
        name: str,
        call_id: str,
        args: dict[str, Any],
        content: str,
        *,
        failed: bool,
        blocks: list[dict[str, Any]] | None = None,
    ) -> Message:
        msg = Message(
            conversation_id=self.conversation.id,
            role="tool",
            content=content,
            blocks=blocks or [_tool_result_block(call_id, content, is_error=failed)],
            tool_name=name,
            tool_call_id=call_id,
            tool_args=_json_safe(args),
            enabled_tool_slugs=self.enabled_slugs,
            status="failed" if failed else "completed",
        )
        self.db.add(msg)
        self.db.commit()
        return msg

    def _maybe_title(self) -> None:
        if self.conversation.title:
            return
        text = (self.user_message.content or "").strip()
        if not text:
            return
        # 标题生成是副业，用副模型就够了
        title = self.provider.generate_title(
            model=(self.conversation.secondary_model or self.settings.secondary_model),
            first_user_text=text,
        )
        if title:
            self.conversation.title = title
            self.db.commit()


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return json.loads(json.dumps(value, default=str))
