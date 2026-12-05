#!/usr/bin/env python3
"""write → run → show → deliver 这条链路的机械验证（规格 11-acceptance.md A3/A4 的一部分）。

这里测的是**管道**：渲染真的跑了吗、图真的回灌了吗、交付黑名单真的拦了吗、
大图真的缩了吗。至于「模型会不会自己按顺序调这四个函数」，那是说明书的事，
必须用 scripts/drive_chat.py 跑真实一轮来验（spec/12-pitfalls.md 第 30 条）。

    python scripts/pipeline_test.py
"""
from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Attachment, Conversation, Message, Tool  # noqa: E402
from app.tools.registry import build_toolset  # noqa: E402

GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"
PASSED = FAILED = 0

CJK_FLOW = """flowchart TD
    A[用户下单] --> B{库存检查}
    B -->|有库存| C[发货]
    B -->|无库存| D[补货]
    C --> E[通知用户]
    D --> E
"""


@dataclass
class FakeCtx:
    conversation: Any
    db: Any
    settings: Any
    user: str = "local"
    message: Any = None
    enabled_tool_slugs: list = field(default_factory=lambda: ["mermaid"])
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
            print(f"       {DIM}{detail[:500]}{OFF}")


def text_of(result) -> str:
    if isinstance(result.content, str):
        return result.content
    return "\n".join(b.get("text", "") for b in result.content if b.get("type") == "text")


def main() -> int:
    settings = get_settings()
    db = SessionLocal()
    tool = db.scalar(select(Tool).where(Tool.slug == "mermaid"))
    if tool is None:
        print(f"{RED}mermaid 还没上架。先跑 register_tool.py --file app/tools/cli/specs/mermaid.json{OFF}")
        return 1

    toolset = build_toolset(tool)
    fns = {f.name.rsplit("_", 1)[-1]: f for f in toolset.functions}
    conv = Conversation(model=settings.model, enabled_tool_slugs=["mermaid"])
    db.add(conv)
    db.commit()
    ctx = FakeCtx(conversation=conv, db=db, settings=settings)

    print("\nwrite → run")
    r = fns["write"].execute(ctx, path="flow.mmd", content=CJK_FLOW)
    check("_write 写入 .mmd", not r.is_error, text_of(r))
    r = fns["write"].execute(ctx, path="flow.exe", content="x")
    check("_write 拒绝白名单外的扩展名", r.is_error, text_of(r))

    r = fns["run"].execute(ctx, args=["-i", "flow.mmd", "-o", "flow.png", "-s", "2", "-b", "white"])
    check("_run 渲染 PNG 成功", not r.is_error, text_of(r))

    r = fns["ls"].execute(ctx)
    check("_ls 看得到 flow.png", "flow.png" in text_of(r), text_of(r))
    check("_ls 不列出 .config/.cache 这些隐藏目录", ".config" not in text_of(r), text_of(r))

    # 缺 fonts-noto-cjk 时中日文全是方块，而方块是**同一个字形**：
    # 渲染两段不同的中文，如果像素完全一样，就是 tofu。
    fns["write"].execute(ctx, path="cjk1.mmd", content="flowchart TD\n    A[语言文字]\n")
    fns["write"].execute(ctx, path="cjk2.mmd", content="flowchart TD\n    A[国国国国]\n")
    fns["run"].execute(ctx, args=["-i", "cjk1.mmd", "-o", "cjk1.png", "-b", "white"])
    fns["run"].execute(ctx, args=["-i", "cjk2.mmd", "-o", "cjk2.png", "-b", "white"])
    from app.tools.cli.workspace import workspace_for as _ws

    ws = _ws("mermaid", conv.uuid)
    one, two = (ws / "cjk1.png"), (ws / "cjk2.png")
    if one.is_file() and two.is_file():
        check("中文标签不是方块（两段不同的中文渲染出不同的像素）",
              one.read_bytes() != two.read_bytes(),
              "两张图字节完全相同 → 字形是同一个方块，缺 fonts-noto-cjk")
    else:
        check("中文标签不是方块", False, "CJK 测试图没渲染出来")

    print("\n错误信息的可读性")
    fns["write"].execute(ctx, path="bad.mmd", content="flowchart TD\n    A[Unclosed --> B\n")
    r = fns["run"].execute(ctx, args=["-i", "bad.mmd", "-o", "bad.png"])
    out = text_of(r)
    check("语法错误时 _run 返回失败", r.is_error, out)
    # Node 系工具先打错误后打 40 行栈：只取尾就把这行丢了
    check("错误里能看到 `Parse error on line N`", "Parse error on line" in out, out)
    check("错误里能看到指向出错列的 ^ 标记", "^" in out, out)
    check("超长 stderr 做了首尾截断", "lines omitted" in out or len(out) < 2000, out[-300:])

    r = fns["write"].execute(ctx, path="nope.mmd", content="fishboneDiagram\n  a\n")
    r = fns["run"].execute(ctx, args=["-i", "nope.mmd", "-o", "nope.png"])
    check("编造的图种关键字会失败（fishboneDiagram 不存在）",
          r.is_error and "No diagram type detected" in text_of(r), text_of(r))

    print("\nshow：把图回灌给模型")
    r = fns["show"].execute(ctx, path="flow.png", expectation="一张有四个节点的下单流程图")
    blocks = r.content if isinstance(r.content, list) else []
    image_blocks = [b for b in blocks if b.get("type") == "image"]
    check("_show 的 tool_result 里带 image block", len(image_blocks) == 1, str(blocks)[:200])
    if image_blocks:
        check("image block 是 base64 png",
              image_blocks[0]["source"]["media_type"] == "image/png"
              and len(image_blocks[0]["source"]["data"]) > 1000)
    show_text = text_of(r)
    check("_show 的文本要求模型描述图的内容",
          "Describe what the image actually shows" in show_text, show_text)
    check("_show 把 expectation 原样带回去", "四个节点" in show_text, show_text)

    r_svg = fns["run"].execute(ctx, args=["-i", "flow.mmd", "-o", "flow.svg"])
    r = fns["show"].execute(ctx, path="flow.svg")
    check("_show 对 SVG 给出「渲染成 PNG 再看」而不是硬塞",
          r.is_error and "PNG" in text_of(r), text_of(r))

    print("\n大图收敛（长边 ≤2000px / ≤4MB）")
    # -w/-H 只是页面尺寸，真正决定像素的是 -s（实测 -w 3000 出来还是 1413px）
    r = fns["run"].execute(ctx, args=["-i", "flow.mmd", "-o", "big.png", "-s", "6"])
    if r.is_error:
        check("渲染 3000px 大图", False, text_of(r))
    else:
        from PIL import Image

        from app.tools.cli.workspace import workspace_for

        big = workspace_for("mermaid", conv.uuid) / "big.png"
        with Image.open(big) as img:
            original_edge = max(img.size)
        check(f"生成的原图长边 > 2000px（实际 {original_edge}）", original_edge > 2000)
        r = fns["show"].execute(ctx, path="big.png")
        blocks = r.content if isinstance(r.content, list) else []
        data = next((b for b in blocks if b.get("type") == "image"), None)
        if data:
            import base64
            import io

            from PIL import Image as PILImage

            raw = base64.b64decode(data["source"]["data"])
            with PILImage.open(io.BytesIO(raw)) as shown:
                check(f"回灌的图被缩到 ≤2000px（实际 {max(shown.size)}）", max(shown.size) <= 2000)
            check("回灌的图 ≤4MB", len(raw) <= 4 * 1024 * 1024, f"{len(raw)} bytes")
            check("文本里告诉了模型原图尺寸与已缩小",
                  "The original is" in text_of(r), text_of(r))

    print("\ndeliver")
    r = fns["deliver"].execute(ctx, path="flow.mmd")
    check("_deliver 拒绝黑名单里的 .mmd", r.is_error, text_of(r))
    r = fns["deliver"].execute(ctx, path="missing.png")
    check("_deliver 不存在的文件给出可读提示", r.is_error, text_of(r))

    r = fns["deliver"].execute(ctx, path="flow.png", desired_name="下单流程.png")
    check("_deliver PNG 立刻返回短文本", not r.is_error and "Success." in text_of(r), text_of(r))
    check("_deliver 的副作用放在 callback 里（不在工具内同步建消息）", r.callback is not None)
    if r.callback:
        r.callback()
    msg = db.scalars(
        select(Message).where(Message.conversation_id == conv.id, Message.created_by_tool.is_(True))
    ).all()
    check("callback 建出了 created_by_tool 的附件消息", len(msg) >= 1)
    atts = db.scalars(select(Attachment).where(Attachment.source == "tool")).all()
    mine = [a for a in atts if a.filename == "下单流程.png"]
    check("附件落盘且文件名正确", bool(mine) and Path(mine[0].path).is_file())
    if mine:
        check("mimetype 正确（image/png）", mine[0].mimetype == "image/png", mine[0].mimetype)
    check("交付之后沙箱里的原文件还在（还能继续改）",
          (get_settings().workspace_root / "mermaid" / conv.uuid / "flow.png").is_file())
    check("SSE 推了 attachments 事件",
          any(e["type"] == "attachments" for e in ctx.pending_events), str(ctx.pending_events)[:200])

    r = fns["deliver"].execute(ctx, path="flow.svg")
    if r.callback:
        r.callback()
    svg_att = db.scalars(select(Attachment).where(Attachment.filename == "flow.svg")).all()
    check("SVG 交付的 mimetype 走 spec 覆盖表（image/svg+xml）",
          bool(svg_att) and svg_att[0].mimetype == "image/svg+xml",
          svg_att[0].mimetype if svg_att else "no attachment")

    db.close()
    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
