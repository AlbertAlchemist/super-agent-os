#!/usr/bin/env python3
"""纯客户端探测，绕开整条链路——用来判断「是 server 的问题还是我们的问题」。

    python scripts/probe_mcp.py https://mcp.deepwiki.com/mcp --show-schema
    python scripts/probe_mcp.py <url> --call ask_question \
        --tool-args '{"repoName":"anthropics/anthropic-sdk-python","question":"..."}'
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.tools.mcp.client import (  # noqa: E402
    McpEndpoint,
    McpError,
    assert_public_host,
    render_tool_result,
)
from app.tools.mcp.schema import function_name, narrow_input_schema  # noqa: E402

BOLD, DIM, GREEN, RED, CYAN, OFF = "\033[1m", "\033[2m", "\033[32m", "\033[31m", "\033[36m", "\033[0m"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("--slug", default=None, help="用来算函数名的 server slug（默认从主机名推）")
    ap.add_argument("--token", default=None)
    ap.add_argument("--allow-private-hosts", action="store_true")
    ap.add_argument("--show-schema", action="store_true", help="打印收窄前后的 inputSchema")
    ap.add_argument("--call", default=None, help="真的调一次这个工具")
    ap.add_argument("--tool-args", default="{}")
    args = ap.parse_args()

    slug = args.slug or (args.url.split("//")[-1].split("/")[0].split(".")[0])

    try:
        assert_public_host(args.url, allow_private_hosts=args.allow_private_hosts)
        print(f"{GREEN}SSRF 检查通过{OFF} {DIM}（DNS 解析后的地址不在内网段）{OFF}")
    except McpError as exc:
        print(f"{RED}SSRF 检查拒绝：{exc}{OFF}")
        return 1

    endpoint = McpEndpoint(args.url, args.token, allow_private_hosts=args.allow_private_hosts)

    try:
        endpoint.initialize()
    except McpError as exc:
        print(f"{RED}initialize 失败：{exc}{OFF}")
        return 1

    print(f"\n{BOLD}握手{OFF}")
    print(f"  server         {endpoint.server_info.get('name')} {endpoint.server_info.get('version')}")
    print(f"  protocol       {endpoint.protocol_version}")
    print(f"  session        {endpoint._session_id or '（stateless，没有 mcp-session-id）'}")
    print(f"  capabilities   {', '.join(sorted(endpoint.capabilities)) or '（无）'}")
    if endpoint.instructions:
        first = endpoint.instructions.splitlines()[0]
        print(f"  instructions   {first[:100]}{'…' if len(endpoint.instructions) > 100 else ''}")

    try:
        tools = endpoint.list_tools()
    except McpError as exc:
        print(f"{RED}tools/list 失败：{exc}{OFF}")
        return 1

    print(f"\n{BOLD}工具 {len(tools)} 个 → 函数名映射{OFF}")
    for tool in tools:
        name = tool.get("name", "?")
        mapped = function_name(slug, name)
        print(f"  {CYAN}{mapped}{OFF} {DIM}← {name}{OFF}")
        desc = (tool.get("description") or "").strip().splitlines()
        if desc:
            print(f"      {DIM}{desc[0][:100]}{OFF}")
        if args.show_schema:
            print(f"      {DIM}原始 inputSchema:{OFF}")
            print(_indent(json.dumps(tool.get("inputSchema") or {}, ensure_ascii=False, indent=2)))
            print(f"      {DIM}收窄后（发给模型的）:{OFF}")
            print(_indent(json.dumps(narrow_input_schema(tool.get("inputSchema") or {}),
                                     ensure_ascii=False, indent=2)))

    if args.call:
        print(f"\n{BOLD}调用 {args.call}{OFF}")
        try:
            payload = json.loads(args.tool_args)
        except json.JSONDecodeError as exc:
            print(f"{RED}--tool-args 不是合法 JSON：{exc}{OFF}")
            return 1
        try:
            result = endpoint.call_tool(args.call, payload)
        except McpError as exc:
            print(f"{RED}调用失败：{exc}{OFF}")
            return 1
        text, is_error = render_tool_result(result, 4000)
        print(f"  isError={is_error}")
        print(_indent(text))

    return 0


def _indent(text: str) -> str:
    return "\n".join("      " + line for line in text.splitlines())


if __name__ == "__main__":
    sys.exit(main())
