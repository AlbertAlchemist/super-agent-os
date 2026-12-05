"""files toolset —— 让 agent 能搜索、读取、取用文件管理里的文件。

管理员在后台传上去的文件，**下一次工具调用就能被搜到**：
写操作会立刻让索引失效，而这里每次调用都读最新的索引。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.files import service
from app.models import Tool
from app.tools.base import ToolFunction, ToolResult, ToolSet

log = logging.getLogger("agentos.tools.files")

SLUG = "files"
MAX_RESULTS = 60
MAX_CONSECUTIVE_CALLS = 25


def _format(entries: list[service.Entry]) -> str:
    if not entries:
        return "No files matched."
    width = max(len(f"{e.root}/{e.rel}") for e in entries)
    lines = []
    for entry in entries:
        location = f"{entry.root}/{entry.rel}"
        kind = "dir " if entry.is_dir else "file"
        size = "-" if entry.is_dir else service.human_size(entry.size)
        lines.append(f"{kind} {location.ljust(width)}  {size:>9}  {entry.modified_iso}")
    return "\n".join(lines)


class SearchFunction(ToolFunction):
    name = f"{SLUG}_search"
    description = (
        "Search every file this system holds, by any part of its path. Instant, and it sees "
        "files the moment they are added.\n"
        "Query syntax: several words are ANDed; `*` and `?` are wildcards; `ext:pdf` limits "
        "by extension; `in:library` limits to one area (library / attachments / workspaces); "
        "`files:` hides directories.\n"
        "Areas: library = files an administrator put there for you, attachments = files from "
        "chat, workspaces = the tools' own working directories."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "e.g. 'report ext:pdf', 'in:library 2026', 'flow*.png'",
            },
            "limit": {"type": "integer", "description": "max results, default 30"},
        },
        "required": ["query"],
    }

    def execute(self, ctx: Any, query: str = "", limit: int = 30, **_: Any) -> ToolResult:
        limit = max(1, min(int(limit or 30), MAX_RESULTS))
        entries = service.search(query, limit=limit)
        header = f"{len(entries)} match(es) for {query!r}."
        if entries:
            header += (
                f"\nTo use one: {SLUG}_stage with the path and the tool that should work on it, "
                f"or {SLUG}_read for text, or {SLUG}_deliver to hand it to the user."
            )
        return ToolResult(content=f"{header}\n\n{_format(entries)}")


class ListFunction(ToolFunction):
    name = f"{SLUG}_list"
    description = (
        "List one directory. Areas: library, attachments, workspaces. "
        "Leave path empty for the top of the area."
    )
    parameters = {
        "type": "object",
        "properties": {
            "root": {"type": "string", "description": "library / attachments / workspaces"},
            "path": {"type": "string", "description": "directory inside that area"},
        },
        "required": ["root"],
    }

    def execute(self, ctx: Any, root: str = "library", path: str = "", **_: Any) -> ToolResult:
        try:
            root_obj, _target, entries = service.listdir(root, path)
        except service.FileError as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True)
        location = f"{root_obj.name}/{path}".rstrip("/")
        return ToolResult(content=f"{location or root_obj.name}:\n\n{_format(entries)}")


class ReadFunction(ToolFunction):
    name = f"{SLUG}_read"
    description = (
        "Read a text file (source, CSV, JSON, Markdown, config …). Binary files and very "
        "large files are refused - stage those into a tool instead."
    )
    parameters = {
        "type": "object",
        "properties": {
            "root": {"type": "string", "description": "library / attachments / workspaces"},
            "path": {"type": "string", "description": "path inside that area"},
            "max_chars": {"type": "integer", "description": "default 20000"},
        },
        "required": ["root", "path"],
    }

    def execute(self, ctx: Any, root: str = "library", path: str = "",
                max_chars: int = 20000, **_: Any) -> ToolResult:
        try:
            text, truncated = service.read_text(root, path, max_chars=int(max_chars or 20000))
        except service.FileError as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True)
        suffix = f"\n\n... [truncated at {max_chars} characters]" if truncated else ""
        return ToolResult(content=f"{root}/{path}:\n\n{text}{suffix}")


class StageFunction(ToolFunction):
    name = f"{SLUG}_stage"
    description = (
        "Copy a file into a tool's working directory for THIS conversation, so that tool can "
        "use it. This is how a file from the library gets into mermaid / model3d / qgis / "
        "slides / libreoffice / n8n / drawio. After staging, refer to it by its bare name in "
        "that tool's commands."
    )
    parameters = {
        "type": "object",
        "properties": {
            "root": {"type": "string", "description": "library / attachments / workspaces"},
            "path": {"type": "string", "description": "path inside that area"},
            "tool": {
                "type": "string",
                "description": "slug of the tool that should receive it, e.g. 'qgis'",
            },
            "as_name": {"type": "string", "description": "optional new bare file name"},
        },
        "required": ["root", "path", "tool"],
    }

    def execute(self, ctx: Any, root: str = "library", path: str = "", tool: str = "",
                as_name: str | None = None, **_: Any) -> ToolResult:
        enabled = list(ctx.enabled_tool_slugs or [])
        if tool not in enabled:
            return ToolResult(
                content=(
                    f"Error: the '{tool}' tool is not enabled in this conversation, so it has "
                    f"no working directory to stage into. Enabled tools: "
                    f"{', '.join(s for s in enabled if s != SLUG) or '(none)'}."
                ),
                is_error=True,
            )
        try:
            target = service.stage_into(root, path, tool, ctx.conversation.uuid, as_name)
        except service.FileError as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True)
        return ToolResult(
            content=(
                f"Copied {root}/{path} into the {tool} workspace as '{target.name}' "
                f"({service.human_size(target.stat().st_size)}). "
                f"Use that bare name in {tool}'s commands."
            )
        )


class DeliverFunction(ToolFunction):
    name = f"{SLUG}_deliver"
    description = "Give a file straight to the user as a download in the chat."
    parameters = {
        "type": "object",
        "properties": {
            "root": {"type": "string", "description": "library / attachments / workspaces"},
            "path": {"type": "string", "description": "path inside that area"},
            "desired_name": {"type": "string", "description": "optional nicer file name"},
        },
        "required": ["root", "path"],
    }

    def execute(self, ctx: Any, root: str = "library", path: str = "",
                desired_name: str | None = None, **_: Any) -> ToolResult:
        from app.chat.attachments import guess_mimetype, respond_with_attachments

        try:
            _root, target = service.resolve(root, path)
        except service.FileError as exc:
            return ToolResult(content=f"Error: {exc}", is_error=True)
        if not target.is_file():
            return ToolResult(content=f"Error: '{path}' is not a file.", is_error=True)

        filename = Path(desired_name).name if desired_name else target.name
        mimetype = guess_mimetype(filename)

        def callback() -> None:
            respond_with_attachments(ctx, f"这是文件：{filename}", [(target, filename, mimetype)])

        return ToolResult(
            content=(
                f"Success. '{filename}' ({mimetype}, {target.stat().st_size} bytes) has been "
                f"delivered to the user as a download in the chat."
            ),
            callback=callback,
        )


class FilesToolSet(ToolSet):
    def __init__(self, tool: Tool) -> None:
        super().__init__(
            slug=SLUG,
            functions=[
                SearchFunction(), ListFunction(), ReadFunction(),
                StageFunction(), DeliverFunction(),
            ],
            max_consecutive_calls=MAX_CONSECUTIVE_CALLS,
            name=tool.name or "File manager",
            kind="builtin",
        )

    def extra_instructions(self, ctx: Any) -> str:
        summary = service.stats()
        counts = ", ".join(
            f"{info['label']} {info['files']} 个文件" for info in summary["roots"].values()
        )
        return (
            "You can search and use the files this system holds.\n"
            f"Right now: {counts}.\n"
            "- Start with files_search - it matches any part of the path and is instant.\n"
            "- A file has to be staged into a tool's working directory before that tool can\n"
            "  open it: files_stage(root, path, tool). The tool has to be enabled in this\n"
            "  conversation.\n"
            "- Files an administrator adds show up immediately; if the user says they just\n"
            "  uploaded something, search again rather than saying you cannot see it."
        )


def build_files_toolset(tool: Tool) -> ToolSet:
    return FilesToolSet(tool)
