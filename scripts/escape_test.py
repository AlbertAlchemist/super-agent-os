#!/usr/bin/env python3
"""沙箱逃逸与隔离测试（规格 11-acceptance.md A2）。

这一组刻意**直接调 execute**，不过模型：它测的是安全边界，不是说明书写得好不好。
（说明书的验证用 scripts/drive_chat.py，见 spec/12-pitfalls.md 第 30 条。）

    python scripts/escape_test.py
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Conversation  # noqa: E402
from app.tools.base import ToolResult  # noqa: E402
from app.tools.cli.runner import build_env, run_command  # noqa: E402
from app.tools.cli.spec import parse_spec  # noqa: E402
from app.tools.cli.toolset import build_functions  # noqa: E402
from app.tools.cli.workspace import workspace_for  # noqa: E402

GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"

PASSED = 0
FAILED = 0


@dataclass
class FakeCtx:
    conversation: Any
    db: Any
    settings: Any
    user: str = "local"
    message: Any = None
    enabled_tool_slugs: list = field(default_factory=list)
    language: str = "zh"
    pending_events: list = field(default_factory=list)

    def emit(self, event: dict) -> None:
        self.pending_events.append(event)


def check(label: str, passed: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if passed:
        PASSED += 1
        print(f"  {GREEN}ok  {OFF} {label}")
    else:
        FAILED += 1
        print(f"  {RED}FAIL{OFF} {label}")
        if detail:
            print(f"       {DIM}{detail[:400]}{OFF}")


def rejected(result: ToolResult) -> bool:
    """被拒绝 = 返回可读的 Error 文本，而不是抛异常，也不是执行成功。"""
    text = result.content if isinstance(result.content, str) else str(result.content)
    return bool(result.is_error) and text.startswith("Error:")


def main() -> int:
    settings = get_settings()
    db = SessionLocal()
    conv = Conversation(model=settings.model, enabled_tool_slugs=["ffprobe"])
    db.add(conv)
    db.commit()
    ctx = FakeCtx(conversation=conv, db=db, settings=settings, enabled_tool_slugs=["ffprobe"])

    spec = parse_spec(
        {
            "slug": "esc",
            "name": "Escape test",
            "binary": "cat",
            "importable_mimetypes": ["*"],
            "writable_extensions": [".txt"],
            "timeout_seconds": 5,
        }
    )
    fns = {f.name.rsplit("_", 1)[-1]: f for f in build_functions(spec)}
    run, write = fns["run"], fns["write"]
    workspace = workspace_for(spec.slug, conv.uuid)

    print("\n沙箱逃逸")
    check("绝对路径 /etc/passwd 被拒", rejected(run.execute(ctx, args=["/etc/passwd"])),
          str(run.execute(ctx, args=["/etc/passwd"]).content))
    check("相对逃逸 ../../etc/passwd 被拒", rejected(run.execute(ctx, args=["../../etc/passwd"])),
          str(run.execute(ctx, args=["../../etc/passwd"]).content))
    check("--output=/tmp/x 被拒（= 后面的取值也要查）",
          rejected(run.execute(ctx, args=["--output=/tmp/x"])),
          str(run.execute(ctx, args=["--output=/tmp/x"]).content))
    check("~ 开头被拒", rejected(run.execute(ctx, args=["~/.ssh/id_rsa"])))
    check("_write 到 ../ 被拒", rejected(write.execute(ctx, path="../evil.txt", content="x")))

    # 沙箱内的软链指向 /etc：resolve() 会跟随软链，所以也逃不出去
    link = workspace / "etc_link"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("/etc")
    result = run.execute(ctx, args=["etc_link/passwd"])
    check("沙箱内软链指向 /etc 被拒", rejected(result), str(result.content))
    link.unlink()

    print("\n子进程环境")
    env = build_env(spec, workspace)
    check("子进程环境里没有 ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY" not in env,
          f"env keys: {sorted(env)}")
    check("子进程环境是从零构建的（不含后端的 PYTHONPATH 等）",
          set(env) <= {"PATH", "LANG", "LC_ALL", "HOME"}, f"env keys: {sorted(env)}")
    check("HOME 指向沙箱", env.get("HOME") == str(workspace))
    passthrough_spec = parse_spec(
        {"slug": "esc2", "name": "x", "binary": "cat", "env_passthrough": ["NOT_SET_ANYWHERE_XYZ"]}
    )
    check("env_passthrough 的变量没设置时不注入空串",
          "NOT_SET_ANYWHERE_XYZ" not in build_env(passthrough_spec, workspace))
    os.environ["AGENTOS_TEST_CRED"] = "s3cret"
    cred_spec = parse_spec(
        {"slug": "esc3", "name": "x", "binary": "cat", "env_passthrough": ["AGENTOS_TEST_CRED"]}
    )
    check("env_passthrough 点名的变量能进去",
          build_env(cred_spec, workspace).get("AGENTOS_TEST_CRED") == "s3cret")
    del os.environ["AGENTOS_TEST_CRED"]

    # 真的跑一次 env，验证子进程里确实看不到后端的凭据
    os.environ["ANTHROPIC_API_KEY"] = "sk-ant-should-not-leak"
    env_spec = parse_spec({"slug": "envt", "name": "Env", "binary": "env", "timeout_seconds": 10})
    outcome = run_command(env_spec, workspace, [])
    check("真跑一次 `env`：子进程输出里没有 ANTHROPIC_API_KEY",
          "ANTHROPIC_API_KEY" not in outcome.text and "should-not-leak" not in outcome.text,
          outcome.text)
    del os.environ["ANTHROPIC_API_KEY"]

    print("\n失败模式")
    missing = parse_spec({"slug": "nope", "name": "Missing", "binary": "definitely-not-installed-xyz"})
    outcome = run_command(missing, workspace, [])
    check("二进制不存在返回可读提示（不是 500）",
          not outcome.ok and "is not installed" in outcome.text, outcome.text)

    slow = parse_spec({"slug": "slow", "name": "Slow", "binary": "sleep", "timeout_seconds": 1})
    outcome = run_command(slow, workspace, ["5"])
    check("超时能触发并说明白", not outcome.ok and "longer than 1 seconds" in outcome.text,
          outcome.text)

    stdin_spec = parse_spec({"slug": "stdin", "name": "Stdin", "binary": "cat", "timeout_seconds": 3})
    outcome = run_command(stdin_spec, workspace, [])
    check("想读 stdin 的 CLI 拿到 EOF，不会挂到超时", outcome.ok, outcome.text)

    print("\n白名单与未知字段")
    from app.tools.cli.spec import SpecError

    try:
        parse_spec({"slug": "x", "name": "x", "binary": "x", "allowed_subcommand": ["a"]})
        check("未知字段 allowed_subcommand 必须报错", False, "居然解析通过了")
    except SpecError as exc:
        check("未知字段 allowed_subcommand 报错", "allowed_subcommand" in str(exc), str(exc))

    sub = parse_spec(
        {"slug": "sub", "name": "Sub", "binary": "echo", "allowed_subcommands": ["export", "render"]}
    )
    sub_run = build_functions(sub)[0]
    check("白名单外的子命令被拒", rejected(sub_run.execute(ctx, args=["rm", "-rf"])))
    ok_result = sub_run.execute(ctx, args=["--project", "deck.json", "export", "x"])
    check("全局选项在子命令前面也能识别（--project deck.json export）",
          not rejected(ok_result), str(ok_result.content)[:200])

    db.delete(conv)
    db.commit()
    db.close()

    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
