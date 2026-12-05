"""事件总线内建工具集（events）：供 Agent 在对话或事件响应中查询常驻 Agent 并跨 Agent 派发协同事件。"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.events.parsers import NormalizedEvent
from app.events.runtime import enqueue_event, get_runtime
from app.models import AgentProfile, Tool
from app.tools.base import ToolFunction, ToolResult, ToolSet

EVENTS_SLUG = "events"


class AgentListFunction(ToolFunction):
    name = "agent_list"
    description = (
        "List all enabled resident agents in Super Agent OS, including their slug, "
        "description, and bound tools, so you know whom to delegate follow-up work via event_emit."
    )
    parameters = {"type": "object", "properties": {}}

    def execute(self, ctx: Any, **_: Any) -> ToolResult:
        rows = list(
            ctx.db.scalars(
                select(AgentProfile)
                .where(AgentProfile.is_enabled.is_(True))
                .order_by(AgentProfile.slug.asc())
            )
        )
        if not rows:
            return ToolResult(content="No resident agents are currently enabled.")
        lines = []
        for a in rows:
            tools = ", ".join(a.enabled_tool_slugs or []) or "(none)"
            lines.append(f"- {a.slug} ({a.name}): {a.description} [tools: {tools}]")
        return ToolResult(content="\n".join(lines))


class EventEmitFunction(ToolFunction):
    name = "event_emit"
    description = (
        "Emit a new event onto the Super Agent OS event bus to automatically wake another "
        "resident agent (for example, source='agent', event_type='handoff' wakes workflow-orchestrator, "
        "or source='im', event_type='im_mention' wakes im-assistant)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "event_type": {
                "type": "string",
                "description": "Event type, e.g. 'handoff', 'im_mention', 'pr_comment', 'ci_failure'.",
            },
            "title": {
                "type": "string",
                "description": "Short summary title for the event.",
            },
            "body": {
                "type": "string",
                "description": "Detailed instructions or context for the target agent.",
            },
            "target_source": {
                "type": "string",
                "description": "Event source channel: 'agent' (default), 'im', 'github_pr', 'ci', or 'custom'.",
            },
            "thread_key": {
                "type": "string",
                "description": "Optional thread key to group follow-up conversation context.",
            },
            "payload": {
                "type": "object",
                "description": "Optional structured JSON metadata.",
            },
        },
        "required": ["event_type", "title", "body"],
    }

    def execute(
        self,
        ctx: Any,
        event_type: str = "",
        title: str = "",
        body: str = "",
        target_source: str = "agent",
        thread_key: str = "",
        payload: dict[str, Any] | None = None,
        **_: Any,
    ) -> ToolResult:
        et = (event_type or "").strip()
        tt = (title or "").strip()
        bd = (body or "").strip()
        if not et or not tt:
            return ToolResult(
                content="Error: `event_type` and `title` are required.",
                is_error=True,
            )

        conv = getattr(ctx, "conversation", None)
        actor = f"agent:{getattr(conv, 'agent_slug', None) or 'chat'}"
        norm = NormalizedEvent(
            delivery_id=f"emit-{uuid.uuid4()}",
            source=(target_source or "agent").strip() or "agent",
            event_type=et,
            thread_key=(thread_key or "").strip() or (getattr(conv, "thread_key", None) or ""),
            actor=actor,
            title=tt,
            body=bd,
            payload=payload if isinstance(payload, dict) else {},
        )
        row, _created = enqueue_event(ctx.db, norm)

        def callback() -> None:
            get_runtime().notify()
            ctx.emit({
                "type": "event_emitted",
                "event_uuid": row.uuid,
                "source": row.source,
                "event_type": row.event_type,
                "title": row.title,
            })

        return ToolResult(
            content=(
                f"Queued event {row.uuid} (source={row.source}, event_type={row.event_type}, "
                f"thread_key={row.thread_key or '(none)'}). The resident dispatcher will wake the matching agent."
            ),
            callback=callback,
        )


class EventsToolSet(ToolSet):
    def __init__(self, tool: Tool) -> None:
        super().__init__(
            slug=tool.slug,
            functions=[AgentListFunction(), EventEmitFunction()],
            max_consecutive_calls=10,
            name=tool.name,
            kind="builtin",
        )

    def extra_instructions(self, ctx: Any) -> str:
        return (
            "Cross-agent event bus is available (`agent_list`, `event_emit`). "
            "Use `event_emit` when a task should automatically wake another specialized resident agent."
        )


def build_events_toolset(tool: Tool) -> ToolSet:
    return EventsToolSet(tool)
