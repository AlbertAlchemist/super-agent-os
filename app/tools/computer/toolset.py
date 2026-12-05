"""computer use 工具集（规格 07-computer-use.md）。

走**辅助功能（Accessibility）API**，不是截图点坐标——所以它不抢用户的鼠标，
也不需要模型看图。截图**不进模型**：模型只看辅助功能树。演示时要说清楚这一点，
别让人以为它在「看屏幕」。
"""
from __future__ import annotations

import logging
from typing import Any

from cachetools import TTLCache

from app.models import Tool
from app.tools.base import ToolFunction, ToolResult, ToolSet
from app.tools.computer.bridge import BridgeClient

log = logging.getLogger("agentos.computer")

SLUG = "computer"
# 快照-操作-再快照是天然多步的，上限要给足
MAX_CONSECUTIVE_CALLS = 30
SNAPSHOT_TTL = 15 * 60

# 按 (会话 uuid, App) 缓存辅助功能树。
# 注意：这里放模块级缓存是因为后端是单进程 uvicorn；多 worker 时要换成共享缓存
# ——每次工具调用的 ctx 都是新的，放 ctx 上等于没缓存。
_SNAPSHOTS: TTLCache = TTLCache(maxsize=256, ttl=SNAPSHOT_TTL)

# 任何写操作之后，那个 App 的快照就作废了
WRITE_ACTIONS = {"click", "type_text", "set_value", "press_key", "scroll"}


def _cache_key(ctx: Any, app: str) -> tuple[str, str]:
    return (getattr(ctx.conversation, "uuid", "?"), (app or "").lower())


def invalidate(ctx: Any, app: str) -> None:
    _SNAPSHOTS.pop(_cache_key(ctx, app), None)


class _ComputerFunction(ToolFunction):
    action = ""

    def __init__(self, name: str, description: str, parameters: dict) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters

    def client(self, ctx: Any) -> BridgeClient:
        return BridgeClient(ctx.settings)

    def call(self, ctx: Any, arguments: dict) -> ToolResult:
        text, is_error = self.client(ctx).call(self.action, arguments)
        app = arguments.get("app")
        if app and self.action in WRITE_ACTIONS and not is_error:
            invalidate(ctx, app)
        return ToolResult(content=text, is_error=is_error)


class DoctorFunction(_ComputerFunction):
    action = "doctor"

    def __init__(self) -> None:
        super().__init__(
            "computer_doctor",
            "Check whether this Mac will let you drive it: accessibility and screen "
            "recording permissions, and whether the bridge is up. Run this first when "
            "anything behaves oddly.",
            {"type": "object", "properties": {}},
        )

    def execute(self, ctx: Any, **_: Any) -> ToolResult:
        return self.call(ctx, {})


class ListAppsFunction(_ComputerFunction):
    action = "list_apps"

    def __init__(self) -> None:
        super().__init__(
            "computer_list_apps",
            "List the applications running on the Mac with their bundle ids.",
            {"type": "object", "properties": {}},
        )

    def execute(self, ctx: Any, **_: Any) -> ToolResult:
        return self.call(ctx, {})


class OpenAppFunction(_ComputerFunction):
    action = "open_app"

    def __init__(self) -> None:
        super().__init__(
            "computer_open_app",
            "Open an application, or bring it to the front if it is already running.\n"
            "Pass the BUNDLE ID (com.apple.TextEdit), never the display name: this Mac's "
            "interface may be localised, and a localised name cannot be resolved.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "bundle id, e.g. com.apple.TextEdit"}
                },
                "required": ["app"],
            },
        )

    def execute(self, ctx: Any, app: str = "", **_: Any) -> ToolResult:
        invalidate(ctx, app)
        return self.call(ctx, {"app": app})


class AppStateFunction(_ComputerFunction):
    action = "app_state"

    def __init__(self) -> None:
        super().__init__(
            "computer_app_state",
            "Take a snapshot of an app's accessibility tree: every window, control, its role, "
            "title, value and a [ref] you can act on.\n"
            "THIS IS THE EXPENSIVE CALL (a snapshot costs thousands of tokens). Take one, then "
            "act on several elements from it. Only take another after the UI has actually "
            "changed.",
            {
                "type": "object",
                "properties": {"app": {"type": "string", "description": "bundle id"}},
                "required": ["app"],
            },
        )

    def execute(self, ctx: Any, app: str = "", **_: Any) -> ToolResult:
        key = _cache_key(ctx, app)
        cached = _SNAPSHOTS.get(key)
        if cached is not None:
            return ToolResult(
                content=cached + "\n\n(unchanged since your last snapshot — this one came from "
                                 "cache, so it cost nothing)"
            )
        result = self.call(ctx, {"app": app})
        if not result.is_error and isinstance(result.content, str):
            _SNAPSHOTS[key] = result.content
        return result


class ClickFunction(_ComputerFunction):
    action = "click"

    def __init__(self) -> None:
        super().__init__(
            "computer_click",
            "Click an element. Give `target` (a [ref], an id=, or an exact title from the last "
            "snapshot) — that survives the window being moved. Only fall back to `point` when "
            "the element is not in the tree at all.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "bundle id"},
                    "target": {"type": "string", "description": "[ref], identifier or title"},
                    "point": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "[x, y] screen coordinates; last resort",
                    },
                },
                "required": ["app"],
            },
        )

    def execute(self, ctx: Any, app: str = "", target: str | None = None,
                point: list | None = None, **_: Any) -> ToolResult:
        arguments: dict[str, Any] = {"app": app}
        if target:
            arguments["target"] = target
        if point:
            arguments["point"] = point
        return self.call(ctx, arguments)


class TypeTextFunction(_ComputerFunction):
    action = "type_text"

    def __init__(self) -> None:
        super().__init__(
            "computer_type_text",
            "Type text one character at a time into whatever has focus. Slow, and it does not "
            "always land where you expect. PREFER computer_set_value, which writes straight "
            "into a control.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "bundle id"},
                    "text": {"type": "string"},
                },
                "required": ["app", "text"],
            },
        )

    def execute(self, ctx: Any, app: str = "", text: str = "", **_: Any) -> ToolResult:
        return self.call(ctx, {"app": app, "text": text})


class SetValueFunction(_ComputerFunction):
    action = "set_value"

    def __init__(self) -> None:
        super().__init__(
            "computer_set_value",
            "Write a value straight into a control (text area, field, checkbox). This is the "
            "reliable way to put text somewhere — use it instead of computer_type_text "
            "whenever the target is in the accessibility tree.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "bundle id"},
                    "target": {"type": "string", "description": "[ref], identifier or title"},
                    "value": {"type": "string"},
                },
                "required": ["app", "target", "value"],
            },
        )

    def execute(self, ctx: Any, app: str = "", target: str = "", value: str = "",
                **_: Any) -> ToolResult:
        return self.call(ctx, {"app": app, "target": target, "value": value})


class PressKeyFunction(_ComputerFunction):
    action = "press_key"

    def __init__(self) -> None:
        super().__init__(
            "computer_press_key",
            "Press a key combination, e.g. super+n (new), super+s (save), return, escape, tab, "
            "shift+tab, up/down/left/right.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "bundle id"},
                    "key": {"type": "string", "description": "e.g. super+n"},
                },
                "required": ["app", "key"],
            },
        )

    def execute(self, ctx: Any, app: str = "", key: str = "", **_: Any) -> ToolResult:
        return self.call(ctx, {"app": app, "key": key})


class ScrollFunction(_ComputerFunction):
    action = "scroll"

    def __init__(self) -> None:
        super().__init__(
            "computer_scroll",
            "Scroll the frontmost window of an app.",
            {
                "type": "object",
                "properties": {
                    "app": {"type": "string", "description": "bundle id"},
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "amount": {"type": "integer", "description": "steps, default 3"},
                },
                "required": ["app", "direction"],
            },
        )

    def execute(self, ctx: Any, app: str = "", direction: str = "down", amount: int = 3,
                **_: Any) -> ToolResult:
        return self.call(ctx, {"app": app, "direction": direction, "amount": int(amount or 3)})


INSTRUCTIONS = """You can drive real applications on the user's Mac through the accessibility
API. This actually moves things on their screen - be deliberate.

Work in this order, and do not skip a step:
1. ALREADY KNOWN -> replay it. Skills you have learned are listed in this prompt; if one of
   them matches, call computer_run_skill instead of exploring. You do not need a tool call to
   find out whether a skill exists - the list is right there.
2. NOT KNOWN -> explore. computer_app_state to see the tree, then act on the elements it
   shows you. Prefer computer_set_value over computer_type_text. Take a fresh snapshot only
   after the UI has really changed.
3. STILL NOT WORKING -> say so. Do not describe an outcome you did not achieve.

Practical rules:
- Address apps by BUNDLE ID (com.apple.TextEdit). This Mac's interface may be localised, and
  a localised name cannot be resolved.
- You never see a screenshot. You see the accessibility tree. Do not claim to have "looked at
  the screen".
- computer_app_state is the expensive call. One snapshot, several actions.
- Finish every flow with computer_confirm_task so the system knows whether it worked."""


class ComputerToolSet(ToolSet):
    def __init__(self, tool: Tool, functions: list[ToolFunction]) -> None:
        super().__init__(
            slug=SLUG,
            functions=functions,
            max_consecutive_calls=MAX_CONSECUTIVE_CALLS,
            name=tool.name or "Computer use (macOS)",
            kind="computer",
        )

    def extra_instructions(self, ctx: Any) -> str:
        return INSTRUCTIONS

    def skill_index(self, ctx: Any) -> list[str]:
        """已学会的技能索引，拼进 system prompt（阶段 9 填内容）。"""
        try:
            from app.tools.computer.skills.registry import skill_index_lines

            return skill_index_lines(ctx)
        except ImportError:
            return []


def base_functions() -> list[ToolFunction]:
    return [
        DoctorFunction(),
        ListAppsFunction(),
        OpenAppFunction(),
        AppStateFunction(),
        ClickFunction(),
        TypeTextFunction(),
        SetValueFunction(),
        PressKeyFunction(),
        ScrollFunction(),
    ]


def build_computer_toolset(tool: Tool) -> ToolSet:
    functions = base_functions()
    try:  # 阶段 9：技能记录/回放/确认
        from app.tools.computer.skills.functions import skill_functions

        functions += skill_functions()
    except ImportError:
        pass
    return ComputerToolSet(tool, functions)
