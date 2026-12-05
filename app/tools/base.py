"""三类工具收敛到的同一个内部抽象（规格 03-agent-loop.md）。

CLI / MCP / computer use 都实现 ToolFunction + ToolSet，
所以 agent 循环、权限、审计、管理画面都只写一遍。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ToolResult:
    """工具的返回。

    content : 回给模型的 tool_result 内容（字符串或 content block 列表）。
    callback: 在工具结果**已经返回之后**才执行的副作用（建附件消息、写审计）。
              放在这里，一个失败的副作用就不会把工具调用本身搞挂。
    """

    content: str | list[dict[str, Any]]
    callback: Callable[[], None] | None = None
    is_error: bool = False


class ChatContext(Protocol):
    """execute() 拿到的上下文。实体定义在 chat/loop.py。"""

    conversation: Any
    user: str
    message: Any
    enabled_tool_slugs: list[str]
    language: str


class ToolFunction:
    """模型看到的一个函数。"""

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {}

    def execute(self, ctx: ChatContext, **params: Any) -> ToolResult:  # pragma: no cover
        raise NotImplementedError

    def accepts_attachment_mimetype(self, mimetype: str) -> bool:
        return False

    def to_api_schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }


@dataclass
class ToolSet:
    """一个软件对应的一组函数。管理员看到的是 toolset，模型看到的是函数。"""

    slug: str
    functions: list[ToolFunction] = field(default_factory=list)
    # 本轮内这个 toolset 最多连续被调多少次
    max_consecutive_calls: int = 1
    name: str = ""
    kind: str = "cli"

    def extra_instructions(self, ctx: ChatContext) -> str:
        """拼进 system prompt 的说明书。"""
        return ""

    def accepts_attachment_mimetype(self, mimetype: str) -> bool:
        return any(f.accepts_attachment_mimetype(mimetype) for f in self.functions)

    def function_by_name(self, name: str) -> ToolFunction | None:
        for f in self.functions:
            if f.name == name:
                return f
        return None


class SimpleToolFunction(ToolFunction):
    """用闭包快速造一个函数（内建函数、测试用）。"""

    def __init__(
        self,
        name: str,
        description: str,
        parameters: dict[str, Any],
        handler: Callable[..., ToolResult],
        accepts: Callable[[str], bool] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters
        self._handler = handler
        self._accepts = accepts

    def execute(self, ctx: ChatContext, **params: Any) -> ToolResult:
        return self._handler(ctx, **params)

    def accepts_attachment_mimetype(self, mimetype: str) -> bool:
        return bool(self._accepts and self._accepts(mimetype))
