"""沙箱路径与参数检查（规格 04-cli-adapter.md §沙箱）。

按 (工具, 会话) 双重隔离：一个工具看不到另一个工具的文件，也看不到别的会话的文件。
拒绝一律**返回**给模型（"Error: ..."），不抛异常——被拒绝的命令是模型能据此改正的反馈。
"""
from __future__ import annotations

from pathlib import Path

from app.config import get_settings


class WorkspaceError(ValueError):
    """路径检查不通过。调用方要把它渲染成 tool_result 文本，不要让它冒泡。"""


def workspace_for(slug: str, conversation_uuid: str) -> Path:
    root = get_settings().workspace_root / slug / conversation_uuid
    root.mkdir(parents=True, exist_ok=True)
    return root


def resolve_in_workspace(workspace: Path, rel: str) -> Path:
    """把模型给的相对路径解析成沙箱内的绝对路径。

    resolve() 会跟随符号链接，所以先前命令种下的软链也逃不出去。
    """
    if not rel or not str(rel).strip():
        raise WorkspaceError("Error: the file name is empty. Pass a bare relative file name.")

    rel = str(rel).strip()
    if rel.startswith("/") or rel.startswith("~"):
        raise WorkspaceError(
            f"Error: '{rel}' is an absolute path. Pass a bare relative file name — "
            f"everything happens inside this conversation's private workspace directory."
        )

    root = workspace.resolve()
    candidate = (root / rel).resolve()
    if candidate != root and root not in candidate.parents:
        raise WorkspaceError(
            f"Error: '{rel}' resolves outside the workspace. "
            f"Only files inside the workspace can be used."
        )
    return candidate


def check_args(args: list[str], workspace: Path | None = None) -> None:
    """只拒绝**可能逃逸的形状**，其余原样放行。

    适配层不可能知道任意 CLI 的哪个参数是路径，所以形状检查是主力：
      - 以 / 或 ~ 开头 → 拒绝
      - 路径分段里含 .. → 拒绝
      - --flag=value 形式：把 value 拆出来再查一遍
        （不这么做的话 --output=/etc/passwd 会整个绕过上面两条）

    形状检查拦不住的一种情况：先前的命令在沙箱里种了一个指向 /etc 的软链，
    再用 `etc_link/passwd` 这种**看上去完全合法**的相对路径穿出去。
    所以传了 workspace 时，还要把每个参数当路径 resolve 一次
    （resolve 会跟随软链），落到沙箱外面就拒绝。
    """
    root = workspace.resolve() if workspace is not None else None

    for arg in args:
        if not isinstance(arg, str):
            raise WorkspaceError(
                f"Error: every element of args must be a string, got {type(arg).__name__}."
            )
        _check_one(arg, arg)
        _check_symlink_escape(root, arg, arg)
        if arg.startswith("-") and "=" in arg:
            value = arg.split("=", 1)[1]
            _check_one(value, arg)
            _check_symlink_escape(root, value, arg)


def _check_symlink_escape(root: Path | None, value: str, original: str) -> None:
    if root is None or not value:
        return
    try:
        resolved = (root / value).resolve()
    except OSError:
        return  # 路径太长/坏掉之类：交给 CLI 自己报错
    if resolved == root or root in resolved.parents:
        return
    raise WorkspaceError(
        f"Error: '{original}' points outside the workspace (it resolves to {resolved} "
        f"through a symlink). Only files that really live inside the workspace can be used."
    )


def _check_one(value: str, original: str) -> None:
    if value.startswith("/"):
        raise WorkspaceError(
            f"Error: '{original}' contains an absolute path. Use bare relative file names; "
            f"the command already runs inside this conversation's workspace directory."
        )
    if value.startswith("~"):
        raise WorkspaceError(
            f"Error: '{original}' refers to a home directory. Use bare relative file names."
        )
    if ".." in Path(value).parts:
        raise WorkspaceError(
            f"Error: '{original}' walks out of the workspace with '..'. "
            f"Use bare relative file names."
        )


def check_subcommand(allowed: list[str], args: list[str]) -> None:
    """第一个非 flag 的 token 必须在白名单里。

    注意 `--project deck.json export render` 这种：全局选项在子命令**前面**，
    所以要跳过 flag 及其取值，不能把 deck.json 当成子命令。
    """
    if not allowed:
        return

    index = 0
    while index < len(args):
        token = args[index]
        if token.startswith("-"):
            if "=" in token:
                index += 1
                continue
            nxt = args[index + 1] if index + 1 < len(args) else None
            # 下一个 token 如果本身就是合法子命令，说明这个 flag 是布尔开关（--json export …）；
            # 否则它是这个 flag 的取值（--project deck.json export …），要一起跳过。
            if nxt is not None and not nxt.startswith("-") and nxt not in allowed:
                index += 2
            else:
                index += 1
            continue
        if token in allowed:
            return
        raise WorkspaceError(
            f"Error: '{token}' is not an allowed command. Allowed commands: "
            f"{', '.join(allowed)}."
        )
    raise WorkspaceError(
        f"Error: no command given. The first non-option argument has to be one of: "
        f"{', '.join(allowed)}."
    )


def list_workspace(workspace: Path, limit: int = 200) -> str:
    """_ls 的输出。"""
    root = workspace.resolve()
    entries: list[tuple[str, int]] = []
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if name.startswith(".") or "/." in name:
            continue  # 隐藏的配置/缓存目录（XDG_CONFIG_HOME 之类）不是模型该看的
        if path.is_file():
            entries.append((name, path.stat().st_size))
        if len(entries) >= limit:
            break
    if not entries:
        return "The workspace is empty."
    width = max(len(n) for n, _ in entries)
    lines = [f"{name.ljust(width)}  {_human(size)}" for name, size in entries]
    return "\n".join(lines)


def _human(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size} B"
