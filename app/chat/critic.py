"""结果审查（critic）。

`_show` 已经是一层 preview：模型渲完自己看一眼再交付。但那是**同一个模型在同一条思路里**
自我确认，它倾向于自圆其说。critic 是另开一次调用、只带「用户要什么 + 实际产出了什么」，
不带中间过程，专门判断「这东西满足要求了吗」。

**它不是主循环里的一个阶段**，而是一个工具：模型自己在收尾前调 `critic_review`，
后台用**副模型**跑一个 sub-agent 去审，结论作为 tool_result 回到模型手里。
要不要照着改，由模型自己决定——这样审查这件事就活在正常的工具机制里，
而不是一段谁都绕不开的硬编码流程。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("agentos.critic")

MAX_ARTIFACT_IMAGES = 3
MAX_TEXT_EXCERPT = 2500
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".svg", ".xml", ".scad",
                 ".mmd", ".geojson", ".html"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

SYSTEM = """You are the reviewer in a system that drives real software to produce real files.

You are shown: what the user asked for, which tools were run, and the artifacts that were
actually produced. You are NOT shown the assistant's reasoning, and you should not assume it
was right.

Judge one thing: does what was produced actually satisfy what was asked for?

Be concrete and be hard to fool:
- An artifact that exists is not the same as an artifact that is correct. If you are shown an
  image, describe what is really in it before judging it.
- Check the specifics the user named: counts, sizes, labels, languages, which items appear.
  A request for five cities with a legend is not satisfied by four cities and no legend.
- Missing pieces the user explicitly asked for are always a problem.
- Style opinions are not problems. Do not ask for polish that nobody requested.
- If the assistant said it could not do something and explained why, and that explanation
  holds up, that is a pass, not a failure.

Reply with JSON only, no prose around it:
{"verdict": "pass" | "revise",
 "summary": "one sentence, in the user's language",
 "issues": ["concrete, actionable problem", "..."]}

Use "revise" only for things the user would genuinely reject. Empty issues list on a pass."""


@dataclass
class Artifact:
    path: Path
    filename: str
    mimetype: str
    kind: str = "deliver"          # deliver / show


@dataclass
class Verdict:
    ok: bool
    summary: str
    issues: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def text(self) -> str:
        if self.error:
            return f"审查未能完成：{self.error}"
        if self.ok:
            return f"审查通过：{self.summary}"
        lines = [f"审查认为还需要修改：{self.summary}"]
        lines += [f"  {i}. {issue}" for i, issue in enumerate(self.issues, 1)]
        return "\n".join(lines)

    def as_feedback(self) -> str:
        """喂回给模型的那段话。"""
        lines = [
            "A reviewer looked at what you just produced, without seeing your reasoning, and "
            "found problems with it:",
        ]
        lines += [f"- {issue}" for issue in self.issues] or [f"- {self.summary}"]
        lines += [
            "",
            "Fix them with the tools you have and produce the artifact again. Do not argue "
            "with the review and do not ask the user what to do - if you think the review is "
            "wrong about a point, say so in one sentence and move on. When you are done, "
            "deliver the corrected file.",
        ]
        return "\n".join(lines)


def build_review_message(
    *,
    user_request: str,
    tool_calls: list[tuple[str, bool]],
    artifacts: list[Artifact],
    focus: str = "",
) -> list[dict[str, Any]]:
    from app.chat.attachments import prepare_image_for_model

    blocks: list[dict[str, Any]] = []
    header = [f"The user asked:\n{user_request.strip() or '(no text, see attachments)'}", ""]
    if focus.strip():
        header += [f"The assistant asked you to pay particular attention to:\n{focus.strip()}", ""]

    if tool_calls:
        header.append("Tools that ran:")
        for name, ok in tool_calls:
            header.append(f"  {'ok  ' if ok else 'FAIL'} {name}")
        header.append("")

    if artifacts:
        header.append("Artifacts produced:")
        for artifact in artifacts:
            size = artifact.path.stat().st_size if artifact.path.is_file() else 0
            header.append(f"  {artifact.filename} ({artifact.mimetype}, {size} bytes)")
    else:
        header.append("No files were produced this turn.")
    blocks.append({"type": "text", "text": "\n".join(header)})

    shown = 0
    for artifact in artifacts:
        suffix = Path(artifact.filename).suffix.lower()
        if suffix in IMAGE_SUFFIXES and shown < MAX_ARTIFACT_IMAGES:
            try:
                data, media_type, note = prepare_image_for_model(artifact.path)
            except Exception as exc:  # pragma: no cover
                log.warning("critic 读图失败 %s: %s", artifact.path, exc)
                continue
            import base64

            blocks.append({"type": "text", "text": f"--- {artifact.filename} ---"
                                                   + (f" ({note})" if note else "")})
            blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": media_type,
                           "data": base64.standard_b64encode(data).decode()},
            })
            shown += 1
        elif suffix in TEXT_SUFFIXES and artifact.path.is_file():
            try:
                text = artifact.path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            excerpt = text[:MAX_TEXT_EXCERPT]
            if len(text) > MAX_TEXT_EXCERPT:
                excerpt += f"\n... [truncated, {len(text) - MAX_TEXT_EXCERPT} more characters]"
            blocks.append({"type": "text",
                           "text": f"--- {artifact.filename} ---\n{excerpt}"})

    blocks.append({"type": "text", "text": "Reply with the JSON verdict only."})
    return blocks


def parse_verdict(raw: str) -> Verdict:
    text = (raw or "").strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        return Verdict(ok=True, summary="审查没有返回可解析的结论，按通过处理。",
                       error="no JSON in reply")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        return Verdict(ok=True, summary="审查返回的 JSON 坏了，按通过处理。", error=str(exc))

    verdict = str(data.get("verdict", "pass")).lower().strip()
    issues = [str(i).strip() for i in (data.get("issues") or []) if str(i).strip()]
    summary = str(data.get("summary") or "").strip() or ("通过" if verdict == "pass" else "需要修改")
    ok = verdict != "revise"
    if not ok and not issues:
        issues = [summary]
    return Verdict(ok=ok, summary=summary, issues=issues)


def review(
    provider,
    *,
    model: str,
    user_request: str,
    tool_calls: list[tuple[str, bool]],
    artifacts: list[Artifact],
    focus: str = "",
) -> tuple[Verdict, Any]:
    """用副模型跑一次审查（sub-agent，无工具）。

    任何失败都当成「通过」——审查挂了不能连累用户已经拿到的结果。
    """
    from app.chat.subagent import SubagentResult, run_subagent

    try:
        blocks = build_review_message(
            user_request=user_request, tool_calls=tool_calls, artifacts=artifacts, focus=focus
        )
        outcome = run_subagent(
            provider,
            model=model,
            system=SYSTEM,
            messages=[{"role": "user", "content": blocks}],
            toolsets=[],          # 审查员不动工具，只看结果
            max_rounds=1,
            effort="medium",
        )
    except Exception as exc:
        log.warning("结果审查失败（忽略）：%s", exc)
        return Verdict(ok=True, summary="审查没能跑起来，跳过。", error=str(exc)), None

    if outcome.error and not outcome.text:
        return Verdict(ok=True, summary="审查没能跑起来，跳过。", error=outcome.error), outcome
    return parse_verdict(outcome.text), outcome
