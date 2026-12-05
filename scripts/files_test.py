#!/usr/bin/env python3
"""文件管理与全局搜索的验证。

    python scripts/files_test.py
"""
from __future__ import annotations

import io
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.files import service  # noqa: E402
from app.models import Conversation, Tool  # noqa: E402
from app.tools.registry import build_toolset  # noqa: E402

GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"
PASSED = FAILED = 0


@dataclass
class FakeCtx:
    conversation: Any
    db: Any
    settings: Any
    user: str = "local"
    message: Any = None
    enabled_tool_slugs: list = field(default_factory=lambda: ["files", "mermaid"])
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


def main() -> int:
    settings = get_settings()
    library = service.get_root("library").path
    stamp = str(int(time.time()))
    folder = f"selfcheck-{stamp}"

    print("\n路径安全")
    for bad in ["../../etc/passwd", "/etc/passwd", "~/.ssh/id_rsa", "a/../../../etc/passwd"]:
        try:
            service.resolve("library", bad)
            check(f"拒绝 {bad}", False, "竟然解析通过了")
        except service.FileError:
            check(f"拒绝 {bad}", True)
    try:
        service.resolve("nosuchroot", "x")
        check("拒绝不存在的存储区", False)
    except service.FileError:
        check("拒绝不存在的存储区", True)

    # 沙箱里种一个指向 /etc 的软链，从文件管理这边也要穿不出去
    link = library / f"link-{stamp}"
    link.symlink_to("/etc")
    try:
        service.resolve("library", f"link-{stamp}/passwd")
        check("跟随软链后落在库外要被拒", False, "读到了 /etc/passwd")
    except service.FileError:
        check("跟随软链后落在库外要被拒", True)
    finally:
        link.unlink()

    print("\n权限")
    check("共享库可写", service.get_root("library").writable)
    check("附件只读（不可上传）", not service.get_root("attachments").writable)
    check("工具沙箱只读且不可删", not service.get_root("workspaces").writable
          and not service.get_root("workspaces").deletable)
    for root in ("attachments", "workspaces"):
        try:
            service.save_upload(root, "", "x.txt", io.BytesIO(b"x"))
            check(f"往 {root} 上传被拒", False, "竟然写进去了")
        except service.FileError:
            check(f"往 {root} 上传被拒", True)

    print("\n上传 → 立刻可搜（这就是「即时访问」）")
    entry = service.make_directory("library", "", folder)
    check("建目录", entry.is_dir and entry.name == folder)
    unique = f"quarterly-{stamp}-report.csv"
    saved = service.save_upload("library", folder, unique, io.BytesIO("城市,额\n东京,1\n".encode()))
    check("上传文件", saved.size > 0)
    hits = service.search(unique)
    check("上传后立刻能搜到（索引已失效重建）", len(hits) == 1 and hits[0].name == unique,
          str([h.rel for h in hits]))

    print("\n搜索语法")
    cases = [
        (f"quarterly {stamp}", True, "多个词是 AND"),
        (f"{stamp} nonexistentterm", False, "AND 里有一个不匹配就不该命中"),
        (f"quarterly-{stamp}-*.csv", True, "通配 *"),
        (f"ext:csv {stamp}", True, "ext: 过滤"),
        (f"ext:png {stamp}", False, "ext: 过滤能排除"),
        (f"in:library {stamp}", True, "in: 限定存储区"),
        (f"in:attachments {stamp}", False, "in: 限定到别的区就搜不到"),
        (f"QUARTERLY-{stamp}", True, "大小写不敏感"),
        (f"{folder}", True, "目录名也能搜到"),
    ]
    for query, expected, label in cases:
        found = [h for h in service.search(query, limit=50) if stamp in h.rel]
        check(f"{label}：{query!r}", bool(found) == expected,
              f"命中 {[h.rel for h in found][:3]}")

    # files: 过滤掉目录本身（目录**里面**的文件当然还在，路径含目录名）
    with_dirs = service.search(folder, limit=50)
    files_only = service.search(f"files: {folder}", limit=50)
    check("files: 把目录本身过滤掉了",
          any(h.is_dir for h in with_dirs) and not any(h.is_dir for h in files_only),
          f"带目录 {[h.rel for h in with_dirs]} / 只要文件 {[h.rel for h in files_only]}")

    print("\n读取")
    text, truncated = service.read_text("library", f"{folder}/{unique}")
    check("能按文本读回来", "东京" in text and not truncated, text[:60])
    binary = library / folder / "blob.bin"
    binary.write_bytes(b"\x00\x01\x02" * 100)
    service.invalidate_index()
    try:
        service.read_text("library", f"{folder}/blob.bin")
        check("二进制文件拒绝按文本读", False)
    except service.FileError as exc:
        check("二进制文件拒绝按文本读", "二进制" in str(exc), str(exc))

    print("\nagent 侧（files toolset）")
    db = SessionLocal()
    from sqlalchemy import select

    tool = db.scalar(select(Tool).where(Tool.slug == "files"))
    if tool is None:
        check("files 工具已注册", False, "启动时应该自动注册")
        return 1
    check("files 工具已注册（kind=builtin）", tool.kind == "builtin")
    toolset = build_toolset(tool)
    names = [f.name for f in toolset.functions]
    check(f"暴露 5 个函数：{', '.join(names)}", len(names) == 5)

    conversation = Conversation(model=settings.model, enabled_tool_slugs=["files", "mermaid"])
    db.add(conversation)
    db.commit()
    ctx = FakeCtx(conversation=conversation, db=db, settings=settings)
    functions = {f.name: f for f in toolset.functions}

    result = functions["files_search"].execute(ctx, query=unique)
    check("files_search 找得到刚上传的文件", unique in str(result.content), str(result.content)[:200])

    result = functions["files_read"].execute(ctx, root="library", path=f"{folder}/{unique}")
    check("files_read 读得到内容", "东京" in str(result.content))

    result = functions["files_stage"].execute(
        ctx, root="library", path=f"{folder}/{unique}", tool="mermaid"
    )
    staged = settings.workspace_root / "mermaid" / conversation.uuid / unique
    check("files_stage 把文件拷进工具沙箱", not result.is_error and staged.is_file(),
          str(result.content)[:200])

    result = functions["files_stage"].execute(
        ctx, root="library", path=f"{folder}/{unique}", tool="qgis"
    )
    check("files_stage 拒绝没在本会话启用的工具",
          result.is_error and "not enabled" in str(result.content), str(result.content)[:160])

    result = functions["files_stage"].execute(
        ctx, root="library", path="../../etc/passwd", tool="mermaid"
    )
    check("files_stage 拒绝逃逸路径", result.is_error, str(result.content)[:160])

    result = functions["files_deliver"].execute(
        ctx, root="library", path=f"{folder}/{unique}", desired_name="报告.csv"
    )
    check("files_deliver 返回短文本并把副作用放在 callback 里",
          not result.is_error and result.callback is not None)
    if result.callback:
        result.callback()
        check("callback 建出了附件消息",
              any(e["type"] == "attachments" for e in ctx.pending_events))

    print("\n删除")
    service.delete("library", folder)
    check("删除目录", not (library / folder).exists())
    # 注意：staged 到 mermaid 沙箱的那份同名副本还在，所以只看 library 这个区
    check("删除后在共享库里搜不到了",
          not service.search(unique, root="library"),
          str([h.rel for h in service.search(unique)]))
    try:
        service.delete("workspaces", "mermaid")
        check("工具沙箱不允许删除", False, "竟然删掉了")
    except service.FileError:
        check("工具沙箱不允许删除", True)

    db.delete(conversation)
    db.commit()
    db.close()

    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
