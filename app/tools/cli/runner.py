"""子进程执行（规格 04-cli-adapter.md §子进程执行 / §输出整形）。

**环境是从零构建的，不是 os.environ.copy()。** 对一个「参数由模型决定」的子进程来说，
把后端持有的所有密钥一股脑传下去，暴露面比看上去大得多。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from app.tools.cli.spec import CliToolSpec

log = logging.getLogger("agentos.cli.runner")

MINIMAL_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# 摘要保留首尾：Python 系工具把异常放最后，Node 系工具（mmdc、n8n）先打错误后打 40 行栈。
# 只取尾等于把 `Parse error on line 4` 全丢掉，模型只能看到一堆 `at frameN`。
HEAD_LINES = 6
TAIL_LINES = 4


@dataclass
class RunOutcome:
    ok: bool
    text: str


def build_env(spec: CliToolSpec, workspace: Path) -> dict[str, str]:
    env = {
        "PATH": MINIMAL_PATH,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(workspace),  # 别让配置落到真 HOME
    }
    # 凭据只能通过 env_passthrough 点名进入，而且变量没设置时**不注入空串**——
    # 让 CLI 报它自己的 "Not authenticated"，而不是一个假的错误密钥。
    for key in spec.env_passthrough:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.update(spec.resolved_env(workspace))
    return env


def binary_missing_message(binary: str) -> str:
    return (
        f"Error: '{binary}' is not installed in this environment. "
        f"Ask an administrator to install it."
    )


def run_command(spec: CliToolSpec, workspace: Path, args: list[str]) -> RunOutcome:
    binary = spec.binary
    resolved = binary if os.path.isabs(binary) else shutil.which(binary, path=MINIMAL_PATH)
    if resolved is None or not Path(resolved).exists():
        return RunOutcome(False, binary_missing_message(binary))
    if not os.access(resolved, os.X_OK):
        return RunOutcome(
            False,
            f"Error: '{binary}' exists at {resolved} but is not executable. "
            f"Ask an administrator to fix its permissions.",
        )

    env = build_env(spec, workspace)
    # env 里可能指定了自己的 PATH（drawio / n8n 要把包装脚本目录放最前面）
    argv = [resolved, *spec.base_args, *args]

    try:
        proc = subprocess.run(
            argv,
            cwd=str(workspace),
            env=env,
            capture_output=True,
            text=True,
            timeout=spec.timeout_seconds,
            stdin=subprocess.DEVNULL,  # 想交互的 CLI 直接拿到 EOF，不会挂到超时
            shell=False,  # 模型给的参数永远不会变成 shell 语法
        )
    except subprocess.TimeoutExpired:
        return RunOutcome(
            False,
            f"Error: the command took longer than {spec.timeout_seconds} seconds and was killed. "
            f"Try a smaller input, or split the work into steps.",
        )
    except PermissionError:
        return RunOutcome(False, binary_missing_message(binary))
    except OSError as exc:
        return RunOutcome(False, f"Error: could not start '{binary}': {exc}")

    return shape_output(proc.returncode, proc.stdout or "", proc.stderr or "", spec.max_output_chars)


def shape_output(returncode: int, stdout: str, stderr: str, max_chars: int) -> RunOutcome:
    if returncode == 0:
        # 有些 CLI 把成功信息写 stderr，别丢
        text = stdout.strip() or stderr.strip() or "(no output)"
        return RunOutcome(True, truncate(text, max_chars))

    detail = summarize(stderr.strip() or stdout.strip() or "(no output)")
    return RunOutcome(False, truncate(f"Command failed (exit {returncode}):\n{detail}", max_chars))


def summarize(text: str) -> str:
    """摘要必须保留首尾。"""
    lines = text.splitlines()
    if len(lines) <= HEAD_LINES + TAIL_LINES + 1:
        return text
    omitted = len(lines) - HEAD_LINES - TAIL_LINES
    return "\n".join(
        [*lines[:HEAD_LINES], f"... [{omitted} lines omitted]", *lines[-TAIL_LINES:]]
    )


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = len(text) - max_chars
    return text[:max_chars] + f"\n... [truncated, {cut} more characters omitted]"
