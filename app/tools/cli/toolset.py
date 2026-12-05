"""spec -> ToolSet 的生成（规格 04-cli-adapter.md §生成出来的函数）。

接一个新命令行软件 = 往数据库插一行 JSON。这一层写好了，第 40 个工具和第 1 个成本一样。
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

from app.models import Tool
from app.tools.base import ToolFunction, ToolResult, ToolSet
from app.tools.cli.runner import run_command
from app.tools.cli.spec import IMPORT_MAX_BYTES, WRITE_MAX_CHARS, CliToolSpec, parse_spec
from app.tools.cli.workspace import (
    WorkspaceError,
    check_args,
    check_subcommand,
    list_workspace,
    resolve_in_workspace,
    workspace_for,
)

log = logging.getLogger("agentos.cli.toolset")


# ─────────────────────────────────────────────── 说明书（这是最值钱的字段）
def run_description(spec: CliToolSpec) -> str:
    parts = [
        f"Run one `{spec.binary}` command to work with {spec.name}.",
        "",
        "The command runs inside a private workspace directory for this conversation, so pass",
        "bare relative file names (never absolute paths). Arguments are passed straight to the",
        "program without a shell.",
    ]
    if spec.usage.strip():
        parts += ["", spec.usage.strip()]
    if spec.allowed_subcommands:
        parts += ["", f"Allowed commands: {', '.join(spec.allowed_subcommands)}."]
    if spec.has_write:
        parts += [
            "",
            f"Put the input text in the workspace with `{spec.prefix}_write` before running "
            f"the command.",
        ]
    if spec.has_import:
        parts += [
            "",
            f"A file the user attached is not in the workspace until you copy it there with "
            f"`{spec.prefix}_import`.",
        ]
    parts += [
        "",
        "When a command's options are unclear, run it with `--help` first.",
        f"After producing the final file, call `{spec.prefix}_deliver` to give it to the user.",
    ]
    return "\n".join(parts)


def extra_instructions_text(spec: CliToolSpec) -> str:
    """规格 03-agent-loop.md 原文照抄。

    没有这段，命令一失败模型就会停下来问「要我重试吗？」，一整轮就废了。
    实测中「失败是信息，别问，自己改」这一句的效果，比把工具调用上限从 30 提到 40 大得多。
    """
    lines = [
        f"You are driving the `{spec.binary}` command line tool for {spec.name}.",
        "- A command that fails is information, not a stop sign. Read the error, change the",
        "  input it complained about, and run it again. Do not ask the user for permission to",
        "  retry, and do not hand back a file that the tool refused to produce cleanly.",
        "- Deliver a file only after the command that produces it has succeeded.",
    ]
    if spec.has_show:
        lines += [
            f"- Before delivering anything visual, render a preview and call `{spec.prefix}_show`",
            "  on it. You will see the image on your next step: say what it actually shows, and if",
            "  that is not what the user asked for, fix the source and rebuild. A file that passes",
            "  every automatic check can still be the wrong shape.",
        ]
    lines += [
        "- If the same command fails three times for the same reason, stop and explain what",
        "  you tried.",
    ]
    return "\n".join(lines)


# ───────────────────────────────────────────────────────────── 函数实现
class _CliFunction(ToolFunction):
    def __init__(self, spec: CliToolSpec, suffix: str, description: str, parameters: dict) -> None:
        self.spec = spec
        self.name = f"{spec.prefix}_{suffix}"
        self.description = description
        self.parameters = parameters

    def workspace(self, ctx: Any) -> Path:
        return workspace_for(self.spec.slug, ctx.conversation.uuid)


class RunFunction(_CliFunction):
    def __init__(self, spec: CliToolSpec) -> None:
        super().__init__(
            spec,
            "run",
            run_description(spec),
            {
                "type": "object",
                "properties": {
                    "args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "The command line arguments as an already-split array of tokens, "
                            "without the program name. Example: "
                            '["-i", "flow.mmd", "-o", "flow.png"]. Do not pass a single string, '
                            "do not use shell quoting, and do not use absolute paths."
                        ),
                    }
                },
                "required": ["args"],
            },
        )

    def execute(self, ctx: Any, args: list[str] | None = None, **_: Any) -> ToolResult:
        args = list(args or [])
        workspace = self.workspace(ctx)
        try:
            check_args(args, workspace)
            check_subcommand(self.spec.allowed_subcommands, args)
        except WorkspaceError as exc:
            return ToolResult(content=str(exc), is_error=True)

        outcome = run_command(self.spec, workspace, args)
        return ToolResult(content=outcome.text, is_error=not outcome.ok)


class LsFunction(_CliFunction):
    def __init__(self, spec: CliToolSpec) -> None:
        super().__init__(
            spec,
            "ls",
            f"List the files currently in the {spec.name} workspace for this conversation, "
            f"with their sizes.",
            {"type": "object", "properties": {}},
        )

    def execute(self, ctx: Any, **_: Any) -> ToolResult:
        return ToolResult(content=list_workspace(self.workspace(ctx)))


class WriteFunction(_CliFunction):
    def __init__(self, spec: CliToolSpec) -> None:
        exts = ", ".join(spec.writable_extensions)
        super().__init__(
            spec,
            "write",
            f"Write a text file into the {spec.name} workspace, so a command can read it.\n"
            f"Allowed extensions: {exts}.\n"
            f"Writing the same path again replaces the file — that is how you fix a source file "
            f"after a command reported an error.",
            {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": f"Bare relative file name, e.g. 'diagram{spec.writable_extensions[0]}'.",
                    },
                    "content": {"type": "string", "description": "The full text of the file."},
                },
                "required": ["path", "content"],
            },
        )

    def execute(self, ctx: Any, path: str = "", content: str = "", **_: Any) -> ToolResult:
        try:
            target = resolve_in_workspace(self.workspace(ctx), path)
        except WorkspaceError as exc:
            return ToolResult(content=str(exc), is_error=True)

        ext = target.suffix.lower()
        if ext not in self.spec.writable_extensions:
            return ToolResult(
                content=(
                    f"Error: this tool can only write {', '.join(self.spec.writable_extensions)} "
                    f"files, not '{ext or path}'."
                ),
                is_error=True,
            )
        if len(content) > WRITE_MAX_CHARS:
            return ToolResult(
                content=(
                    f"Error: the content is {len(content)} characters, over the "
                    f"{WRITE_MAX_CHARS} character limit. Split it into smaller files."
                ),
                is_error=True,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        lines = content.count("\n") + 1
        return ToolResult(
            content=f"Wrote {target.name} ({len(content)} characters, {lines} lines) to the workspace."
        )


class ImportFunction(_CliFunction):
    def __init__(self, spec: CliToolSpec) -> None:
        super().__init__(
            spec,
            "import",
            f"Copy a file the user attached into the {spec.name} workspace so a command can read "
            f"it. Attached files are not in the workspace until you do this. Use the uuid shown "
            f"in the attachment note in the conversation.",
            {
                "type": "object",
                "properties": {
                    "uuid": {"type": "string", "description": "The uuid of the attached file."},
                    "path": {
                        "type": "string",
                        "description": "Optional bare relative name to save it as. Defaults to the original name.",
                    },
                },
                "required": ["uuid"],
            },
        )

    def accepts_attachment_mimetype(self, mimetype: str) -> bool:
        return self.spec.accepts_mimetype(mimetype)

    def execute(self, ctx: Any, uuid: str = "", path: str | None = None, **_: Any) -> ToolResult:
        from sqlalchemy import select

        from app.models import Attachment

        att = ctx.db.scalar(select(Attachment).where(Attachment.uuid == uuid.strip()))
        if att is None:
            return ToolResult(
                content=(
                    f"Error: there is no attachment with uuid '{uuid}'. "
                    f"Use the uuid from the attachment note in the conversation."
                ),
                is_error=True,
            )
        if att.message and att.message.conversation_id != ctx.conversation.id:
            return ToolResult(
                content="Error: that attachment belongs to a different conversation.",
                is_error=True,
            )
        if not self.spec.accepts_mimetype(att.mimetype):
            return ToolResult(
                content=(
                    f"Error: {self.spec.name} does not accept {att.mimetype} files. "
                    f"It accepts: {', '.join(self.spec.importable_mimetypes)}."
                ),
                is_error=True,
            )

        source = Path(att.path)
        if not source.exists():
            return ToolResult(
                content=f"Error: the stored file for '{att.filename}' is missing on disk.",
                is_error=True,
            )
        if source.stat().st_size > IMPORT_MAX_BYTES:
            return ToolResult(
                content=(
                    f"Error: '{att.filename}' is larger than the "
                    f"{IMPORT_MAX_BYTES // (1024 * 1024)} MB import limit."
                ),
                is_error=True,
            )

        try:
            target = resolve_in_workspace(self.workspace(ctx), path or att.filename)
        except WorkspaceError as exc:
            return ToolResult(content=str(exc), is_error=True)

        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        return ToolResult(
            content=(
                f"Imported '{att.filename}' into the workspace as {target.name} "
                f"({target.stat().st_size} bytes). Refer to it by that bare name."
            )
        )


class ShowFunction(_CliFunction):
    def __init__(self, spec: CliToolSpec) -> None:
        exts = ", ".join(spec.visual_extensions)
        super().__init__(
            spec,
            "show",
            f"Look at an image you produced ({exts}) before delivering it. The image is put in "
            f"front of you on your next step, so you can check that it is actually what the user "
            f"asked for.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Bare relative file name of the image."},
                    "expectation": {
                        "type": "string",
                        "description": (
                            "Optional: what this image is supposed to show, e.g. "
                            "'a 16-tooth gear seen from the top'. It is shown back to you next to "
                            "the image so you can compare."
                        ),
                    },
                },
                "required": ["path"],
            },
        )

    def execute(self, ctx: Any, path: str = "", expectation: str | None = None, **_: Any) -> ToolResult:
        from app.chat.attachments import build_show_result

        try:
            target = resolve_in_workspace(self.workspace(ctx), path)
        except WorkspaceError as exc:
            return ToolResult(content=str(exc), is_error=True)

        if target.suffix.lower() not in self.spec.visual_extensions:
            return ToolResult(
                content=(
                    f"Error: _show only handles {', '.join(self.spec.visual_extensions)} files, "
                    f"not '{target.suffix or path}'."
                ),
                is_error=True,
            )
        if not target.is_file():
            return ToolResult(
                content=(
                    f"Error: '{path}' is not in the workspace. Run the command that produces it "
                    f"first, or check the name with {self.spec.prefix}_ls."
                ),
                is_error=True,
            )
        return build_show_result(ctx, self.spec, target, expectation)


class DeliverFunction(_CliFunction):
    def __init__(self, spec: CliToolSpec) -> None:
        if spec.deliverable_extensions:
            what = f"Deliverable file types: {', '.join(spec.deliverable_extensions)}."
        else:
            what = "Any produced file can be delivered."
        super().__init__(
            spec,
            "deliver",
            f"Give a finished file from the {spec.name} workspace to the user as a download in "
            f"the chat. Only deliver a file after the command that produces it succeeded. "
            f"{what}",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Bare relative file name to deliver."},
                    "desired_name": {
                        "type": "string",
                        "description": "Optional nicer file name to show the user.",
                    },
                },
                "required": ["path"],
            },
        )

    def execute(self, ctx: Any, path: str = "", desired_name: str | None = None, **_: Any) -> ToolResult:
        from app.chat.attachments import deliver_file

        try:
            target = resolve_in_workspace(self.workspace(ctx), path)
        except WorkspaceError as exc:
            return ToolResult(content=str(exc), is_error=True)

        if not target.is_file():
            return ToolResult(
                content=(
                    f"Error: '{path}' is not in the workspace. Check the name with "
                    f"{self.spec.prefix}_ls, or run the command that produces it first."
                ),
                is_error=True,
            )
        allowed, why = self.spec.can_deliver(desired_name or target.name)
        if not allowed:
            return ToolResult(content=why, is_error=True)

        return deliver_file(ctx, self.spec, target, desired_name)


# ─────────────────────────────────────────────────────────────── ToolSet
class CliToolSet(ToolSet):
    def __init__(self, spec: CliToolSpec, functions: list[ToolFunction]) -> None:
        super().__init__(
            slug=spec.slug,
            functions=functions,
            max_consecutive_calls=spec.max_consecutive_calls,
            name=spec.name,
            kind="cli",
        )
        self.spec = spec

    def extra_instructions(self, ctx: Any) -> str:
        return extra_instructions_text(self.spec)


def build_functions(spec: CliToolSpec) -> list[ToolFunction]:
    functions: list[ToolFunction] = [RunFunction(spec), LsFunction(spec)]
    if spec.has_write:
        functions.append(WriteFunction(spec))
    if spec.has_import:
        functions.append(ImportFunction(spec))
    if spec.has_show:
        functions.append(ShowFunction(spec))
    functions.append(DeliverFunction(spec))
    return functions


def build_cli_toolset(tool: Tool) -> ToolSet:
    spec = parse_spec(tool.spec)
    return CliToolSet(spec, build_functions(spec))
