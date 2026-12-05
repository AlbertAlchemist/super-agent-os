#!/usr/bin/env python3
"""工具策略与结果审查的验证。

    python scripts/policy_test.py            # 含真实模型调用（critic / subagent）
    python scripts/policy_test.py --offline  # 只跑纯逻辑部分
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.chat import critic as critic_module  # noqa: E402
from app.chat import policy as policy_module  # noqa: E402
from app.tools.base import ToolSet  # noqa: E402

GREEN, RED, DIM, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[0m"
PASSED = FAILED = 0

ALL = ["drawio", "files", "mermaid", "model3d", "n8n", "qgis", "slides", "subagent"]
TOOLSETS = [ToolSet(slug=s, functions=[], name=s.upper()) for s in ALL]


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


def test_policy() -> None:
    print("\n工具策略的四档")
    p = policy_module.resolve_policy(autonomous=True, designated=[], all_enabled_slugs=ALL)
    check("自主 + 不点名 → 全部可用", p.mode == "autonomous" and len(p.available) == len(ALL))
    text = policy_module.policy_instructions(p, TOOLSETS)
    check("自主档的指令说「你自己挑」", "you choose" in text.lower(), text[:160])

    p = policy_module.resolve_policy(autonomous=True, designated=["mermaid"],
                                     all_enabled_slugs=ALL)
    check("自主 + 点名 → 全部可用但点名的排最前",
          p.mode == "autonomous_hinted" and p.available[0] == "mermaid"
          and len(p.available) == len(ALL))
    text = policy_module.policy_instructions(p, TOOLSESTS := TOOLSETS)
    check("自主+点名档会说「用户特意指了这些」",
          "pointed you at" in text and "MERMAID" in text, text[:200])

    p = policy_module.resolve_policy(autonomous=False, designated=["mermaid"],
                                     all_enabled_slugs=ALL)
    check("关自主 + 点名 1 个 → 锁定档", p.mode == "locked_one" and p.locked
          and p.available == ["mermaid"])
    locked = policy_module.policy_instructions(p, TOOLSETS)
    for phrase in ["locked to one tool", "Do not answer from your own knowledge",
                   "not permission to fall back to prose", "only thing you have"]:
        check(f"锁定档包含「{phrase}」", phrase in locked, locked[:400])

    p3 = policy_module.resolve_policy(autonomous=False, designated=["mermaid", "slides"],
                                      all_enabled_slugs=ALL)
    restricted = policy_module.policy_instructions(p3, TOOLSETS)
    check("关自主 + 点名 2 个 → 限定档", p3.mode == "restricted" and not p3.locked)
    check("限定档比锁定档松（没有 locked to one tool）",
          "locked to one tool" not in restricted, restricted[:200])
    check("2~3 个时仍然强调「不许凭记忆答」",
          "do not answer from memory" in restricted.lower(), restricted[:300])

    p5 = policy_module.resolve_policy(
        autonomous=False, designated=["mermaid", "slides", "qgis", "drawio", "n8n"],
        all_enabled_slugs=ALL)
    loose = policy_module.policy_instructions(p5, TOOLSETS)
    check("点名 5 个时口气最松（只是范围限制）",
          "Use them for anything they cover" in loose, loose[:300])

    # 「指定得越少，执念越深」——用指令长度和关键词强度粗略量化
    strength = lambda text: sum(  # noqa: E731
        text.count(k) for k in ("Do not", "do not", "has to", "only", "must")
    )
    s1, s2, s5 = strength(locked), strength(restricted), strength(loose)
    check(f"执念随点名数量递减（1 个={s1} > 2 个={s2} > 5 个={s5}）", s1 > s2 > s5)

    p0 = policy_module.resolve_policy(autonomous=False, designated=[], all_enabled_slugs=ALL)
    check("关自主 + 不点名 → 一个工具都没有", p0.mode == "no_tools" and not p0.available)
    none_text = policy_module.policy_instructions(p0, TOOLSETS)
    check("无工具档要求「做不到就直说」",
          "no tools are available" in none_text and "say plainly" in none_text,
          none_text[:200])

    p = policy_module.resolve_policy(autonomous=False, designated=["mermaid", "nosuchtool"],
                                     all_enabled_slugs=ALL)
    check("点名了没上架的工具会被忽略", p.available == ["mermaid"])

    print("\n界面摘要")
    for autonomous, designated, expect in [
        (True, [], "全部可用"),
        (True, ["mermaid"], "优先用"),
        (False, ["mermaid"], "必须用它"),
        (False, ["mermaid", "slides"], "只能用这 2 个"),
        (False, [], "纯对话"),
    ]:
        p = policy_module.resolve_policy(autonomous=autonomous, designated=designated,
                                         all_enabled_slugs=ALL)
        summary = policy_module.summary_for_ui(p, TOOLSETS)
        check(f"摘要里有「{expect}」：{summary}", expect in summary)


def test_verdict_parsing() -> None:
    print("\n审查结论解析")
    v = critic_module.parse_verdict('{"verdict":"pass","summary":"没问题","issues":[]}')
    check("pass 解析", v.ok and v.summary == "没问题")
    v = critic_module.parse_verdict(
        '前面有废话 {"verdict":"revise","summary":"少了两个城市","issues":["缺 福冈","没有图例"]} 后面也有'
    )
    check("revise 解析（能从废话里挖出 JSON）",
          not v.ok and len(v.issues) == 2 and "福冈" in v.issues[0])
    v = critic_module.parse_verdict("完全不是 JSON")
    check("解析不了时按通过处理（审查不能连累结果）", v.ok and v.error)
    v = critic_module.parse_verdict('{"verdict":"revise","summary":"不行"}')
    check("revise 但没给 issues 时用 summary 兜底", not v.ok and v.issues == ["不行"])
    feedback = critic_module.Verdict(
        ok=False, summary="s", issues=["少了 X"]
    ).as_feedback()
    check("喂回给模型的话里要求「改完再交付」，且不许跟审查吵架",
          "deliver the corrected file" in feedback and "not argue" in feedback,
          feedback[:200])


def test_live() -> None:
    from PIL import Image, ImageDraw

    from app.config import get_settings
    from app.chat.provider import AnthropicProvider

    settings = get_settings()
    if not settings.model_configured:
        print(f"\n{DIM}没有 API key，跳过真实审查测试{OFF}")
        return
    provider = AnthropicProvider(settings)

    print("\n真实审查（副模型）")
    # 故意做一张**不满足要求**的图：要求五个城市，只画三个，还没有标题
    tmp = Path("/tmp/critic-artifact.png")
    image = Image.new("RGB", (640, 400), "white")
    draw = ImageDraw.Draw(image)
    for index, name in enumerate(["Tokyo", "Osaka", "Nagoya"]):
        draw.rectangle([40, 40 + index * 90, 300, 100 + index * 90], outline="black", width=3)
        draw.text((60, 60 + index * 90), name, fill="black")
    image.save(tmp)

    verdict, outcome = critic_module.review(
        provider,
        model=settings.secondary_model,
        user_request="画一张图，列出五个城市：东京、大阪、名古屋、福冈、札幌，并加一个标题。",
        tool_calls=[("cli_mermaid_run", True), ("cli_mermaid_deliver", True)],
        artifacts=[critic_module.Artifact(path=tmp, filename="cities.png",
                                          mimetype="image/png")],
    )
    check("审查抓出了不满足要求的产物（判 revise）", not verdict.ok,
          f"verdict={verdict.ok} summary={verdict.summary} issues={verdict.issues}")
    joined = " ".join(verdict.issues + [verdict.summary])
    check("审查具体指出了少了城市或缺标题",
          any(k in joined for k in ("福冈", "札幌", "五", "5", "标题", "title", "two", "2")),
          joined[:300])
    check("审查用的是副模型", outcome is not None and outcome.output_tokens > 0)

    # 满足要求的那张应该通过
    good = Path("/tmp/critic-artifact-ok.png")
    image = Image.new("RGB", (640, 520), "white")
    draw = ImageDraw.Draw(image)
    draw.text((40, 20), "Japan sales by city", fill="black")
    for index, name in enumerate(["Tokyo", "Osaka", "Nagoya", "Fukuoka", "Sapporo"]):
        draw.rectangle([40, 60 + index * 88, 320, 120 + index * 88], outline="black", width=3)
        draw.text((60, 80 + index * 88), name, fill="black")
    image.save(good)
    verdict, _ = critic_module.review(
        provider,
        model=settings.secondary_model,
        user_request="画一张图，列出五个城市：Tokyo、Osaka、Nagoya、Fukuoka、Sapporo，加个标题。",
        tool_calls=[("cli_mermaid_run", True)],
        artifacts=[critic_module.Artifact(path=good, filename="ok.png",
                                          mimetype="image/png")],
    )
    check("满足要求的产物审查通过", verdict.ok,
          f"summary={verdict.summary} issues={verdict.issues}")

    print("\nsub-agent")
    from app.chat.subagent import run_subagent

    outcome = run_subagent(
        provider,
        model=settings.secondary_model,
        system="You answer with the result only, no preamble.",
        messages=[{"role": "user", "content": [
            {"type": "text", "text": "把这几个数加起来，只回一个数字：12, 30, 45, 8"}
        ]}],
    )
    check(f"sub-agent 跑通并只回结论（{outcome.text.strip()[:40]!r}）",
          "95" in outcome.text and not outcome.error, str(outcome))
    check("sub-agent 记了 token 用量", outcome.input_tokens > 0 and outcome.output_tokens > 0)


def main() -> int:
    test_policy()
    test_verdict_parsing()
    if "--offline" not in sys.argv:
        test_live()
    print(f"\n{PASSED} ok, {FAILED} failures")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
