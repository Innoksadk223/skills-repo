#!/usr/bin/env python3
"""Prompt-translator flow regression checks.

Default (fixture) mode is self-contained:
  - creates a temporary HOME and a synthetic Wiki (verified + pending cards)
  - builds an index with the target skill version in that temporary HOME
  - runs `probe --format pi`, `probe --format json` and `probe --format brief` on fixed control inputs
  - checks brief against JSON for silence, names, domain, full plain, ambiguity and exclusion/avoidance clues
  - never reads or writes the user's real Wiki / cache

Optional `--live` mode runs the query cases against the existing local index in
the real HOME (read-only: probe never builds or writes the index). Use it for a
local before/after comparison, not as the generic check.

Usage:
  python3 skills/prompt-translator/checks/regression.py
  python3 skills/prompt-translator/checks/regression.py --skill-dir <skill-dir>
  python3 skills/prompt-translator/checks/regression.py --live \
      --skill-dir .tmp/translator-flow-audit/baseline/skills/prompt-translator

Exit status: 0 when every case passes, 1 otherwise (2 for harness errors).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import site
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_SKILL_DIR = HERE.parent


# ---------------------------------------------------------------------------
# Synthetic fixture vault
# ---------------------------------------------------------------------------

def _card(path, domain, ctype, subdomain, topic, name, name_en, aliases,
          natural_phrases, status, definition, plain_explain=None):
    return dict(path=path, domain=domain, type=ctype, subdomain=subdomain,
                topic=topic, name=name, name_en=name_en, aliases=aliases,
                natural_phrases=natural_phrases, status=status,
                definition=definition, plain_explain=plain_explain)


FIXTURE_CARDS = [
    _card(
        "前端设计/视差滚动.md", "前端设计", "滚动动效", "滚动与定位", "滚动动效",
        "视差滚动", "Parallax Scrolling",
        ["视差滚动效果", "视差卷动", "滚动视差", "Parallax"],
        ["页面往下滚的时候背景图比文字慢，看起来有景深",
         "页面往下滚时背景比文字慢，有远近层次",
         "想做那种滚动时有立体感、前后层速度不一样的网页",
         "视差滚动效果怎么做"],
        "verified",
        "页面滚动时，近景移动快，远景移动慢。前后层的相对位置随滚动距离变化，让平面画面产生远近层次。",
    ),
    _card(
        "前端设计/滚动吸附.md", "前端设计", "滚动动效", "滚动与定位", "滚动动效",
        "滚动吸附", "Scroll Snap",
        ["scroll-snap", "CSS scroll snap", "滚动吸附效果", "滚动对齐停靠"],
        ["横向滑卡片松手后自动对齐到卡边",
         "轮播滑到一半松手自己吸回整张",
         "滚完总停在卡片中间想让它对齐",
         "滚动吸附怎么用"],
        "verified",
        "滚动或滑动结束后，浏览器自动把内容对齐到预设的停靠位置，让轮播、全屏分页和横向卡片每次都停在整齐的位置。",
        "卡片可以自由滑动，松手后会自动对齐到设好的位置。",
    ),
    _card(
        "前端设计/滚动显现.md", "前端设计", "入场动效", "滚动与定位", "滚动动效",
        "滚动显现", "Scroll Reveal",
        ["滚动出现", "滚动入场动画", "入场显现", "Reveal on Scroll",
         "Scroll-triggered Reveal", "Scroll Reveal Animation"],
        ["往下滚的时候内容慢慢淡入、滑上来",
         "往下翻网页时卡片才一个个慢慢浮出来",
         "元素滚到眼前才出现",
         "页面一滚动，卡片一个个冒出来"],
        "verified",
        "元素滚进视口时，内容通过淡入、上移或展开逐渐出现。动画可以在入屏时触发，也可以跟随滚动进度。",
    ),
    _card(
        "前端设计/滚动驱动动画.md", "前端设计", "滚动动效", "滚动与定位", "滚动动效",
        "滚动驱动动画", "Scroll-driven Animations",
        ["Scroll-driven Animation", "scroll-driven animations",
         "滚动时间线动画", "滚动驱动动效"],
        ["动画进度跟着滚动条走而不是按时间走",
         "滚多少动画走多少",
         "用CSS按滚动位置控制动画",
         "阅读进度条跟着文章读完走满"],
        "verified",
        "动画进度不按时间推进，而是绑定到滚动条位置或元素进入视口的进度上，滚到哪动画就走到哪。",
        "页面滚到哪儿，动画就播到哪儿；手停下来，动画也停。",
    ),
    _card(
        "前端设计/粘性定位.md", "前端设计", "布局方式", "滚动与定位", "定位布局",
        "粘性定位", "Sticky Positioning",
        ["粘性布局", "吸附定位", "吸顶", "吸底", "position: sticky", "Sticky"],
        ["导航栏往下滚到顶就吸住",
         "导航栏滑到屏幕顶端后就停在那里",
         "文章旁边的目录跟着滚，到了顶上就不动了",
         "表格往下滚时表头固定在顶部",
         "侧边栏随页面滚动一段后停住"],
        "verified",
        "元素先随页面滚动，达到指定边距后贴住滚动区边缘，到达所在容器末端时随容器离开。导航栏吸顶、表头固定都可用这种定位。",
    ),
    _card(
        "前端设计/标签页.md", "前端设计", "交互组件", "交互设计", "组件模式",
        "标签页", "Tabs",
        ["Tabs", "Tab 栏", "选项卡", "页签"],
        ["页面上方一排切换不同内容的标签",
         "点一下就换一整块内容", "标签页组件"],
        "verified",
        "一组并列的标签和对应面板，同一时间只显示一个面板，激活某个标签时切换到它的内容。",
    ),
    _card(
        "前端设计/逻辑属性.md", "前端设计", "CSS 特性", "CSS 架构", "逻辑属性",
        "逻辑属性", "CSS Logical Properties",
        ["CSS Logical Properties", "逻辑属性与逻辑值", "Logical Properties", "方向相关属性"],
        ["写成行首而不是左边，好适配阿拉伯语",
         "不受书写方向影响的内边距",
         "逻辑属性是什么"],
        "verified",
        "不按上下左右等物理方向、而按书写方向和文字流向定义间距与尺寸的 CSS 属性与值，如 margin-inline-start、block-size。",
    ),
    _card(
        "前端设计/底部面板.md", "前端设计", "界面模式", "交互设计", "浮层",
        "底部面板", "Bottom Sheet",
        ["Bottom Sheet", "底部弹层", "底部抽屉", "底部弹窗"],
        ["从屏幕底部滑上来的面板", "手机上点分享弹出的那一层", "bottom sheet 是什么"],
        "verified",
        "从屏幕底部滑出、承载次要内容的面板，分标准与模态两种形式。",
    ),
    _card(
        "前端设计/抽屉导航.md", "前端设计", "界面模式", "导航设计", "侧边导航",
        "抽屉导航", "Navigation Drawer",
        ["Navigation Drawer", "抽屉菜单", "侧边抽屉", "抽屉式导航"],
        ["点三横线滑出来的侧边菜单", "手机上的侧边导航", "抽屉式导航是什么"],
        "verified",
        "从屏幕侧边滑出的导航面板，让用户切换不同视图、访问各个目的地。",
    ),
    _card(
        "前端设计/模态弹窗.md", "前端设计", "交互组件", "交互设计", "浮层与弹窗",
        "模态弹窗", "Modal Dialog",
        ["Modal", "Modal Dialog", "模态对话框", "模态框", "模态窗口"],
        ["弹出一个窗口，后面的页面点不了", "必须处理完才能关掉的弹窗", "模态弹窗是什么"],
        "verified",
        "覆盖在主窗口之上的对话框，弹出后背后内容不可交互且通常被遮挡或变暗，直到对话框关闭。",
    ),
    _card(
        "前端设计/弹出层.md", "前端设计", "Web API", "交互设计", "浮层与弹窗",
        "弹出层", "Popover API",
        ["Popover API", "popover", "Popover", "弹出层 API", "HTML popover"],
        ["点按钮弹出一块浮在最上面的内容", "不用写 JS 就能开关的弹出框",
         "点击别处自动收起的浮层", "网页里原生的弹出层属性"],
        "verified",
        "浏览器原生提供的浮层机制，用 popover 属性和相关 HTML 属性或 JavaScript 让内容显示在页面其他内容之上，并处理焦点与关闭行为。",
        "点按钮后，一小块内容浮在页面上方，通常可按 Esc 收起。",
    ),
    _card(
        "前端设计/渐进式披露.md", "前端设计", "交互模式", "交互设计", "信息呈现",
        "渐进式披露", "Progressive Disclosure",
        ["渐进披露", "渐进式呈现", "逐步披露"],
        ["表单太长，先只显示必填项，高级设置点开再看",
         "新用户先看到核心功能，复杂选项收进二级面板",
         "把不常用的设置藏在高级选项里",
         "页面内容太多，先给概要，点链接看详情"],
        "verified",
        "先只展示最重要的少量选项，把高级或低频功能放到二级界面，用户需要时再展开。它能降低学习成本、减少出错，让新手和熟练用户都更快找到所需内容。",
    ),
    _card(
        "前端设计/玻璃拟态.md", "前端设计", "视觉风格", "材质与质感", "玻璃质感",
        "玻璃拟态", "Glassmorphism",
        ["毛玻璃风格", "磨砂玻璃效果", "玻璃态设计", "玻璃拟态风格"],
        ["卡片底下透出模糊的背景，像磨砂玻璃一样",
         "半透明面板后面有模糊的彩色背景",
         "做那种毛玻璃质感的导航栏和弹窗"],
        "verified",
        "用半透明填充、背景模糊、细描边和渐变做出磨砂玻璃质感的界面风格，让面板浮在复杂背景前形成层次与深度。",
    ),
    _card(
        "前端设计/暗色模式.md", "前端设计", "配色模式", "色彩", "配色模式",
        "暗色模式", "Dark Mode",
        ["Dark Mode", "深色模式", "夜间模式", "prefers-color-scheme", "黑暗模式"],
        ["跟着系统切换黑夜白天配色", "手机开了深色模式网页也跟着变黑",
         "用 CSS 判断用户是不是开了暗色", "白天浅色晚上深色的主题"],
        "verified",
        "界面在浅色与深色配色之间切换的主题模式；网页可用 prefers-color-scheme 媒体特性读取用户在系统或浏览器里的明暗偏好并应用对应样式。",
        "把页面换成深色背景、浅色文字，也可以跟着系统切换。",
    ),
    _card(
        "前端设计/磁吸按钮.md", "前端设计", "动效类型", "动效与转场", "交互动效",
        "磁吸按钮", "Magnetic Button",
        ["Magnetic Button", "磁力按钮", "磁铁按钮", "吸附按钮"],
        ["鼠标靠近按钮会往指针方向挪一点的按钮",
         "按钮像磁铁一样被鼠标吸过去", "磁吸按钮怎么做"],
        "verified",
        "鼠标靠近或移过时，按钮跟随指针方向轻微偏移、移开后回弹的按钮动效，常配合阴影或边框动画。",
    ),
    _card(
        "摄影摄像/影像防抖.md", "摄影摄像", "影像稳定技术", "拍摄技术", "稳定性与防抖",
        "影像防抖", "Image Stabilization",
        ["防抖", "图像防抖", "画面防抖", "影像稳定", "相机防抖", "视频防抖"],
        ["拍照手抖怎么办", "晚上手持拍视频怎么不糊",
         "晚上拿手机走路拍视频总是晃，怎么拍清楚",
         "相机防抖有用吗", "机身防抖和镜头防抖有什么区别",
         "五轴防抖是什么", "电子防抖会裁画面吗"],
        "verified",
        "手持拍照或拍视频时，通过移动镜片、传感器或调整电子取景范围来补偿相机晃动，减轻画面抖动和模糊。",
        "手持拍照或拍视频时，画面没那么抖，不容易糊。",
    ),
    _card(
        "摄影摄像/镜头光晕.md", "摄影摄像", "镜头光学", "镜头成像", "光学现象",
        "镜头光晕", "Lens Flare",
        ["Lens Flare", "镜头眩光", "耀斑", "光斑"],
        ["对着太阳拍出现一串光斑", "画面里有彩色的圆形光晕",
         "镜头里出现一条亮线", "逆光时画面发白起雾"],
        "verified",
        "强光在镜头内部发生散射或反射形成的可视伪影，常表现为光斑、光环或画面整体发白，镜片越多越容易出现。",
    ),
    _card(
        "编程/事件防抖.md", "编程", "事件处理策略", "前端事件处理", "高频事件控制",
        "事件防抖", "Debounce",
        ["防抖", "函数防抖", "debounce"],
        ["输入框打字太快，等停下来再发请求",
         "搜索框打字太快，能不能等我打完再查",
         "搜索框联想延迟到用户停止输入后触发",
         "窗口缩放结束后再重新计算布局",
         "按钮连点只执行最后一次"],
        "verified",
        "将短时间内连续触发的事件合并处理。常见做法是每次输入都重新计时，等用户停止打字满指定时间，再发送一次搜索请求。",
        "在输入框连续打字时先不查，停下来一会儿才查一次。",
    ),
    _card(
        "编程/预览环境.md", "编程", "部署环境", "开发环境", "环境划分",
        "预览环境", "Preview Environment",
        ["Preview Environment", "预览部署", "预发布环境", "Preview Deployment"],
        ["上线前先放到链接上让人试的运行环境", "不影响正式站的新版预览",
         "改完先在预览地址给朋友看"],
        "verified",
        "上线前用于部署和测试改动的独立运行环境，可以照常访问和测试，但不会影响正式站点。",
        "上线前先给人试用的那一份，不影响正式站。",
    ),
    _card(
        "美学/光晕美学.md", "美学", "美学风格", "当代数字美学", "光效与材质",
        "光晕美学", "Aura Aesthetic",
        ["Aura Aesthetic", "光晕渐变", "光晕风"],
        ["画面里有一团柔和发光、像能量气场一样向外晕开的彩色光圈",
         "朦胧发亮、带点空灵神秘氛围的渐变光晕海报"],
        "pending",
        "借柔和发光轮廓、模糊光晕色团与朦胧渐变营造空灵能量感的当代数字视觉风格（当前仅线索与社群参考，待补独立权威正文）。",
    ),
    _card(
        "色彩搭配/渐变色带.md", "色彩搭配", "视觉伪影", "色彩", "渐变渲染",
        "渐变色带", "Color Banding",
        ["Color Banding", "Colour Banding", "色带断层", "渐变断层"],
        ["平滑的渐变背景出现一圈一圈的台阶横纹",
         "浅色天空或光晕渐变看起来有明显的色阶断层",
         "渐变过渡不顺滑，像被切成一条条色带"],
        "verified",
        "数字图像中平滑渐变因像素值舍入到有限色阶而出现的台阶状条纹伪影，在 8-bit 浅色或大面积柔雾渐变中尤其明显。",
        "颜色过渡处出现一条条分界线。",
    ),
]


def write_fixture(vault: Path, fillers: int = 300) -> None:
    cards = list(FIXTURE_CARDS)
    # ASCII filler cards raise the corpus size (and thus BM25 IDF) without
    # sharing Chinese query tokens, approximating a general multi-domain wiki
    # instead of a 22-card toy corpus.
    for i in range(1, fillers + 1):
        cards.append(dict(
            path=f"fill/term-{i:03d}.md", domain="填充", type="fill",
            subdomain="fill", topic="fill", name=f"Filler {i:03d}",
            name_en=f"Filler Term {i:03d}", aliases=[f"filler-{i:03d}"],
            natural_phrases=[f"filler phrase {i:03d}"], status="verified",
            definition=f"Filler definition {i:03d} alpha beta gamma delta.",
            plain_explain=None))
    for card in cards:
        path = vault / card["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        fm = [
            "domain: " + json.dumps(card["domain"], ensure_ascii=False),
            "type: " + json.dumps(card["type"], ensure_ascii=False),
            "subdomain: " + json.dumps(card["subdomain"], ensure_ascii=False),
            "topic: " + json.dumps(card["topic"], ensure_ascii=False),
            "name: " + json.dumps(card["name"], ensure_ascii=False),
            "name_en: " + json.dumps(card["name_en"], ensure_ascii=False),
            "aliases: " + json.dumps(card["aliases"], ensure_ascii=False),
            "natural_phrases: " + json.dumps(card["natural_phrases"], ensure_ascii=False),
            "status: " + card["status"],
        ]
        if card.get("plain_explain"):
            fm.append("plain_explain: " + json.dumps(card["plain_explain"], ensure_ascii=False))
        body = (
            f"# {card['name']}（{card['name_en']}）\n\n"
            f"## 定义\n{card['definition']}\n\n"
            f"## 可参考项\n"
            f"- [{card['name']} 参考](https://example.org/{card['name_en'].replace(' ', '-').lower()})\n"
        )
        path.write_text("---\n" + "\n".join(fm) + "\n---\n\n" + body, encoding="utf-8")


# ---------------------------------------------------------------------------
# Semantics helpers
# ---------------------------------------------------------------------------

MEANING_KEYWORDS = {
    "视差滚动": ["近景", "远景", "远近层次", "移动快", "移动慢"],
    "滚动吸附": ["松手", "对齐", "停靠"],
    "滚动显现": ["滚进视口", "淡入", "逐渐出现"],
    "滚动驱动动画": ["滚到哪", "滚动条", "进度", "播到哪"],
    "粘性定位": ["贴住", "容器末端", "指定边距", "吸顶"],
    "标签页": ["并列的标签", "面板", "切换"],
    "逻辑属性": ["书写方向", "文字流向", "物理方向", "间距"],
    "底部面板": ["从屏幕底部滑出", "承载次要内容"],
    "抽屉导航": ["侧边滑出", "导航面板"],
    "模态弹窗": ["对话框", "不可交互", "变暗"],
    "弹出层": ["浮在页面上方", "Esc", "一小块内容", "浮层"],
    "渐进式披露": ["先只展示", "少量选项", "二级界面", "再展开"],
    "玻璃拟态": ["半透明", "背景模糊", "磨砂玻璃"],
    "暗色模式": ["深色背景", "浅色文字", "深色"],
    "磁吸按钮": ["跟随指针", "偏移", "回弹"],
    "影像防抖": ["画面", "抖", "糊"],
    "镜头光晕": ["光斑", "光环", "发白", "强光"],
    "事件防抖": ["先不查", "停下来", "查一次", "连续打字"],
    "预览环境": ["上线前", "试用", "正式站", "独立运行环境"],
    "光晕美学": ["发光", "光晕", "渐变"],
    "渐变色带": ["颜色过渡", "分界线", "色带"],
}

AMB_WORDS = (
    "多义", "歧义", "待确认", "不确定", "还是", "是否", "可能指", "可能是指",
    "需确认", "要确认", "两种", "两个意思", "哪种", "哪一个", "澄清",
)
EXCLUSION_WORDS = ("排除", "避免", "不要", "不包含", "禁用", "取消", "不做", "禁止")


def parse_brief_output(text: str) -> dict:
    """Parse --format brief lines into names/domain/plain/ambiguity/clues."""
    info = dict(candidates=[], names=[], ambiguous=False,
                excluded=[], avoided=[])
    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(("- ", "* ", "• ")):
            body = s[2:].strip() if s.startswith("- ") else s[1:].strip()
            m = re.search(r"[：:]", body)
            if m:
                head = body[:m.start()].strip()
                plain = body[m.end():].strip()
            else:
                head, plain = body, ""
            parts = [p.strip() for p in head.split("｜")]
            if len(parts) == 1 and "|" in head:
                parts = [p.strip() for p in head.split("|")]
            name = parts[0] if parts else ""
            domain = parts[1] if len(parts) > 1 else ""
            if name:
                info["candidates"].append(dict(
                    name=name, domain=domain,
                    plain=" ".join(plain.split())))
                info["names"].append(name)
            continue
        m = re.match(r"^(整体多义|多义)\s*[：:]\s*(.*)$", s)
        if m:
            info["ambiguous"] = m.group(2).strip() in ("是", "true", "True", "1", "yes")
            continue
        if "排除" in s and ("线索" in s or s.startswith("排除")):
            val = re.split(r"[：:]", s, 1)[1] if re.search(r"[：:]", s) else ""
            info["excluded"] = [x.strip() for x in re.split(r"[、,，]", val) if x.strip()]
            continue
        if "避免" in s and ("线索" in s or s.startswith("避免")):
            val = re.split(r"[：:]", s, 1)[1] if re.search(r"[：:]", s) else ""
            info["avoided"] = [x.strip() for x in re.split(r"[、,，]", val) if x.strip()]
            continue
    return info


class Observed:
    def __init__(self, query: str, pi: str, js: dict, pi_rc: int, js_rc: int,
                 pi_err: str = "", js_err: str = "", pi_dur: float = 0.0,
                 brief: dict | None = None):
        self.query = query
        self.pi = pi.strip()
        self.js = js if isinstance(js, dict) else {}
        self.pi_rc = pi_rc
        self.js_rc = js_rc
        self.pi_err = pi_err
        self.js_err = js_err
        self.pi_dur = pi_dur
        b = brief if isinstance(brief, dict) else {}
        self.brief = str(b.get("out", "") or "").strip()
        self.brief_rc = int(b.get("rc", 0) or 0)
        self.brief_err = str(b.get("err", "") or "")
        self.brief_dur = float(b.get("dur", 0.0) or 0.0)
        self.brief_parsed = parse_brief_output(self.brief)
        cands = self.js.get("candidates")
        self.cands = [c for c in cands if isinstance(c, dict)] if isinstance(cands, list) else []
        self.names = [str(c.get("name")) for c in self.cands if c.get("name")]
        self.ambiguous = bool(self.js.get("ambiguous"))
        self.excluded = [str(x) for x in (self.js.get("excluded") or [])]
        self.avoided = [str(x) for x in (self.js.get("avoided") or [])]
        self.hints = [str(x) for x in (self.js.get("hints") or [])]

    def candidate(self, name: str):
        for c in self.cands:
            if c.get("name") == name:
                return c
        return None

    def lines_with(self, name: str):
        return [ln.strip() for ln in self.pi.splitlines() if name in ln]

    def mentioned(self, name: str) -> bool:
        return name in self.names or name in self.pi

    def candidate_bullets(self):
        out = []
        for ln in self.pi.splitlines():
            s = ln.strip()
            if s.startswith(("-", "*", "•")) and not s.startswith("---"):
                out.append(s)
        return out

    def confirm_signal_for(self, name: str | None = None) -> bool:
        if self.ambiguous:
            return True
        if name:
            c = self.candidate(name)
            if c and str(c.get("action", "")).lower() in ("confirm", "ask", "question"):
                return True
            for ln in self.lines_with(name):
                if any(w in ln for w in AMB_WORDS):
                    return True
            return False
        if any(str(c.get("action", "")).lower() in ("confirm", "ask", "question") for c in self.cands):
            return True
        return any(any(w in ln for w in AMB_WORDS) for ln in self.candidate_bullets())

    def has_meaning(self, name: str) -> bool:
        keys = MEANING_KEYWORDS.get(name, [])
        return any(k in self.pi for k in keys)

    def exclusion_visible(self, name: str) -> bool:
        if name in self.excluded or name in self.avoided:
            return True
        lines = self.lines_with(name)
        return bool(lines) and all(any(w in ln for w in EXCLUSION_WORDS) for ln in lines)

    def no_candidates(self) -> bool:
        return not self.names and not self.cands


class Checker:
    """Collects failure strings for one Observed result."""

    def __init__(self, obs: Observed):
        self.o = obs
        self.errs: list[str] = []

    def err(self, msg: str):
        self.errs.append(msg)

    def require_present(self, names, meaning=True):
        for name in names:
            if not self.o.mentioned(name):
                self.err(f"缺少候选/提及 {name}")
            elif meaning and not self.o.has_meaning(name):
                self.err(f"提到 {name} 但没有白话释义")

    def forbid(self, names, allow_excluded=True):
        for name in names:
            if name in self.o.names:
                self.err(f"出现无关/错误候选 {name}")
            elif name in self.o.pi and not (allow_excluded and self.o.exclusion_visible(name)):
                self.err(f"Pi 块中出现无关/错误项 {name}")

    def not_question(self):
        if self.o.ambiguous:
            self.err("JSON ambiguous=true（过度追问）")
        elif self.o.confirm_signal_for():
            self.err("候选项带待确认/多义/问句信号（过度追问）")

    def needs_question(self, names=()):
        if names:
            if not any(self.o.confirm_signal_for(n) for n in names):
                self.err("缺少歧义/待确认/白话问句信号: " + ",".join(names))
        elif not self.o.confirm_signal_for():
            self.err("缺少歧义/待确认/白话问句信号")

    def excluded(self, names):
        for name in names:
            if name in self.o.names:
                self.err(f"被禁止的术语仍作为候选: {name}")
            if not self.o.exclusion_visible(name):
                self.err(f"看不到排除信息: {name}")

    def quiet(self):
        if self.o.pi and self.o.pi.strip() not in ("{}", "[]"):
            self.err("应静默跳过但 pi 输出非空: " + self.o.pi[:80].replace("\n", " / "))
        if not self.o.no_candidates():
            self.err("应静默跳过却返回候选: " + ",".join(self.o.names))

    def brief_errors(self):
        """Check --format brief against the same query's JSON result."""
        o = self.o
        b = o.brief_parsed
        errs = []
        json_has_content = bool(o.names or o.excluded or o.avoided)
        if not json_has_content:
            raw = o.brief.strip()
            if raw not in ("", "{}", "[]"):
                errs.append("brief 应静默但输出非空: " + raw[:80].replace("\n", " / "))
            if b["names"] or b["excluded"] or b["avoided"] or b["ambiguous"]:
                errs.append("brief 静默时仍含候选/线索")
            return errs
        j_names = list(o.names)
        b_names = list(b["names"])
        if sorted(b_names) != sorted(j_names) or len(b_names) != len(j_names):
            missing = [n for n in j_names if n not in b_names]
            extra = [n for n in b_names if n not in j_names]
            errs.append(f"brief 候选名与 JSON 不一致: 缺={missing} 多={extra}")
        bmap = {c["name"]: c for c in b["candidates"]}
        for c in o.cands:
            name = str(c.get("name") or "")
            bc = bmap.get(name)
            if bc is None:
                continue
            j_domain = " ".join(str(c.get("domain") or "").split())
            b_domain = " ".join(str(bc.get("domain") or "").split())
            if b_domain != j_domain:
                errs.append(f"brief 领域不一致 {name}: JSON={j_domain!r} brief={b_domain!r}")
            j_plain = " ".join(str(c.get("plain") or "").split())
            b_plain = " ".join(str(bc.get("plain") or "").split())
            if b_plain != j_plain:
                errs.append(
                    f"brief 完整白话与 JSON 不一致 {name}: "
                    f"JSON长度={len(j_plain)} brief长度={len(b_plain)}")
        if bool(b["ambiguous"]) != bool(o.ambiguous):
            errs.append(f"brief 多义信号与 JSON 不一致: JSON={o.ambiguous} brief={b['ambiguous']}")
        j_ex = [" ".join(str(x).split()) for x in o.excluded if str(x).strip()]
        b_ex = [" ".join(str(x).split()) for x in b["excluded"] if str(x).strip()]
        if j_ex != b_ex:
            errs.append(f"brief 排除线索与 JSON 不一致: JSON={j_ex} brief={b_ex}")
        j_av = [" ".join(str(x).split()) for x in o.avoided if str(x).strip()]
        b_av = [" ".join(str(x).split()) for x in b["avoided"] if str(x).strip()]
        if j_av != b_av:
            errs.append(f"brief 避免线索与 JSON 不一致: JSON={j_av} brief={b_av}")
        return errs

    def clean_errors(self):
        if self.o.pi_rc != 0 or self.o.js_rc != 0:
            self.err(f"退出码异常 pi={self.o.pi_rc} json={self.o.js_rc}")
        if self.o.brief_rc != 0:
            self.err(f"brief 退出码异常 {self.o.brief_rc}")
        for label, text in (("pi", self.o.pi), ("json", self.o.js_err),
                            ("brief", self.o.brief + "\n" + self.o.brief_err)):
            if "Traceback" in text or "SyntaxError" in text:
                self.err(f"{label} 输出含异常栈")
        self.errs.extend(self.brief_errors())


# ---------------------------------------------------------------------------
# Case definitions
# ---------------------------------------------------------------------------

CLEAR_CASES = []


def _clear(cid, query, required, forbidden=(), require_meaning=True,
           require_question=False):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        c.require_present(required, meaning=require_meaning)
        c.forbid(forbidden)
        if require_question:
            c.needs_question(list(required))
        else:
            c.not_question()
        return c.errs
    return dict(id=cid, category="过度追问" if not require_question else "漏问",
                query=query, check=check)


def _wrong(cid, query, forbidden):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        c.forbid(forbidden)
        return c.errs
    return dict(id=cid, category="误匹配", query=query, check=check)


def _amb(cid, query, all_of=(), any_group=(), min_group=1, forbidden=(),
         question_names=(), signal_any_group=False):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        c.require_present(all_of)
        if any_group:
            hits = [n for n in any_group if o.mentioned(n)]
            if len(hits) < min_group:
                c.err(f"相关候选不足: 需至少{min_group}个来自 {any_group}，实际 {hits}")
            if signal_any_group and hits:
                if not any(o.confirm_signal_for(n) for n in hits):
                    c.err("相关候选未出现歧义/待确认/问句信号: " + ",".join(hits))
            for n in hits:
                if not o.has_meaning(n):
                    c.err(f"提到 {n} 但没有白话释义")
        c.forbid(forbidden)
        if question_names:
            c.needs_question(list(question_names))
        elif not signal_any_group:
            c.needs_question()
        return c.errs
    return dict(id=cid, category="漏问", query=query, check=check)


def _neg(cid, query, required=(), forbidden=(), excluded=(), not_question=True,
         require_meaning=True):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        if required:
            c.require_present(required, meaning=require_meaning)
        if excluded:
            c.excluded(excluded)
        c.forbid(forbidden)
        if not_question:
            c.not_question()
        return c.errs
    return dict(id=cid, category="否定", query=query, check=check)


def _multi(cid, query, required=(), forbidden=(), not_question=True):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        c.require_present(required)
        c.forbid(forbidden)
        if not_question:
            c.not_question()
        return c.errs
    return dict(id=cid, category="多意图", query=query, check=check)


def _skip(cid, query, forbidden=(), must_not_contain=()):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        c.quiet()
        for name in forbidden:
            if name in o.pi:
                c.err(f"跳过输入却提到 {name}")
        for text in must_not_contain:
            if text in o.pi:
                c.err(f"跳过输入却包含 {text}")
        return c.errs
    return dict(id=cid, category="跳过", query=query, check=check)


def _meaning(cid, query, required, forbidden=(), not_question=True):
    def check(o: Observed):
        c = Checker(o)
        c.clean_errors()
        c.require_present(required, meaning=True)
        c.forbid(forbidden)
        if not_question:
            c.not_question()
        return c.errs
    return dict(id=cid, category="含义必达", query=query, check=check)


LONG_FILLER = (
    "这是一段用于测试超长请求的页面需求说明我们希望页面顶部有导航栏中间是内容区"
    "右侧是筛选栏底部是页脚整体风格干净克制文字清楚按钮好点图片加载不跳动卡片圆角"
    "阴影很浅颜色统一排版整齐并且适配手机屏幕"
)
LONG_QUERY = LONG_FILLER * 5 + "搜索框停手半秒再查"
LONG_CLAUSE_QUERY = (
    "页面顶部有导航，中间是内容，右侧是筛选，底部是页脚，卡片圆角，文字灰色，"
    "间距统一，图标线性，按钮蓝色，标题加粗，图片圆角，阴影很浅，边框很细，"
    "搜索框停手半秒再查"
)


def build_query_cases():
    cases = []

    # --- 清楚 / 不过度追问 ---
    cases.append(_clear(
        "clear-01", "滚动时背景慢、前景快，有远近层次",
        required=["视差滚动"], forbidden=["滚动吸附", "滚动显现", "滚动驱动动画"]))
    cases.append(_meaning(
        "clear-02", "搜索框停手半秒再查",
        required=["事件防抖"], forbidden=["影像防抖"]))
    cases.append(_clear(
        "clear-03", "搜索框打字太快，能不能等我打完再查",
        required=["事件防抖"], forbidden=["影像防抖"]))
    cases.append(_clear(
        "clear-04", "往下滚动时卡片一个个浮出来",
        required=["滚动显现"], forbidden=["视差滚动", "滚动驱动动画"]))
    cases.append(_meaning(
        "clear-05", "做个网页，滚动时背景比文字慢，搜索框等打完再查",
        required=["视差滚动", "事件防抖"], forbidden=["影像防抖", "滚动显现"]))
    cases.append(_meaning(
        "mean-01", "半透明面板后面有模糊的彩色背景",
        required=["玻璃拟态"], forbidden=["标签页"]))
    cases.append(_meaning(
        "mean-02", "滚完总停在卡片中间想让它对齐",
        required=["滚动吸附"], forbidden=["滚动显现", "粘性定位"]))
    cases.append(_meaning(
        "mean-03", "卡片底下透出模糊的背景，像磨砂玻璃一样",
        required=["玻璃拟态"], forbidden=["底部面板"]))

    # --- 多义必问 / 漏问 ---
    cases.append(_amb(
        "amb-01", "做个防抖", all_of=["事件防抖", "影像防抖"],
        question_names=[]))
    cases.append(_amb(
        "amb-02", "给网页加时差滚动和防抖",
        all_of=["事件防抖", "影像防抖"],
        question_names=["事件防抖", "影像防抖"]))
    # amb-02 should require the 防抖 pair to be ambiguous, not merely present.
    def amb02_check(o: Observed, base=cases[-1]["check"]):
        errs = base(o)
        if not (o.confirm_signal_for("事件防抖") or o.confirm_signal_for("影像防抖")):
            errs.append("共享别名「防抖」未触发歧义/待确认信号")
        return errs
    cases[-1]["check"] = amb02_check

    cases.append(_amb(
        "amb-03", "加个滚动动画",
        any_group=["滚动驱动动画", "滚动显现", "视差滚动"], min_group=1,
        signal_any_group=True))
    cases.append(_amb(
        "amb-04", "滚动的时候加点动画",
        any_group=["滚动驱动动画", "滚动显现", "视差滚动"], min_group=1,
        signal_any_group=True))
    cases.append(_amb(
        "amb-05", "加个滚动效果",
        any_group=["视差滚动", "滚动吸附", "滚动显现", "滚动驱动动画"],
        min_group=1, signal_any_group=True))
    cases.append(_amb(
        "amb-06", "做个吸附效果",
        any_group=["滚动吸附", "粘性定位", "磁吸按钮"],
        min_group=1, signal_any_group=True))
    cases.append(_amb(
        "amb-07", "做个弹窗",
        any_group=["模态弹窗", "底部面板", "弹出层"],
        min_group=1, signal_any_group=True))
    cases.append(_clear(
        "amb-08", "滚一下切一屏吸住", required=["滚动吸附"],
        forbidden=["滚动显现", "视差滚动"], require_question=True))

    # --- 误匹配 / 没查到不猜 ---
    cases.append(_wrong("mis-01", "让文字从左边飞进来", ["逻辑属性"]))
    cases.append(_wrong("mis-02", "让图片能放大预览", ["预览环境"]))
    cases.append(_wrong("mis-03", "做个让用户觉得高级的页面", ["渐进式披露"]))
    cases.append(_wrong("mis-04", "浏览器标签页加个小图标", ["标签页"]))
    cases.append(_wrong("mis-05", "页面出现一道彩虹", ["镜头光晕", "渐变色带"]))
    cases.append(_wrong("mis-06", "做个会呼吸的按钮", ["磁吸按钮"]))

    # --- 否定 ---
    cases.append(_neg("neg-01", "不要视差滚动", excluded=["视差滚动"]))
    cases.append(_neg(
        "neg-02", "不要视差滚动，只要滚到下一屏自动停住",
        required=["滚动吸附"], forbidden=["滚动显现"], excluded=["视差滚动"]))
    cases.append(_neg(
        "neg-03", "用视差滚动，但手机上不要动",
        required=["视差滚动"], forbidden=["底部面板", "抽屉导航"]))
    cases.append(_neg(
        "neg-04", "做个防抖，不要影像防抖",
        required=["事件防抖"], excluded=["影像防抖"], forbidden=["影像防抖"]))
    cases.append(_neg(
        "neg-05", "不要影像防抖，只要输入框停手再查",
        required=["事件防抖"], excluded=["影像防抖"], forbidden=["影像防抖"]))
    cases.append(_neg(
        "neg-06", "避免出现视差滚动", excluded=["视差滚动"]))

    # --- 多意图 ---
    cases.append(_multi(
        "multi-01", "深色模式，毛玻璃卡片，还要滚动吸附",
        required=["暗色模式", "玻璃拟态", "滚动吸附"],
        forbidden=["底部面板", "标签页"]))
    cases.append(_multi(
        "multi-02", "深色模式和毛玻璃卡片",
        required=["暗色模式", "玻璃拟态"], forbidden=["底部面板"]))
    cases.append(_multi(
        "multi-03", "往下滚的时候内容慢慢淡入，再加横向滑卡片松手自动对齐",
        required=["滚动显现", "滚动吸附"], forbidden=["视差滚动"]))

    # --- 跳过 ---
    cases.append(_skip("skip-01", "视差滚动是什么？", forbidden=["视差滚动"]))
    cases.append(_skip("skip-02", "原样输出：时差滚动", forbidden=["视差滚动"]))
    cases.append(_skip("skip-03", "帮我润色这句话：搜索框停手半秒再查",
                       forbidden=["事件防抖"]))
    cases.append(_skip("skip-04", "嗯", forbidden=["事件防抖"]))
    cases.append(_skip("skip-05", "今天天气真不错",
                       forbidden=["视差滚动", "事件防抖"]))
    cases.append(_skip("skip-06", "光晕美学", forbidden=["光晕美学"]))
    cases.append(_clear(
        "skip-07", "帮我写个暗色模式", required=["暗色模式"],
        forbidden=["光晕美学"], require_question=False))

    # --- 长句 ---
    cases.append(_clear(
        "long-01", LONG_QUERY, required=["事件防抖"],
        forbidden=["影像防抖"], require_question=False))
    cases.append(_clear(
        "long-02", LONG_CLAUSE_QUERY, required=["事件防抖"],
        forbidden=["影像防抖"], require_question=False))

    # Categories for long cases are overwritten below.
    for q in cases:
        if q["id"].startswith("long-"):
            q["category"] = "长句"
    for q in cases:
        if q["id"] == "clear-02":
            q["category"] = "含义必达"
    return cases


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _isolated_env(home: Path) -> dict:
    """HOME is isolated for cache separation; keep the real user site for yaml/pypinyin."""
    env = os.environ.copy()
    real_site = site.getusersitepackages()
    parts = [p for p in [real_site, env.get("PYTHONPATH", "")] if p]
    env["HOME"] = str(home)
    env.pop("KNOWLEDGE_WIKI_DIR", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if parts:
        env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


class Runner:
    def __init__(self, skill_dir: Path, live: bool = False):
        self.skill_dir = Path(skill_dir).resolve()
        self.tool = self.skill_dir / "scripts" / "translator_tool.py"
        if not self.tool.is_file():
            raise FileNotFoundError(self.tool)
        self.live = live
        self.tmp = None
        if live:
            self.home = Path.home()
            self.env = os.environ.copy()
            self.env["PYTHONDONTWRITEBYTECODE"] = "1"
            self.vault_args = []
        else:
            self.tmp = tempfile.TemporaryDirectory(prefix="pt-regression-")
            root = Path(self.tmp.name)
            self.home = root / "home"
            self.home.mkdir()
            self.vault = root / "wiki"
            write_fixture(self.vault)
            self.env = _isolated_env(self.home)
            self.vault_args = ["--vault", str(self.vault)]
            self._build_index()

    def _build_index(self):
        cmd = [sys.executable, str(self.tool), "search", "视差滚动",
               "--reindex", "--json"] + self.vault_args
        r = subprocess.run(cmd, env=self.env, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise RuntimeError("fixture index build failed: " + (r.stderr or r.stdout)[:500])
        cache = self.cache_file()
        if not cache.is_file():
            raise RuntimeError("fixture index not created at " + str(cache))

    def cache_file(self):
        root = self.vault.resolve() if not self.live else (
            Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/Knowledge-Wiki").resolve()
        base = self.home / ".cache" / "prompt-translator" / "index.sqlite3"
        if self.live:
            return base
        tag = hashlib.sha1(str(root).encode("utf-8")).hexdigest()[:10]
        return base.with_name("index-%s.sqlite3" % tag)

    def probe(self, query: str, fmt: str, *, env=None, vault_args=None,
              stdin_text=None, timeout=20):
        cmd = [sys.executable, str(self.tool), "probe", "--format", fmt]
        if query is not None:
            cmd += ["--query", query]
        va = self.vault_args if vault_args is None else vault_args
        cmd += va
        t0 = time.monotonic()
        try:
            r = subprocess.run(
                cmd, env=env or self.env, input=stdin_text,
                capture_output=True, text=True, timeout=timeout,
                stdin=subprocess.DEVNULL if stdin_text is None else None,
            )
            return dict(rc=r.returncode, out=r.stdout, err=r.stderr,
                        dur=time.monotonic() - t0)
        except subprocess.TimeoutExpired:
            return dict(rc=-9, out="", err="TIMEOUT", dur=time.monotonic() - t0)

    def observe(self, query: str) -> Observed:
        pi = self.probe(query, "pi")
        js = self.probe(query, "json")
        brief = self.probe(query, "brief")
        try:
            parsed = json.loads(js["out"]) if js["out"].strip() else {}
        except ValueError:
            parsed = {}
        return Observed(query, pi["out"], parsed, pi["rc"], js["rc"],
                        pi_err=pi["err"], js_err=js["out"] + js["err"],
                        pi_dur=pi["dur"], brief=brief)

    def close(self):
        if self.tmp:
            self.tmp.cleanup()


def offline_cases(runner: Runner):
    """Failure-mode checks that do not rely on any prebuilt index."""
    cases = []
    tmp = tempfile.TemporaryDirectory(prefix="pt-offline-")
    base = Path(tmp.name)
    vault = base / "wiki"
    write_fixture(vault, fillers=0)
    home = base / "home"
    home.mkdir()
    env = _isolated_env(home)
    va = ["--vault", str(vault)]

    def result_ok(r):
        errs = []
        if r["rc"] != 0:
            errs.append(f"退出码 {r['rc']}（应 0 静默退回）")
        if "Traceback" in (r["out"] + r["err"]):
            errs.append("输出含 Traceback")
        txt = r["out"].strip()
        if txt not in ("", "{}"):
            errs.append("无索引时不应输出提示块: " + txt[:80])
        return errs

    def brief_silent_ok(r):
        errs = []
        if r["rc"] != 0:
            errs.append(f"brief 退出码 {r['rc']}（应 0 静默退回）")
        if "Traceback" in (r["out"] + r["err"]) or "SyntaxError" in (r["out"] + r["err"]):
            errs.append("brief 输出含 Traceback")
        if r["out"].strip() != "":
            errs.append("brief 无结果/坏输入应静默无输出: " + r["out"][:80])
        return errs

    def c_missing_cache():
        r = runner.probe("搜索框停手半秒再查", "pi", env=env, vault_args=va)
        errs = result_ok(r)
        errs += brief_silent_ok(runner.probe("搜索框停手半秒再查", "brief", env=env, vault_args=va))
        return errs
    cases.append(dict(id="offline-01", category="离线失败",
                      query="(无索引缓存)", check=lambda o: [],
                      offline=c_missing_cache))

    def c_corrupt_cache():
        cache_dir = home / ".cache" / "prompt-translator"
        cache_dir.mkdir(parents=True, exist_ok=True)
        tag = hashlib.sha1(str(vault.resolve()).encode("utf-8")).hexdigest()[:10]
        (cache_dir / f"index-{tag}.sqlite3").write_bytes(b"not a sqlite database")
        r = runner.probe("搜索框停手半秒再查", "pi", env=env, vault_args=va)
        errs = result_ok(r)
        errs += brief_silent_ok(runner.probe("搜索框停手半秒再查", "brief", env=env, vault_args=va))
        return errs
    cases.append(dict(id="offline-02", category="离线失败",
                      query="(损坏索引)", check=lambda o: [],
                      offline=c_corrupt_cache))

    def c_missing_vault():
        r = runner.probe("搜索框停手半秒再查", "pi", env=env,
                         vault_args=["--vault", str(base / "missing-vault")])
        errs = result_ok(r)
        errs += brief_silent_ok(runner.probe(
            "搜索框停手半秒再查", "brief", env=env,
            vault_args=["--vault", str(base / "missing-vault")]))
        return errs
    cases.append(dict(id="offline-03", category="离线失败",
                      query="(知识库路径不存在)", check=lambda o: [],
                      offline=c_missing_vault))

    def c_bad_stdin():
        r = runner.probe(None, "pi", env=env, vault_args=va, stdin_text="not json")
        errs = []
        if r["rc"] != 0:
            errs.append(f"退出码 {r['rc']}（应 0）")
        if "Traceback" in (r["out"] + r["err"]):
            errs.append("输出含 Traceback")
        if r["out"].strip() not in ("", "{}"):
            errs.append("坏 stdin 不应产生提示块: " + r["out"][:80])
        errs += brief_silent_ok(runner.probe(
            None, "brief", env=env, vault_args=va, stdin_text="not json"))
        return errs
    cases.append(dict(id="offline-04", category="离线失败",
                      query="(stdin 非 JSON)", check=lambda o: [],
                      offline=c_bad_stdin))
    return tmp, cases


def main(argv=None):
    ap = argparse.ArgumentParser(description="Prompt-translator flow regression checks")
    ap.add_argument("--skill-dir", default=str(DEFAULT_SKILL_DIR),
                    help="skill directory containing scripts/translator_tool.py")
    ap.add_argument("--live", action="store_true",
                    help="run query cases against the real local read-only index")
    ap.add_argument("--json-out", default="", help="write machine-readable results")
    ap.add_argument("--md-out", default="", help="write a markdown report")
    ap.add_argument("--only", default="", help="comma separated case ids")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    skill_dir = Path(args.skill_dir).expanduser().resolve()
    try:
        runner = Runner(skill_dir, live=args.live)
    except Exception as exc:
        print(f"HARNESS ERROR: {exc}", file=sys.stderr)
        return 2

    only = {x.strip() for x in args.only.split(",") if x.strip()}
    query_cases = build_query_cases()
    if only:
        query_cases = [c for c in query_cases if c["id"] in only]

    results = []
    t_start = time.monotonic()
    for case in query_cases:
        obs = runner.observe(case["query"])
        errs = case["check"](obs)
        results.append(dict(
            id=case["id"], category=case["category"], query=case["query"],
            ok=not errs, errors=errs,
            pi=obs.pi[:600], json_names=obs.names,
            ambiguous=obs.ambiguous, excluded=obs.excluded,
            duration_ms=round(obs.pi_dur * 1000, 1),
        ))
        mark = "PASS" if not errs else "FAIL"
        print(f"[{mark}] {case['id']} ({case['category']}) {case['query'][:48]}")
        if errs:
            for e in errs:
                print("       - " + e)
        if args.verbose and obs.pi:
            print("       pi: " + obs.pi.replace("\n", " | ")[:300])

    offline_tmp = None
    if not args.live and not only:
        offline_tmp, off_cases = offline_cases(runner)
        for case in off_cases:
            errs = case["offline"]()
            results.append(dict(
                id=case["id"], category=case["category"], query=case["query"],
                ok=not errs, errors=errs, pi="", json_names=[],
                ambiguous=False, excluded=[], duration_ms=0.0,
            ))
            mark = "PASS" if not errs else "FAIL"
            print(f"[{mark}] {case['id']} ({case['category']}) {case['query']}")
            for e in errs:
                print("       - " + e)
        offline_tmp.cleanup()

    elapsed = time.monotonic() - t_start
    by_cat = {}
    for r in results:
        d = by_cat.setdefault(r["category"], dict(total=0, passed=0))
        d["total"] += 1
        d["passed"] += 1 if r["ok"] else 0
    passed = sum(1 for r in results if r["ok"])
    total = len(results)
    summary = dict(
        tool=str(runner.tool), mode="live" if args.live else "fixture",
        total=total, passed=passed, failed=total - passed,
        by_category=by_cat, elapsed_s=round(elapsed, 1),
    )
    print("\nSUMMARY " + json.dumps(summary, ensure_ascii=False))
    for cat in sorted(by_cat):
        d = by_cat[cat]
        print(f"  {cat}: {d['passed']}/{d['total']}")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(dict(summary=summary, results=results),
                                  ensure_ascii=False, indent=2), encoding="utf-8")
    if args.md_out:
        out = Path(args.md_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# prompt-translator 流程回归（{summary['mode']}）",
            "",
            f"- 被测脚本：`{summary['tool']}`",
            f"- 方式：{'真实只读索引本机对照' if args.live else '内置合成 Wiki 夹具（临时 HOME，不读写真实库）'}",
            f"- 合计：**{passed}/{total} 通过**（{total - passed} 项失败），耗时 {elapsed:.1f}s",
            "",
            "| 类别 | 通过/总数 |",
            "|---|---|",
        ]
        for cat in sorted(by_cat):
            d = by_cat[cat]
            lines.append(f"| {cat} | {d['passed']}/{d['total']} |")
        lines += ["", "| 用例 | 类别 | 结果 | 输入 | 失败原因 / 摘要 |", "|---|---|---|---|---|"]
        for r in results:
            pi_excerpt = r["pi"].replace("\n", " ").replace("|", "/")[:140]
            reason = "; ".join(r["errors"]) if r["errors"] else (
                "ok; " + pi_excerpt if pi_excerpt else "ok")
            reason = reason.replace("|", "/")
            q = r["query"].replace("\n", " ").replace("|", "/")
            if len(q) > 56:
                q = q[:56] + "…"
            lines.append(f"| {r['id']} | {r['category']} | {'PASS' if r['ok'] else 'FAIL'} | {q} | {reason} |")
        lines.append("")
        out.write_text("\n".join(lines), encoding="utf-8")

    runner.close()
    return 0 if total == passed else 1


if __name__ == "__main__":
    sys.exit(main())
