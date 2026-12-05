#!/usr/bin/env python3
"""上架一个工具（规格 04-cli-adapter.md §上架 / 06-mcp-client.md §注册）。

    python scripts/register_tool.py --file app/tools/cli/specs/mermaid.json   # 幂等
    python scripts/register_tool.py --list
    python scripts/register_tool.py --slug mermaid --disable
    python scripts/register_tool.py --mcp --slug exa --name "Exa Web Search" \
        --url https://mcp.exa.ai/mcp

行为：
 1. 解析并校验 spec（坏 spec 在这里挡下，不要等到对话时才炸）。
 2. upsert tool 行。
 3. **当场 build 一次 toolset**，打印生成了哪几个函数。
 4. 提醒 binary 必须装在镜像里。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.db import session_scope  # noqa: E402
from app.models import Tool  # noqa: E402
from app.tools.cli.spec import SpecError, parse_spec  # noqa: E402
from app.tools.registry import build_toolset, clear_cache  # noqa: E402

GREEN, RED, YELLOW, DIM, OFF = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"


def cmd_list() -> int:
    with session_scope() as db:
        rows = list(db.scalars(select(Tool).order_by(Tool.kind, Tool.slug)))
        if not rows:
            print("还没有上架任何工具。")
            return 0
        print(f"{'slug':<16} {'kind':<9} {'启用':<5} 名称")
        for tool in rows:
            flag = f"{GREEN}是{OFF}" if tool.is_enabled else f"{DIM}否{OFF}"
            print(f"{tool.slug:<16} {tool.kind:<9} {flag:<5} {tool.name}")
    return 0


def cmd_toggle(slug: str, enabled: bool) -> int:
    with session_scope() as db:
        tool = db.scalar(select(Tool).where(Tool.slug == slug))
        if tool is None:
            print(f"{RED}没有 slug 为 '{slug}' 的工具。{OFF}", file=sys.stderr)
            return 1
        tool.is_enabled = enabled
    clear_cache()
    print(f"{slug} 已{'启用' if enabled else '停用'}。")
    return 0


def cmd_register_cli(path: Path) -> int:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"{RED}{path} 不是合法 JSON：{exc}{OFF}", file=sys.stderr)
        return 1

    try:
        spec = parse_spec(data)
    except SpecError as exc:
        print(f"{RED}spec 校验不通过：{exc}{OFF}", file=sys.stderr)
        return 1

    with session_scope() as db:
        tool = db.scalar(select(Tool).where(Tool.slug == spec.slug))
        action = "更新"
        if tool is None:
            tool = Tool(slug=spec.slug, kind="cli")
            db.add(tool)
            action = "新建"
        tool.kind = "cli"
        tool.name = spec.name
        tool.spec = data
        tool.is_enabled = True
        db.flush()
        clear_cache()
        toolset = build_toolset(tool)
        names = [f.name for f in toolset.functions]

    print(f"{GREEN}{action}{OFF} 工具 {spec.slug}（{spec.name}）")
    if not names:
        print(f"{RED}警告：这个 spec 能解析，但一个函数都没生成。{OFF}", file=sys.stderr)
        return 1
    print(f"生成了 {len(names)} 个函数：")
    for name in names:
        print(f"  - {name}")

    found = shutil.which(spec.binary) if not spec.binary.startswith("/") else (
        spec.binary if Path(spec.binary).exists() else None
    )
    if found:
        print(f"{DIM}binary: {found}{OFF}")
    else:
        print(
            f"{YELLOW}提醒：binary '{spec.binary}' 在当前环境里找不到。"
            f"它必须装在后端容器的镜像里，否则模型调用时会拿到「未安装」。{OFF}"
        )
    return 0


def cmd_register_mcp(args: argparse.Namespace) -> int:
    if not args.slug or not args.url:
        print(f"{RED}--mcp 需要 --slug 和 --url。{OFF}", file=sys.stderr)
        return 1
    spec = {
        "url": args.url,
        "token": args.token or None,
        "allowed_tools": args.allow_tool or [],
        "allow_private_hosts": bool(args.allow_private_hosts),
    }
    with session_scope() as db:
        tool = db.scalar(select(Tool).where(Tool.slug == args.slug))
        action = "更新"
        if tool is None:
            tool = Tool(slug=args.slug, kind="mcp")
            db.add(tool)
            action = "新建"
        tool.kind = "mcp"
        tool.name = args.name or args.slug
        tool.spec = spec
        tool.is_enabled = True
        db.flush()
        clear_cache()
        toolset = build_toolset(tool)
        names = [f.name for f in toolset.functions]

    print(f"{GREEN}{action}{OFF} MCP 工具 {args.slug} -> {args.url}")
    if names:
        print(f"发现 {len(names)} 个函数：")
        for name in names:
            print(f"  - {name}")
    else:
        print(f"{YELLOW}暂时没发现工具。用 scripts/probe_mcp.py 单独探一下这台 server。{OFF}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--file", type=Path, help="CLI 工具的 spec JSON")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--slug")
    ap.add_argument("--enable", action="store_true")
    ap.add_argument("--disable", action="store_true")
    ap.add_argument("--mcp", action="store_true")
    ap.add_argument("--name")
    ap.add_argument("--url")
    ap.add_argument("--token")
    ap.add_argument("--allow-tool", action="append")
    ap.add_argument("--allow-private-hosts", action="store_true")
    args = ap.parse_args()

    if args.list:
        return cmd_list()
    if args.disable or args.enable:
        if not args.slug:
            print(f"{RED}--enable/--disable 需要 --slug。{OFF}", file=sys.stderr)
            return 1
        return cmd_toggle(args.slug, enabled=bool(args.enable))
    if args.mcp:
        return cmd_register_mcp(args)
    if args.file:
        if not args.file.is_file():
            print(f"{RED}找不到文件 {args.file}{OFF}", file=sys.stderr)
            return 1
        return cmd_register_cli(args.file)

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
