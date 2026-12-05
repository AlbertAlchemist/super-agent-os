#!/usr/bin/env python3
"""deck_build.py —— 幻灯片的版式设计。**设计埋在这里，不在提示词里。**

写进提示词的话，每次都会因模型心情而变；埋在代码里，模型只决定「这页用哪些槽、里面写什么」。

页面尺寸用 PowerPoint 自己的 16:9 = 33.867 x 19.05 cm。
（把它做成 28 x 15.8 cm 比例对但小 17%，导入模板时字会被整体放大。）
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Cm, Emu, Pt

# ─────────────────────────────────────────────────────── 版面常量
SLIDE_W_CM = 33.867
SLIDE_H_CM = 19.05
MARGIN_X = 2.2
MARGIN_TOP = 1.5
MARGIN_BOTTOM = 1.4
CONTENT_W = SLIDE_W_CM - 2 * MARGIN_X

# 字号阶梯（10 档）。模型不选字号，只选槽位。
SIZE = {
    "cover_title": 40,
    "cover_sub": 16,
    "section": 32,
    "headline": 24,
    "highlight": 22,
    "card_title": 14,
    "subhead": 12.5,
    "body": 11.5,
    "card_text": 10.5,
    "footer": 8,
}

DEFAULT_FONT = "Yu Gothic"          # CJK；容器里预览会回退到 Noto CJK
DEFAULT_FONT_LATIN = "Arial"

THEMES = {
    "dark": {
        "bg": "141821",
        "primary": "F2F4F8",
        "secondary": "AEB6C4",
        "tertiary": "6F7889",
        "accent": "5B9DFF",
        "card_bg": "1E2431",
        "card_line": "2C3444",
        "band": "1B2740",
    },
    "light": {
        "bg": "FFFFFF",
        "primary": "16202E",
        "secondary": "4C5666",
        "tertiary": "8A93A2",
        "accent": "1F6FEB",
        "card_bg": "F4F6FA",
        "card_line": "DCE2EC",
        "band": "EAF1FE",
    },
}

SLIDE_KEYS = {
    "type", "label", "headline", "subhead", "body", "cards", "highlight",
    "image", "image_caption", "notes", "title", "subtitle", "columns",
}
DECK_KEYS = {"theme", "font", "title", "subtitle", "footer", "slides", "author", "date"}


class OutlineError(ValueError):
    """outline 有问题。**未知 key 必须报错**——静默忽略会让整页内容凭空消失。"""


@dataclass
class Theme:
    values: dict

    def color(self, name: str) -> RGBColor:
        return RGBColor.from_string(self.values[name])


# ───────────────────────────────────────────────────── 小工具
def _textbox(slide, x, y, w, h):
    box = slide.shapes.add_textbox(Cm(x), Cm(y), Cm(w), Cm(h))
    frame = box.text_frame
    frame.word_wrap = True
    frame.margin_left = frame.margin_right = 0
    frame.margin_top = frame.margin_bottom = 0
    return box, frame


def _style(run, *, size, color, font, bold=False, latin=DEFAULT_FONT_LATIN):
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = color
    run.font.name = latin
    # 东亚字体要单独设，否则 PowerPoint 用回退字体
    rpr = run._r.get_or_add_rPr()
    for tag in ("a:ea", "a:cs"):
        existing = rpr.find(f"{{http://schemas.openxmlformats.org/drawingml/2006/main}}{tag[2:]}")
        if existing is None:
            from lxml import etree

            element = etree.SubElement(
                rpr, f"{{http://schemas.openxmlformats.org/drawingml/2006/main}}{tag[2:]}"
            )
            element.set("typeface", font)


def _paragraph(frame, text, *, size, color, font, bold=False, space_after=0, first=False,
               align=PP_ALIGN.LEFT, line=1.25):
    para = frame.paragraphs[0] if first else frame.add_paragraph()
    para.alignment = align
    para.line_spacing = line
    para.space_after = Pt(space_after)
    run = para.add_run()
    run.text = text
    _style(run, size=size, color=color, font=font, bold=bold)
    return para


def _rect(slide, x, y, w, h, fill, line=None, shape=MSO_SHAPE.RECTANGLE):
    box = slide.shapes.add_shape(shape, Cm(x), Cm(y), Cm(w), Cm(h))
    box.fill.solid()
    box.fill.fore_color.rgb = fill
    if line is None:
        box.line.fill.background()
    else:
        box.line.color.rgb = line
        box.line.width = Pt(0.75)
    box.shadow.inherit = False
    if box.has_text_frame:
        box.text_frame.clear()
    return box


def _estimate_lines(text: str, chars_per_line: int) -> int:
    if not text:
        return 1
    return max(1, -(-len(text) // max(8, chars_per_line)))


# ───────────────────────────────────────────────────── 校验
def validate_outline(data: dict) -> None:
    if not isinstance(data, dict):
        raise OutlineError("the outline has to be a mapping with a 'slides' list.")
    unknown = sorted(set(data) - DECK_KEYS)
    if unknown:
        raise OutlineError(
            f"the outline has unknown top-level keys: {', '.join(unknown)}. "
            f"Allowed: {', '.join(sorted(DECK_KEYS))}."
        )
    slides = data.get("slides")
    if not isinstance(slides, list) or not slides:
        raise OutlineError("the outline needs a non-empty 'slides' list.")
    theme = data.get("theme", "dark")
    if theme not in THEMES:
        raise OutlineError(f"theme '{theme}' does not exist. Use one of: {', '.join(THEMES)}.")

    for index, slide in enumerate(slides, 1):
        if not isinstance(slide, dict):
            raise OutlineError(f"slide {index} is not a mapping.")
        unknown = sorted(set(slide) - SLIDE_KEYS)
        if unknown:
            # 静默忽略会让整页内容凭空消失，所以这里必须报错
            raise OutlineError(
                f"slide {index} has unknown keys: {', '.join(unknown)}. "
                f"Allowed: {', '.join(sorted(SLIDE_KEYS))}. "
                f"(For bullet points the key is 'body', not 'bullets'.)"
            )
        kind = slide.get("type", "content")
        if kind not in ("cover", "section", "content"):
            raise OutlineError(
                f"slide {index} has type '{kind}'; use cover, section or content."
            )
        if slide.get("body") is not None and not isinstance(slide["body"], list):
            raise OutlineError(f"slide {index}: 'body' has to be a list of short lines.")
        for card_index, card in enumerate(slide.get("cards") or [], 1):
            if not isinstance(card, dict):
                raise OutlineError(f"slide {index} card {card_index} has to be a mapping.")
            bad = sorted(set(card) - {"title", "text"})
            if bad:
                raise OutlineError(
                    f"slide {index} card {card_index} has unknown keys: {', '.join(bad)}. "
                    f"A card is {{title, text}}."
                )
        if not any(
            slide.get(key) for key in
            ("title", "headline", "body", "cards", "highlight", "image", "subhead", "label")
        ):
            raise OutlineError(f"slide {index} is empty - it has no content at all.")


# ───────────────────────────────────────────────────── 各个槽位
def _draw_footer(slide, theme: Theme, font: str, footer_text: str, page_number: int) -> None:
    _, frame = _textbox(slide, MARGIN_X, SLIDE_H_CM - MARGIN_BOTTOM + 0.15,
                        CONTENT_W - 1.6, 0.8)
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    _paragraph(frame, footer_text, size=SIZE["footer"], color=theme.color("tertiary"),
               font=font, first=True)
    _, num = _textbox(slide, SLIDE_W_CM - MARGIN_X - 1.6,
                      SLIDE_H_CM - MARGIN_BOTTOM + 0.15, 1.6, 0.8)
    num.vertical_anchor = MSO_ANCHOR.MIDDLE
    _paragraph(num, str(page_number), size=SIZE["footer"], color=theme.color("tertiary"),
               font=font, first=True, align=PP_ALIGN.RIGHT)


def _draw_cover(slide, theme: Theme, font: str, data: dict) -> None:
    title = data.get("title") or data.get("headline") or ""
    subtitle = data.get("subtitle") or data.get("subhead") or ""
    _rect(slide, 0, SLIDE_H_CM * 0.62, 0.9, 0.18, theme.color("accent"))
    top = SLIDE_H_CM * 0.34
    _, frame = _textbox(slide, MARGIN_X, top, CONTENT_W, 5.0)
    _paragraph(frame, title, size=SIZE["cover_title"], color=theme.color("primary"),
               font=font, bold=True, first=True, line=1.15)
    if subtitle:
        _paragraph(frame, subtitle, size=SIZE["cover_sub"], color=theme.color("secondary"),
                   font=font, space_after=0, line=1.3)
    if data.get("label"):
        _, label_frame = _textbox(slide, MARGIN_X, top - 1.5, CONTENT_W, 0.9)
        _paragraph(label_frame, str(data["label"]).upper(), size=SIZE["footer"] + 1,
                   color=theme.color("accent"), font=font, bold=True, first=True)


def _draw_section(slide, theme: Theme, font: str, data: dict) -> None:
    _rect(slide, MARGIN_X, SLIDE_H_CM / 2 - 0.9, 0.16, 1.8, theme.color("accent"))
    _, frame = _textbox(slide, MARGIN_X + 0.7, SLIDE_H_CM / 2 - 1.6, CONTENT_W - 0.7, 3.2)
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    if data.get("label"):
        _paragraph(frame, str(data["label"]).upper(), size=SIZE["footer"] + 1,
                   color=theme.color("accent"), font=font, bold=True, first=True,
                   space_after=6)
        _paragraph(frame, data.get("headline") or "", size=SIZE["section"],
                   color=theme.color("primary"), font=font, bold=True, line=1.15)
    else:
        _paragraph(frame, data.get("headline") or "", size=SIZE["section"],
                   color=theme.color("primary"), font=font, bold=True, first=True, line=1.15)


def _draw_content(slide, theme: Theme, font: str, data: dict, image_dir: Path) -> list[str]:
    warnings: list[str] = []
    y = MARGIN_TOP

    if data.get("label"):
        _, frame = _textbox(slide, MARGIN_X, y, CONTENT_W, 0.75)
        _paragraph(frame, str(data["label"]).upper(), size=SIZE["footer"] + 1,
                   color=theme.color("accent"), font=font, bold=True, first=True)
        y += 1.0

    if data.get("headline"):
        # 24pt bold + 强调条
        _rect(slide, MARGIN_X, y + 0.12, 0.14, 1.0, theme.color("accent"))
        _, frame = _textbox(slide, MARGIN_X + 0.55, y, CONTENT_W - 0.55, 2.2)
        _paragraph(frame, data["headline"], size=SIZE["headline"],
                   color=theme.color("primary"), font=font, bold=True, first=True, line=1.2)
        lines = _estimate_lines(data["headline"], 52)
        y += 1.05 * lines + 0.35

    if data.get("subhead"):
        _, frame = _textbox(slide, MARGIN_X, y, CONTENT_W, 1.4)
        _paragraph(frame, data["subhead"], size=SIZE["subhead"],
                   color=theme.color("secondary"), font=font, first=True, line=1.35)
        y += 0.62 * _estimate_lines(data["subhead"], 105) + 0.45

    body = data.get("body") or []
    cards = data.get("cards") or []
    highlight = data.get("highlight")
    image = data.get("image")

    area_top = y
    area_bottom = SLIDE_H_CM - MARGIN_BOTTOM - 0.6
    area_h = area_bottom - area_top
    if area_h < 2.0:
        warnings.append(
            "the header text is so tall that there is almost no room left for the content; "
            "shorten the headline or the subhead"
        )
        area_h = max(2.0, area_h)

    # 内容少的页不要垂直居中，只把剩余空间的 35% 下移——标题略偏上才对。
    needed = 0.0
    if body:
        needed += 0.72 * len(body) + 0.2
    if cards:
        rows = -(-len(cards) // min(3, max(1, len(cards))))
        needed += 3.4 * rows
    if highlight:
        needed += 2.4
    if image and not (body or cards):
        needed += area_h
    # 内容少的页不要垂直居中，只把剩余空间的 35% 下移——标题略偏上才对。
    # 再加一个绝对上限：内容极少时 35% 会变成一大段空白，看起来像掉队了。
    slack = max(0.0, area_h - needed)
    y = area_top + min(slack * 0.35, 1.5)

    text_w = CONTENT_W
    image_box = None
    if image:
        if body or cards or highlight:
            text_w = CONTENT_W * 0.56
            image_box = (MARGIN_X + CONTENT_W * 0.60, area_top, CONTENT_W * 0.40, area_h)
        else:
            image_box = (MARGIN_X, area_top, CONTENT_W, area_h)

    if body:
        _, frame = _textbox(slide, MARGIN_X, y, text_w, min(area_h, 0.72 * len(body) + 0.6))
        for index, line in enumerate(body):
            para = _paragraph(frame, f"— {line}", size=SIZE["body"],
                              color=theme.color("secondary"), font=font,
                              first=(index == 0), space_after=5, line=1.3)
            para.level = 0
        y += 0.72 * len(body) + 0.35

    if cards:
        columns = min(3, len(cards))
        rows = -(-len(cards) // columns)
        gap = 0.5
        card_w = (text_w - gap * (columns - 1)) / columns
        # 卡片可以长高一点把版面吃满，但别高到只剩两行字在顶上飘着
        card_h = min(4.2, max(2.2, (area_bottom - y - gap * (rows - 1)) / rows))
        for index, card in enumerate(cards):
            col, row = index % columns, index // columns
            cx = MARGIN_X + col * (card_w + gap)
            cy = y + row * (card_h + gap)
            _rect(slide, cx, cy, card_w, card_h, theme.color("card_bg"),
                  line=theme.color("card_line"))
            _, frame = _textbox(slide, cx + 0.45, cy + 0.4, card_w - 0.9, card_h - 0.8)
            title = str(card.get("title") or "")
            text = str(card.get("text") or "")
            if title:
                _paragraph(frame, title, size=SIZE["card_title"], color=theme.color("primary"),
                           font=font, bold=True, first=True, space_after=4, line=1.2)
                if text:
                    _paragraph(frame, text, size=SIZE["card_text"],
                               color=theme.color("secondary"), font=font, line=1.3)
            else:
                _paragraph(frame, text, size=SIZE["card_text"],
                           color=theme.color("secondary"), font=font, first=True, line=1.3)
        y += rows * (card_h + gap)

    if highlight:
        band_h = 2.0
        band_y = min(y + 0.2, area_bottom - band_h)
        _rect(slide, 0, band_y, SLIDE_W_CM, band_h, theme.color("band"))
        _rect(slide, 0, band_y, 0.16, band_h, theme.color("accent"))
        _, frame = _textbox(slide, MARGIN_X, band_y, CONTENT_W, band_h)
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        _paragraph(frame, str(highlight), size=SIZE["highlight"],
                   color=theme.color("primary"), font=font, bold=True, first=True, line=1.2)
        y = band_y + band_h + 0.3

    if image_box:
        placed = _place_image(slide, image_dir / str(image), image_box, theme, font,
                              caption=data.get("image_caption"))
        if placed is None:
            warnings.append(
                f"image '{image}' was not found in the workspace, so the slide has a gap where "
                f"it should be; use `take <tool> <file>` to bring the image in first"
            )
    return warnings


def _place_image(slide, path: Path, box, theme: Theme, font: str, caption=None):
    """把图放进布局的一格里，**不会和正文重叠**（等比缩放后居中）。"""
    if not path.is_file():
        return None
    x, y, w, h = box
    caption_h = 0.8 if caption else 0.0
    avail_h = h - caption_h
    picture = slide.shapes.add_picture(str(path), Cm(x), Cm(y))
    native_w, native_h = picture.width, picture.height
    scale = min(Cm(w) / native_w, Cm(avail_h) / native_h)
    picture.width = Emu(int(native_w * scale))
    picture.height = Emu(int(native_h * scale))
    picture.left = Emu(int(Cm(x) + (Cm(w) - picture.width) / 2))
    picture.top = Emu(int(Cm(y) + (Cm(avail_h) - picture.height) / 2))
    if caption:
        _, frame = _textbox(slide, x, y + avail_h + 0.05, w, caption_h)
        _paragraph(frame, str(caption), size=SIZE["footer"] + 1,
                   color=theme.color("tertiary"), font=font, first=True,
                   align=PP_ALIGN.CENTER)
    return picture


# ───────────────────────────────────────────────────── 入口
def build_deck(data: dict, out_path: Path, image_dir: Path) -> dict:
    validate_outline(data)
    theme = Theme(THEMES[data.get("theme", "dark")])
    font = data.get("font") or DEFAULT_FONT
    footer_text = str(data.get("footer") or "")

    presentation = Presentation()
    presentation.slide_width = Cm(SLIDE_W_CM)
    presentation.slide_height = Cm(SLIDE_H_CM)
    blank = presentation.slide_layouts[6]

    warnings: list[str] = []
    slides = list(data["slides"])

    # 有 deck 级 title 且第一页不是 cover 时，自动加一页封面
    if data.get("title") and slides[0].get("type") != "cover":
        slides.insert(0, {"type": "cover", "title": data["title"],
                          "subtitle": data.get("subtitle", "")})

    for index, spec in enumerate(slides, 1):
        slide = presentation.slides.add_slide(blank)
        _rect(slide, 0, 0, SLIDE_W_CM, SLIDE_H_CM, theme.color("bg"))
        # 封面/章节页由 type 显式决定，**不靠「有没有 body」去猜**——
        # 只有 image/cards/highlight 的页会被那种启发式误判成封面，图就被丢掉了。
        kind = spec.get("type", "content")
        if kind == "cover":
            _draw_cover(slide, theme, font, spec)
        elif kind == "section":
            _draw_section(slide, theme, font, spec)
        else:
            page_warnings = _draw_content(slide, theme, font, spec, image_dir)
            warnings += [f"slide {index}: {w}" for w in page_warnings]
        if kind != "cover":
            _draw_footer(slide, theme, font, footer_text, index)
        if spec.get("notes"):
            slide.notes_slide.notes_text_frame.text = str(spec["notes"])

    presentation.save(out_path)
    return {
        "file": out_path.name,
        "slides": len(slides),
        "theme": data.get("theme", "dark"),
        "bytes": out_path.stat().st_size,
        "warnings": warnings,
    }


EXAMPLE_OUTLINE = """\
# slides outline —— 你只决定「这页用哪些槽、里面写什么」，版式与配色由工具负责。
theme: dark            # dark 或 light
font: Yu Gothic        # 可省略
title: 用 agent 驱动真实软件
subtitle: 不让人去学软件，让 agent 去用软件
footer: Agent OS

slides:
  # 章节页：只有一句话
  - type: section
    label: "01 CONTEXT"
    headline: 现在的做法为什么不够

  # 正文页：短行列表
  - label: "02 PROBLEM"
    headline: 每接一个软件都要改一次代码
    subhead: 结果是接入成本随工具数量线性上升，没人愿意接第十个。
    body:
      - 每个软件一套适配代码
      - 每次上线都要发版
      - 出错信息只有人能读，模型读不懂

  # 卡片页：2~3 张并排
  - label: "03 APPROACH"
    headline: 三类工具，一套接法
    cards:
      - title: CLI 工具
        text: 写一个 JSON spec，不改代码
      - title: MCP 工具
        text: 填一个 URL
      - title: Computer use
        text: 装一次桥

  # 图 + 正文：图放右边，不会和文字重叠
  - label: "04 RESULT"
    headline: 产物是真文件
    body:
      - 模型看得到自己渲染出来的图
      - 形状不对时它会自己改了重做
    image: flow.png            # 先用 take 从别的工具沙箱取过来
    image_caption: 由 mermaid 渲染

  # 强调页：一条全幅色带
  - label: "05 CLOSING"
    headline: 一句话
    highlight: 加第 10 个工具，只写一个 JSON。
    notes: 演讲备注写在这里，不会出现在幻灯片上。
"""
