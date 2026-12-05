"""两个跑在**副模型**上的内建工具：

  critic_review   —— 独立审查这一轮的产出。审查员看不到你的推理，只看用户要什么、
                     实际产出了什么，所以它不会跟着你自圆其说。
  subagent_run    —— 把一段有边界的活儿交给一个便宜些的子 agent 去干，只带结论回来。

都不是主循环里的阶段：模型自己决定什么时候调。
"""
from __future__ import annotations

import logging
from typing import Any

from app.chat import critic as critic_module
from app.models import Tool
from app.tools.base import ToolFunction, ToolResult, ToolSet

log = logging.getLogger("agentos.tools.review")

CRITIC_SLUG = "critic"
SUBAGENT_SLUG = "subagent"
MAX_CRITIC_CALLS = 3
MAX_SUBAGENT_CALLS = 6


def _secondary_model(ctx: Any) -> str:
    conversation = getattr(ctx, "conversation", None)
    return (
        getattr(conversation, "secondary_model", None)
        or ctx.settings.secondary_model
    )


class CriticReviewFunction(ToolFunction):
    name = "critic_review"
    description = (
        "Have an independent reviewer check what you produced this turn, before you hand it "
        "over. The reviewer runs on a separate model, sees the user's request and the actual "
        "artifacts (images included) but NOT your reasoning, so it will not agree with you out "
        "of politeness.\n"
        "Call this once, after the files are produced and before your closing message, "
        "whenever the turn produced something the user will actually use. If the review finds "
        "real problems, fix them and deliver again; if you think a point is wrong, say so in "
        "one sentence rather than arguing."
    )
    parameters = {
        "type": "object",
        "properties": {
            "focus": {
                "type": "string",
                "description": (
                    "Optional: what you are least sure about, e.g. 'whether all five cities "
                    "are labelled'. The reviewer checks the whole request either way."
                ),
            }
        },
    }

    def execute(self, ctx: Any, focus: str = "", **_: Any) -> ToolResult:
        artifacts = list(getattr(ctx, "delivered", []) or [])
        tool_calls = list(getattr(ctx, "tool_calls", []) or [])
        if not artifacts and not tool_calls:
            return ToolResult(
                content=(
                    "Error: nothing has been produced in this turn yet, so there is nothing to "
                    "review. Produce the artifact first, then call critic_review."
                ),
                is_error=True,
            )

        request = ""
        message = getattr(ctx, "message", None)
        if message is not None:
            request = message.content or ""

        verdict, outcome = critic_module.review(
            ctx.provider,
            model=_secondary_model(ctx),
            user_request=request,
            tool_calls=tool_calls,
            artifacts=artifacts,
            focus=focus or "",
        )

        def callback() -> None:
            ctx.emit({
                "type": "critic_verdict",
                "ok": verdict.ok,
                "summary": verdict.summary,
                "issues": verdict.issues,
                "model": _secondary_model(ctx),
                "error": verdict.error,
            })

        if verdict.ok:
            body = (
                f"Review passed. {verdict.summary}\n"
                f"You can hand the result over now."
            )
        else:
            body = verdict.as_feedback()

        cost = ""
        if outcome is not None:
            cost = (
                f"\n\n[reviewer: {_secondary_model(ctx)}, "
                f"{outcome.input_tokens} in / {outcome.output_tokens} out]"
            )
        return ToolResult(content=body + cost, callback=callback)


class SubagentRunFunction(ToolFunction):
    name = "subagent_run"
    description = (
        "Hand a self-contained piece of work to a cheaper sub-agent running on the secondary "
        "model, and get back only its conclusion. Use it for bounded jobs that would otherwise "
        "fill your own context: reading a long file and summarising it, checking a list of "
        "items one by one, drafting text you will then edit.\n"
        "The sub-agent cannot see this conversation. Everything it needs has to be in `task`. "
        "It does not deliver files to the user - you do that."
    )
    parameters = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "The complete, self-contained instruction for the sub-agent.",
            },
            "tools": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional tool slugs the sub-agent may use, e.g. ['files']. They have to be "
                    "enabled in this conversation. Leave empty for a pure reasoning task."
                ),
            },
        },
        "required": ["task"],
    }

    def execute(self, ctx: Any, task: str = "", tools: list[str] | None = None,
                **_: Any) -> ToolResult:
        from app.chat.subagent import run_subagent
        from app.tools.registry import toolsets_for

        task = (task or "").strip()
        if not task:
            return ToolResult(content="Error: `task` is empty.", is_error=True)

        wanted = [t for t in (tools or []) if t]
        enabled = set(ctx.enabled_tool_slugs or [])
        unavailable = [t for t in wanted if t not in enabled]
        if unavailable:
            return ToolResult(
                content=(
                    f"Error: {', '.join(unavailable)} is not enabled in this conversation, so "
                    f"the sub-agent cannot use it. Enabled: {', '.join(sorted(enabled)) or '(none)'}."
                ),
                is_error=True,
            )

        toolsets = toolsets_for(ctx.db, wanted) if wanted else []
        system = (
            "You are a sub-agent. You have one bounded job, described below. You cannot see the "
            "conversation it came from, so do not ask questions - work with what you were given. "
            "Answer with the result only: no preamble, no offers of further help. If the job "
            "cannot be done with what you have, say exactly what is missing."
        )
        outcome = run_subagent(
            ctx.provider,
            model=_secondary_model(ctx),
            system=system,
            messages=[{"role": "user", "content": [{"type": "text", "text": task}]}],
            toolsets=toolsets,
            ctx=ctx,
            effort="medium",
        )
        if outcome.error and not outcome.text:
            return ToolResult(
                content=f"Error: the sub-agent failed: {outcome.error}", is_error=True
            )
        footer = (
            f"\n\n[sub-agent: {_secondary_model(ctx)}, {outcome.rounds} round(s), "
            f"{outcome.input_tokens} in / {outcome.output_tokens} out]"
        )
        return ToolResult(content=outcome.text + footer)


class ReviewToolSet(ToolSet):
    def __init__(self, tool: Tool) -> None:
        super().__init__(
            slug=tool.slug,
            functions=(
                [CriticReviewFunction()] if tool.slug == CRITIC_SLUG else [SubagentRunFunction()]
            ),
            max_consecutive_calls=(
                MAX_CRITIC_CALLS if tool.slug == CRITIC_SLUG else MAX_SUBAGENT_CALLS
            ),
            name=tool.name,
            kind="builtin",
        )

    def extra_instructions(self, ctx: Any) -> str:
        if self.slug != CRITIC_SLUG:
            return ""
        return (
            "Result review is available. When this turn produces something the user will "
            "actually use - a file, a diagram, a document - call `critic_review` once after "
            "producing it and before your closing message. The reviewer runs on a different "
            "model and does not see your reasoning, so treat what it says as a real second "
            "opinion rather than a formality."
        )


def build_review_toolset(tool: Tool) -> ToolSet:
    return ReviewToolSet(tool)
