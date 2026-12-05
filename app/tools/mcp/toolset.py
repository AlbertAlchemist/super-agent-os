"""MCP toolset（规格 06-mcp-client.md §toolset.py）。

**发现（tools/list）不能挡在关键路径上。** 每条消息都解析一次函数集，
如果每次都去 server 拉列表，等于给每轮对话加一次网络往返，server 一挂全员报错。
→ 工具列表缓存 300 秒，缓存 key 带 tool.updated_at（管理员一改配置立即失效）；
  失败时缓存空列表 30 秒并降级为「该 server 没有工具」，不影响别的工具。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from app.models import Tool
from app.tools.base import ToolFunction, ToolResult, ToolSet
from app.tools.mcp.client import McpEndpoint, McpError, render_tool_result
from app.tools.mcp.schema import function_name, narrow_input_schema

log = logging.getLogger("agentos.mcp.toolset")

DISCOVERY_TTL = 300
FAILURE_TTL = 30
MAX_TOOLS_PER_SERVER = 60
MAX_RESULT_CHARS = 12000
MAX_CONSECUTIVE_CALLS = 12

# key -> (expires_at, tools, instructions, error)
_DISCOVERY: dict[str, tuple[float, list[dict[str, Any]], str, str | None]] = {}


def _spec_of(tool: Tool) -> dict[str, Any]:
    spec = tool.spec or {}
    return {
        "url": (spec.get("url") or "").strip(),
        "token": spec.get("token") or None,
        "allowed_tools": [t for t in (spec.get("allowed_tools") or []) if isinstance(t, str)],
        "allow_private_hosts": bool(spec.get("allow_private_hosts")),
    }


def endpoint_for(tool: Tool) -> McpEndpoint:
    spec = _spec_of(tool)
    return McpEndpoint(
        spec["url"], spec["token"], allow_private_hosts=spec["allow_private_hosts"]
    )


def discover(tool: Tool, *, force: bool = False) -> tuple[list[dict[str, Any]], str, str | None]:
    key = f"{tool.slug}@{tool.updated_at.isoformat() if tool.updated_at else ''}"
    now = time.monotonic()
    if not force:
        cached = _DISCOVERY.get(key)
        if cached and cached[0] > now:
            return cached[1], cached[2], cached[3]

    spec = _spec_of(tool)
    if not spec["url"]:
        _DISCOVERY[key] = (now + FAILURE_TTL, [], "", "这个 MCP 工具没有配置 url。")
        return [], "", "这个 MCP 工具没有配置 url。"

    endpoint = endpoint_for(tool)
    try:
        endpoint.initialize()
        tools = endpoint.list_tools()
    except McpError as exc:
        log.warning("MCP 发现失败 slug=%s: %s", tool.slug, exc)
        # 降级：这台 server 暂时没有工具，别的工具照常可用，聊天不报错
        _DISCOVERY[key] = (now + FAILURE_TTL, [], "", str(exc))
        return [], "", str(exc)
    except Exception as exc:  # pragma: no cover
        log.exception("MCP 发现炸了 slug=%s", tool.slug)
        _DISCOVERY[key] = (now + FAILURE_TTL, [], "", str(exc))
        return [], "", str(exc)

    allowed = set(spec["allowed_tools"])
    if allowed:
        tools = [t for t in tools if t.get("name") in allowed]
    tools = tools[:MAX_TOOLS_PER_SERVER]
    _DISCOVERY[key] = (now + DISCOVERY_TTL, tools, endpoint.instructions, None)
    return tools, endpoint.instructions, None


def clear_discovery_cache() -> None:
    _DISCOVERY.clear()


class McpFunction(ToolFunction):
    def __init__(self, tool: Tool, descriptor: dict[str, Any]) -> None:
        self._tool_slug = tool.slug
        self._tool_id = tool.id
        self.remote_name = descriptor.get("name", "")
        self.name = function_name(tool.slug, self.remote_name)
        description = (descriptor.get("description") or "").strip()
        self.description = description or f"Call the '{self.remote_name}' tool on {tool.name}."
        self.parameters = narrow_input_schema(descriptor.get("inputSchema") or {})

    def execute(self, ctx: Any, **params: Any) -> ToolResult:
        from sqlalchemy import select

        tool = ctx.db.scalar(select(Tool).where(Tool.slug == self._tool_slug))
        if tool is None:
            return ToolResult(
                content=f"Error: the MCP server '{self._tool_slug}' is no longer configured.",
                is_error=True,
            )
        try:
            result = endpoint_for(tool).call_tool(self.remote_name, params)
        except McpError as exc:
            # 工具调用失败要渲染成模型能读懂的文本，不要 500
            return ToolResult(
                content=f"Error: calling '{self.remote_name}' on {tool.name} failed: {exc}",
                is_error=True,
            )
        except Exception as exc:  # pragma: no cover
            log.exception("MCP 调用炸了 %s", self.name)
            return ToolResult(content=f"Error: {exc}", is_error=True)

        text, is_error = render_tool_result(result, MAX_RESULT_CHARS)
        return ToolResult(content=text, is_error=is_error)


class McpToolSet(ToolSet):
    def __init__(self, tool: Tool, functions: list[ToolFunction], instructions: str) -> None:
        super().__init__(
            slug=tool.slug,
            functions=functions,
            max_consecutive_calls=MAX_CONSECUTIVE_CALLS,
            name=tool.name,
            kind="mcp",
        )
        self._instructions = instructions

    def extra_instructions(self, ctx: Any) -> str:
        """server 返回的 instructions 往往是它唯一说明「工具该怎么组合」的地方。"""
        if not self._instructions:
            return ""
        return f"About the {self.name} tools (from the server itself):\n{self._instructions}"


def build_mcp_toolset(tool: Tool) -> ToolSet:
    descriptors, instructions, error = discover(tool)
    functions: list[ToolFunction] = []
    seen: set[str] = set()
    for descriptor in descriptors:
        if not descriptor.get("name"):
            continue
        fn = McpFunction(tool, descriptor)
        if fn.name in seen:
            continue
        seen.add(fn.name)
        functions.append(fn)
    if error:
        log.info("MCP %s 暂时降级为 0 个工具：%s", tool.slug, error)
    return McpToolSet(tool, functions, instructions)
