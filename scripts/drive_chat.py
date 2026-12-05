#!/usr/bin/env python3
"""从命令行发起一轮**真实**对话，并把这一轮的所有工具调用和参数打出来。

规格 11-acceptance.md §常备的测试方式 / 12-pitfalls.md 第 30 条：
不要用「手工构造 ctx 直接调 execute」代替端到端验证——那样测不出说明书写得好不好，
而说明书才是这个系统的主要工作量。

    python scripts/drive_chat.py --tools mermaid "用 Mermaid 画一张流程图……"
    python scripts/drive_chat.py --tools slides,drawio --conversation <uuid> "继续"
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import requests

DEFAULT_URL = os.environ.get("AGENTOS_URL", "http://localhost:8080")

DIM = "\033[2m"
BOLD = "\033[1m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
OFF = "\033[0m"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text", help="发给模型的话")
    ap.add_argument("--tools", default="", help="勾选的工具 slug，逗号分隔")
    ap.add_argument("--conversation", default=None, help="继续某个已有会话的 uuid")
    ap.add_argument("--model", default=None)
    ap.add_argument("--secondary-model", default=None)
    ap.add_argument("--no-autonomous", action="store_true",
                    help="关掉自主选择：只能用 --tools 点名的工具")
    ap.add_argument("--no-critic", action="store_true", help="关掉结果审查")
    ap.add_argument("--attachment", action="append", default=[], help="先上传这个本地文件再发消息")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--raw", action="store_true", help="打印原始 SSE 事件")
    args = ap.parse_args()

    tools = [t.strip() for t in args.tools.split(",") if t.strip()]
    attachment_uuids = []
    for path in args.attachment:
        with open(path, "rb") as fh:
            resp = requests.post(f"{args.url}/api/attachments", files={"file": (os.path.basename(path), fh)}, timeout=120)
        resp.raise_for_status()
        att = resp.json()
        attachment_uuids.append(att["uuid"])
        print(f"{DIM}上传 {att['filename']} ({att['mimetype']}, {att['size']} bytes) uuid={att['uuid']}{OFF}")

    payload = {
        "conversation_uuid": args.conversation,
        "text": args.text,
        "enabled_tools": tools,
        "attachment_uuids": attachment_uuids,
        "autonomous": not args.no_autonomous,
        "critic_enabled": not args.no_critic,
    }
    if args.model:
        payload["model"] = args.model
    if args.secondary_model:
        payload["secondary_model"] = args.secondary_model

    print(f"{BOLD}> {args.text}{OFF}")
    mode = "自主选择" if not args.no_autonomous else "只用指定的"
    if args.no_autonomous and len(tools) == 1:
        mode = f"锁定 {tools[0]}"
    print(f"{DIM}工具: {tools or '（不点名）'} · {mode}"
          f"{' · 无审查' if args.no_critic else ' · 有审查'}{OFF}\n")

    started = time.time()
    calls: list[tuple[str, dict, bool]] = []
    cumulative_input = 0
    total_output = 0
    rounds = 0
    conversation_uuid = args.conversation
    failed = False
    in_text = False

    with requests.post(
        f"{args.url}/api/chat",
        json=payload,
        stream=True,
        timeout=(10, 1200),
        headers={"accept": "text/event-stream"},
    ) as resp:
        resp.raise_for_status()
        for event in iter_sse(resp):
            if args.raw:
                print(f"{DIM}{json.dumps(event, ensure_ascii=False)}{OFF}")
            etype = event.get("type")
            if etype == "conversation":
                conversation_uuid = event["uuid"]
            elif etype == "text":
                sys.stdout.write(event["delta"])
                sys.stdout.flush()
                in_text = True
            elif etype == "tool_start":
                if in_text:
                    print()
                    in_text = False
                argstr = json.dumps(event.get("args", {}), ensure_ascii=False)
                if len(argstr) > 400:
                    argstr = argstr[:400] + f"… (+{len(argstr) - 400})"
                print(f"{CYAN}→ {event['name']}{OFF} {DIM}{argstr}{OFF}")
                calls.append((event["name"], event.get("args", {}), True))
            elif etype == "tool_result":
                ok = event.get("ok", True)
                if calls:
                    calls[-1] = (calls[-1][0], calls[-1][1], ok)
                head = f"{GREEN}✓{OFF}" if ok else f"{RED}✕{OFF}"
                body = (event.get("content") or "").strip().splitlines()
                preview = body[0][:200] if body else ""
                if len(body) > 1:
                    preview += f" {DIM}(+{len(body) - 1} 行){OFF}"
                print(f"  {head} {preview}")
            elif etype == "message_saved" and event.get("role") == "assistant":
                rounds += 1
                cumulative_input += event.get("input_tokens", 0)
                total_output += event.get("output_tokens", 0)
            elif etype == "attachments":
                for att in event.get("attachments", []):
                    print(f"{GREEN}📎 交付{OFF} {att['filename']} {DIM}{att['mimetype']} {att['size']} bytes{OFF}")
            elif etype == "critic_verdict":
                mark = f"{GREEN}✓ 审查通过{OFF}" if event.get("ok") else f"{YELLOW}! 审查要求修改{OFF}"
                print(f"\n{mark} {DIM}({event.get('model')}){OFF} {event.get('summary','')}")
                for issue in event.get("issues") or []:
                    print(f"    - {issue}")
            elif etype == "notice":
                print(f"\n{YELLOW}! {event['message']}{OFF}")
            elif etype == "error":
                failed = True
                print(f"\n{RED}错误: {event['message']}{OFF}")

    elapsed = time.time() - started
    print(f"\n\n{DIM}{'─' * 60}{OFF}")
    print(f"会话 {conversation_uuid}")
    print(f"模型调用 {rounds} 次 · 工具调用 {len(calls)} 次 · {elapsed:.1f}s")
    # 累积上下文才接近真实计费量（spec/12-pitfalls.md 第 32 条）
    print(f"累积输入 token {cumulative_input} · 输出 token {total_output}")
    if calls:
        print("工具调用序列:")
        for name, _args, ok in calls:
            print(f"  {'✓' if ok else '✕'} {name}")
    return 1 if failed else 0


def iter_sse(resp):
    """按字节切行再解码。requests 的 iter_lines 会把 U+0085 当换行——
    这个坑在 spec/06-mcp-client.md 里写得很清楚，这里也一样适用。"""
    buffer = b""
    for chunk in resp.iter_content(chunk_size=None, decode_unicode=False):
        if not chunk:
            continue
        buffer += chunk
        while b"\n\n" in buffer:
            frame, buffer = buffer.split(b"\n\n", 1)
            data_lines = [
                line[5:].strip()
                for line in frame.split(b"\n")
                if line.startswith(b"data:")
            ]
            if not data_lines:
                continue
            try:
                yield json.loads(b"\n".join(data_lines).decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue


if __name__ == "__main__":
    sys.exit(main())
