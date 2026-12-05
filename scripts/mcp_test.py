#!/usr/bin/env python3
"""MCP 客户端的验证（规格 11-acceptance.md A6）。

包含那个真 bug 的回归用例：SSE 必须按**字节**切行。
fixture 里刻意放了 `態` 和 `✅`——它们的 UTF-8 编码里含字节 0x85，
按 str.splitlines() 切行会把一行 data: 撕成好几段。

    python scripts/mcp_test.py            # 含真实网络
    python scripts/mcp_test.py --offline  # 只跑不联网的部分
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.tools.mcp.client import (  # noqa: E402
    McpEndpoint,
    McpError,
    McpSsrfError,
    assert_public_host,
    iter_sse_data,
    parse_response_body,
    render_tool_result,
)
from app.tools.mcp.schema import function_name, narrow_input_schema, narrow_schema  # noqa: E402

GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"
PASSED = FAILED = 0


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


def test_sse_bytes() -> None:
    print("\nSSE 按字节切行（U+0085 回归用例）")
    # 中日文里大量存在的字符：態 = E6 85 8B，✅ = E2 9C 85，都含 0x85
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": "状態は ✅ 正常です。態態態 " + "長" * 500}]},
    }
    raw = b"event: message\ndata: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"

    frames = list(iter_sse_data(raw))
    check("含 0x85 字节的一行 data: 没有被切碎（1 帧）", len(frames) == 1, f"切出了 {len(frames)} 帧")

    message = parse_response_body(raw, "text/event-stream", 1)
    ok = message is not None and message.get("id") == 1
    check("能解析出 JSON-RPC 响应", ok, str(message)[:200])
    if ok:
        text, _ = render_tool_result(message["result"], 10000)
        check("中日文内容原样返回（態 / ✅ 都在）", "態" in text and "✅" in text, text[:120])

    # 对照：str.splitlines() 确实会撕碎（说明这个坑是真的，不是想象的）
    decoded = raw.decode("utf-8")
    naive_lines = decoded.splitlines()
    byte_lines = raw.split(b"\n")
    check("对照：str.splitlines() 切出的行数确实比按字节切多",
          len(naive_lines) > len([b for b in byte_lines if b]),
          f"splitlines={len(naive_lines)} bytes={len([b for b in byte_lines if b])}")

    # 多帧、注释行、CRLF
    multi = (
        b": ping\r\n"
        b'data: {"jsonrpc":"2.0","id":7,"result":{"a":1}}\r\n'
        b"\r\n"
        b'data: {"jsonrpc":"2.0","id":8,"result":{"b":2}}\n\n'
    )
    check("跳过注释行、认 CRLF、按 id 取对应的那条",
          (parse_response_body(multi, "text/event-stream", 8) or {}).get("result") == {"b": 2})
    check("普通 JSON body 也能吃",
          (parse_response_body(b'{"jsonrpc":"2.0","id":1,"result":{"x":1}}', "application/json", 1)
           or {}).get("result") == {"x": 1})
    check("空 body 返回 None（notifications/initialized 的 202）",
          parse_response_body(b"", "application/json", 1) is None)


def test_ssrf() -> None:
    print("\nSSRF 防护（先解析再判断）")
    for url, label in [
        ("http://169.254.169.254/latest/meta-data/", "link-local 的元数据地址"),
        ("http://127.0.0.1:8080/mcp", "环回地址"),
        ("http://localhost:8080/mcp", "localhost"),
        ("http://10.0.0.5/mcp", "私网 10/8"),
        ("http://192.168.1.10/mcp", "私网 192.168/16"),
    ]:
        try:
            assert_public_host(url)
            check(f"{label} 被拒", False, f"{url} 竟然通过了")
        except McpSsrfError:
            check(f"{label} 被拒", True)
        except McpError as exc:
            check(f"{label} 被拒（解析失败也算拦住）", True, str(exc))

    try:
        assert_public_host("http://127.0.0.1:8080/mcp", allow_private_hosts=True)
        check("显式打开 allow_private_hosts 后放行", True)
    except McpError as exc:
        check("显式打开 allow_private_hosts 后放行", False, str(exc))

    try:
        assert_public_host("ftp://example.com/mcp")
        check("非 http(s) 的 scheme 被拒", False)
    except McpSsrfError:
        check("非 http(s) 的 scheme 被拒", True)


def test_schema() -> None:
    print("\nschema 收窄（一个 schema 被拒会让整轮所有工具一起失败）")
    src = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "additionalProperties": False,
        "x-fastmcp-wrap-result": True,
        "properties": {
            "repoName": {
                "anyOf": [{"type": "string"}, {"items": {"type": "string"}, "type": "array"}],
                "description": "owner/repo",
            },
            "ref": {"$ref": "#/definitions/Thing", "description": "a thing"},
            "nested": {"type": "object", "properties": {"deep": {"type": "integer"}}},
            "choice": {"type": "string", "enum": ["a", "b"], "default": "a"},
            "nullable": {"type": ["string", "null"]},
        },
        "required": ["repoName", "missing_prop"],
    }
    out = narrow_input_schema(src)
    keys = set()

    def walk(node):
        # 只收集 schema 的键；properties 下面的属性**名**是数据，不是 schema 键
        if isinstance(node, dict):
            keys.update(node.keys())
            for key, value in node.items():
                if key == "properties" and isinstance(value, dict):
                    for sub in value.values():
                        walk(sub)
                else:
                    walk(value)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(out)
    allowed = {"type", "description", "properties", "items", "required", "enum", "default"}
    check("只剩白名单里的键（$schema / additionalProperties / x- 都没了）",
          keys <= allowed, str(sorted(keys - allowed)))
    check("anyOf 取第一个非 null 分支并保住 description",
          out["properties"]["repoName"]["type"] == "string"
          and "owner/repo" in out["properties"]["repoName"]["description"])
    check("$ref 降级成 string 并保住 description",
          out["properties"]["ref"] == {"type": "string", "description": "a thing"},
          str(out["properties"]["ref"]))
    check("type 是 [\"string\",\"null\"] 时取非 null",
          out["properties"]["nullable"]["type"] == "string")
    check("enum / default 保留", out["properties"]["choice"].get("enum") == ["a", "b"])
    check("required 里不存在的属性被剔掉", out["required"] == ["repoName"], str(out.get("required")))

    deep: dict = {"type": "string"}
    for _ in range(15):
        deep = {"type": "object", "properties": {"x": deep}}
    narrowed = narrow_schema(deep)
    depth = 0
    node = narrowed
    while isinstance(node, dict) and "properties" in node and "x" in node["properties"]:
        depth += 1
        node = node["properties"]["x"]
    check(f"递归深度被截到 8（实测 {depth}）", depth <= 8)

    print("\n函数名命名空间化")
    check("两台 server 的同名工具不会撞",
          function_name("exa", "search") != function_name("internal", "search"))
    check("格式是 mcp_<slug>_<tool>", function_name("exa", "search") == "mcp_exa_search")
    long_name = function_name("very-long-server-slug-here", "a_really_long_tool_name_" + "x" * 60)
    check(f"超长名截断到 64 并带 hash（{len(long_name)} 字符）", len(long_name) == 64, long_name)
    other = function_name("very-long-server-slug-here", "a_really_long_tool_name_" + "y" * 60)
    check("截断之后仍然可区分（hash 不同）", long_name != other, f"{long_name} vs {other}")
    check("非法字符被归一化", function_name("My Server!", "Tool-Name.v2") == "mcp_my_server_tool_name_v2",
          function_name("My Server!", "Tool-Name.v2"))


def test_live() -> None:
    print("\n真实 server（deepwiki：stateless / 2025-06-18）")
    ep = McpEndpoint("https://mcp.deepwiki.com/mcp")
    try:
        ep.initialize()
    except McpError as exc:
        check("initialize 成功", False, str(exc))
        return
    check(f"initialize 成功（{ep.server_info.get('name')} {ep.server_info.get('version')}）", True)
    check("拿到了 server 的 instructions（会接到 extra_instructions）", bool(ep.instructions))
    tools = ep.list_tools()
    check(f"tools/list 拿到 {len(tools)} 个工具", len(tools) >= 1)
    check("每个工具的 inputSchema 都能收窄成 object",
          all(narrow_input_schema(t.get("inputSchema") or {})["type"] == "object" for t in tools))

    print("\n真实 server（gitmcp：有会话 / 2025-03-26）")
    ep2 = McpEndpoint("https://gitmcp.io/docs")
    try:
        ep2.initialize()
        check(f"initialize 成功，协议 {ep2.protocol_version}", True)
        check("拿到并带上了 mcp-session-id", bool(ep2._session_id), str(ep2._session_id))
        check("协议版本和另一台不同，客户端不硬性要求某个版本",
              ep2.protocol_version != ep.protocol_version,
              f"{ep2.protocol_version} vs {ep.protocol_version}")
        tools2 = ep2.list_tools()
        check(f"tools/list 拿到 {len(tools2)} 个工具", len(tools2) >= 1)
    except McpError as exc:
        check("gitmcp 可达", False, str(exc))

    print("\n中文查询（这是 SSE 字节切行那个 bug 的真实触发场景）")
    try:
        result = ep.call_tool(
            "ask_question",
            {"repoName": "anthropics/anthropic-sdk-python", "question": "这个库的流式响应怎么用？请用中文回答。"},
        )
        text, is_error = render_tool_result(result, 12000)
        check("中文查询返回成功", not is_error and len(text) > 50, text[:200])
        has_cjk = any("一" <= ch <= "鿿" for ch in text)
        check("返回内容里有中文且没被撕碎", has_cjk, text[:200])
        print(f"       {DIM}{text[:180].replace(chr(10), ' ')}…{OFF}")
    except McpError as exc:
        check("中文查询返回成功", False, str(exc))

    print("\nserver 挂掉时的降级")
    dead = McpEndpoint("https://mcp-server-that-does-not-exist-xyz123.example.com/mcp")
    try:
        dead.initialize()
        check("连不上的 server 抛的是可读的 McpError", False, "居然连上了")
    except McpError as exc:
        check("连不上的 server 抛的是可读的 McpError", True, str(exc)[:120])


def main() -> int:
    offline = "--offline" in sys.argv
    test_sse_bytes()
    test_ssrf()
    test_schema()
    if not offline:
        test_live()
    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
