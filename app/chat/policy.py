"""工具策略：自主选择 vs 指定工具，以及「指定得越少，执念越深」。

两个开关的语义：

  自主选择 = 开，没点名工具   → 全部已启用的工具都可用，模型自己挑
  自主选择 = 开，点名了 a,b   → 全部可用，但 a,b 是用户特意指的，优先用
  自主选择 = 关，点名了 a     → **只有 a**，而且这一轮必须用它
  自主选择 = 关，什么都没点名 → 一个工具都没有，纯聊天

「执念」按点名的数量分档：只点一个的时候，指令要写到模型不敢用记忆里的东西糊弄；
点了四个以上，就只是个范围限制。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.tools.base import ToolSet


@dataclass(frozen=True)
class ToolPolicy:
    autonomous: bool
    designated: list[str]          # 用户点名的 slug（可能为空）
    available: list[str]           # 这一轮真正可用的 slug

    @property
    def locked(self) -> bool:
        """锁死在一个工具上——执念最深的那一档。"""
        return not self.autonomous and len(self.available) == 1

    @property
    def mode(self) -> str:
        if self.autonomous and not self.designated:
            return "autonomous"
        if self.autonomous:
            return "autonomous_hinted"
        if not self.available:
            return "no_tools"
        return "locked_one" if len(self.available) == 1 else "restricted"


def resolve_policy(
    *,
    autonomous: bool,
    designated: list[str],
    all_enabled_slugs: list[str],
) -> ToolPolicy:
    designated = [s for s in dict.fromkeys(designated) if s in all_enabled_slugs]
    if autonomous:
        # 点名的排在前面，其余按字母序——顺序稳定，prompt cache 才不会废
        rest = [s for s in sorted(all_enabled_slugs) if s not in designated]
        available = designated + rest
    else:
        available = list(designated)
    return ToolPolicy(autonomous=autonomous, designated=designated, available=available)


def _names(toolsets: list[ToolSet], slugs: list[str]) -> str:
    by_slug = {ts.slug: ts for ts in toolsets}
    parts = []
    for slug in slugs:
        toolset = by_slug.get(slug)
        parts.append(f"{toolset.name} ({slug})" if toolset and toolset.name else slug)
    return ", ".join(parts)


def policy_instructions(policy: ToolPolicy, toolsets: list[ToolSet]) -> str:
    """拼进 system prompt 的工具策略段。"""
    if policy.mode == "no_tools":
        return (
            "TOOL POLICY — no tools are available this turn. Answer from what you know, and "
            "when something would need a tool, say plainly that you cannot do it here rather "
            "than pretending you produced a file."
        )

    if policy.mode == "locked_one":
        slug = policy.available[0]
        label = _names(toolsets, [slug])
        return (
            f"TOOL POLICY — this turn is locked to one tool: {label}.\n"
            f"- Everything you hand back has to come out of {slug}. Do not answer from your own "
            f"knowledge, and do not describe what the tool would produce: run it and show the "
            f"real result.\n"
            f"- If the first attempt fails, read the error, change the input and run it again. "
            f"A failure is information, not permission to fall back to prose.\n"
            f"- Do not ask the user whether you should use it. It is the only thing you have.\n"
            f"- If the request genuinely cannot be done with {slug}, say exactly that and say "
            f"why. Do not substitute a written answer for a real artifact."
        )

    if policy.mode == "restricted":
        label = _names(toolsets, policy.available)
        strength = (
            "Pick whichever of them fits and actually run it — do not answer from memory when "
            "one of these can produce the real thing."
            if len(policy.available) <= 3
            else "Use them for anything they cover."
        )
        return (
            f"TOOL POLICY — this turn is limited to these tools: {label}.\n"
            f"- {strength}\n"
            f"- Nothing else is available. If none of them can do it, say so plainly instead of "
            f"improvising an answer that looks like a real result."
        )

    if policy.mode == "autonomous_hinted":
        pointed = _names(toolsets, policy.designated)
        return (
            f"TOOL POLICY — you choose which tools to use, and the user has specifically "
            f"pointed you at: {pointed}.\n"
            f"- Start with those. The other enabled tools are available if they genuinely fit "
            f"better.\n"
            f"- Prefer producing a real artifact with a tool over describing one."
        )

    return (
        "TOOL POLICY — you choose which tools to use. Every enabled tool is available.\n"
        "- Prefer producing a real artifact with a tool over describing one in prose.\n"
        "- When two tools could do the same job, take the one specialised for it: slides for "
        "presentations (not the documents tool), drawio when the user may want to keep "
        "editing the diagram, mermaid when a quick rendered diagram is enough.\n"
        "- If nothing fits, answer directly and say why no tool applies."
    )


def summary_for_ui(policy: ToolPolicy, toolsets: list[ToolSet]) -> str:
    """给界面显示的一句话。"""
    count = len(policy.available)
    if policy.mode == "no_tools":
        return "不用任何工具（纯对话）"
    if policy.mode == "locked_one":
        return f"锁定 {_names(toolsets, policy.available)}：这一轮必须用它"
    if policy.mode == "restricted":
        return f"只能用这 {count} 个：{_names(toolsets, policy.available)}"
    if policy.mode == "autonomous_hinted":
        return f"自主选择，优先用：{_names(toolsets, policy.designated)}（共 {count} 个可用）"
    return f"自主选择：{count} 个工具全部可用"
