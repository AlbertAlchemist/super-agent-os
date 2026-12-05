"""slug -> ToolSet 的解析、缓存、启用判定。

规格 04：spec 坏掉时**不能让聊天挂掉**——返回空 toolset 并记 error 日志。
规格 12 第 20 条：工具集对象在一次请求内的身份必须稳定，所以带 TTL 缓存。
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from cachetools import TTLCache
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Tool
from app.tools.base import ToolSet

log = logging.getLogger("agentos.tools")

# key: (slug, updated_at.isoformat())
_CACHE: TTLCache = TTLCache(maxsize=256, ttl=20)

# kind -> builder。各阶段实现后在这里注册，避免 registry 依赖尚未实现的模块。
_BUILDERS: dict[str, Callable[[Tool], ToolSet]] = {}


def register_builder(kind: str, builder: Callable[[Tool], ToolSet]) -> None:
    _BUILDERS[kind] = builder


def _load_builders() -> None:
    """惰性导入，避免循环依赖；某一类还没实现时不影响其余。"""
    if "cli" not in _BUILDERS:
        try:
            from app.tools.cli.toolset import build_cli_toolset

            register_builder("cli", build_cli_toolset)
        except ImportError:  # 阶段 2 之前
            pass
    if "mcp" not in _BUILDERS:
        try:
            from app.tools.mcp.toolset import build_mcp_toolset

            register_builder("mcp", build_mcp_toolset)
        except ImportError:  # 阶段 6 之前
            pass
    if "builtin" not in _BUILDERS:
        from app.tools.builtin.events import build_events_toolset
        from app.tools.builtin.files import build_files_toolset
        from app.tools.builtin.review import build_review_toolset

        def _builtin(tool):
            if tool.slug in ("critic", "subagent"):
                return build_review_toolset(tool)
            if tool.slug == "events":
                return build_events_toolset(tool)
            return build_files_toolset(tool)

        register_builder("builtin", _builtin)
    if "computer" not in _BUILDERS:
        try:
            from app.tools.computer.toolset import build_computer_toolset

            register_builder("computer", build_computer_toolset)
        except ImportError:  # 阶段 8 之前
            pass


def build_toolset(tool: Tool) -> ToolSet:
    """把一行 tool 变成 ToolSet。坏 spec 返回空 toolset，绝不抛给聊天。"""
    _load_builders()
    key = (tool.slug, tool.updated_at.isoformat() if tool.updated_at else "")
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    builder = _BUILDERS.get(tool.kind)
    if builder is None:
        log.error("工具 %s 的类型 %r 还没有实现 builder", tool.slug, tool.kind)
        toolset = ToolSet(slug=tool.slug, functions=[], name=tool.name, kind=tool.kind)
    else:
        try:
            toolset = builder(tool)
        except Exception as exc:
            log.exception("构建 toolset 失败 slug=%s: %s", tool.slug, exc)
            toolset = ToolSet(slug=tool.slug, functions=[], name=tool.name, kind=tool.kind)

    _CACHE[key] = toolset
    return toolset


def enabled_tools(db: Session) -> list[Tool]:
    return list(db.scalars(select(Tool).where(Tool.is_enabled.is_(True)).order_by(Tool.slug)))


def toolsets_for(db: Session, slugs: list[str]) -> list[ToolSet]:
    """按会话勾选的 slug 取 toolset，按 slug 排序（system prompt 顺序必须稳定）。"""
    if not slugs:
        return []
    wanted = set(slugs)
    rows = [t for t in enabled_tools(db) if t.slug in wanted]
    return [build_toolset(t) for t in sorted(rows, key=lambda t: t.slug)]


def clear_cache() -> None:
    """管理画面的「重新加载」按钮。"""
    _CACHE.clear()
