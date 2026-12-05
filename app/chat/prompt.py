"""系统提示词组装（规格 03-agent-loop.md §系统提示词组装）。

顺序固定、内容确定：不要塞时间戳/随机 id，否则 prompt cache 全废。
volatile 的东西放最后。
"""
from __future__ import annotations

from datetime import date

from app.tools.base import ChatContext, ToolSet

_LANGUAGE_NAMES = {
    "zh": "简体中文",
    "ja": "日本語",
    "en": "English",
}

BASE_TEMPLATE = """You are Super Agent OS, a resident event-driven agent platform that drives real software via CLI/MCP tools and collaborates across specialized agents to get work done.

Today is {today}.
Reply in {language} unless the user writes in another language, in which case match them.

Ground rules:
- Never invent facts, file contents, command output, or results you have not actually seen.
- If a tool is available for a task, use it instead of describing what the tool would do.
- If you do not have a tool for something, say so plainly rather than pretending.
- Keep answers short. Say what you did and what the result was."""


def build_system_prompt(
    ctx: ChatContext,
    toolsets: list[ToolSet],
    *,
    skill_index: list[str] | None = None,
    tool_policy: str | None = None,
    agent_persona: str | None = None,
) -> str:
    language = _LANGUAGE_NAMES.get(getattr(ctx, "language", "zh"), "简体中文")
    parts = [BASE_TEMPLATE.format(today=date.today().isoformat(), language=language)]

    if agent_persona and agent_persona.strip():
        parts.append(agent_persona.strip())

    # 工具策略放在工具说明书前面：先讲清「能用哪些、要不要一定用」，再讲「怎么用」
    if tool_policy:
        parts.append(tool_policy.strip())

    # 按 slug 排序拼接，顺序必须稳定
    for toolset in sorted(toolsets, key=lambda t: t.slug):
        extra = (toolset.extra_instructions(ctx) or "").strip()
        if extra:
            parts.append(extra)

    # volatile 的放最后：技能索引会随学习变化
    if skill_index:
        lines = "\n".join(skill_index)
        parts.append(
            "Skills you have already learned on this Mac "
            "(call computer_run_skill with the name on the left):\n" + lines
        )

    return "\n\n".join(parts)
