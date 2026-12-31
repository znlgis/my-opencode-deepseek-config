# -*- coding: utf-8 -*-
"""scriptjudge.py — 生成前剧本四维对抗评审（节奏 / 口语 / 新鲜度 / 结构），只出结论与改写建议，**绝不自动改稿**。

定位
----
在 propose（花钱采样设计）之前，对 film.json 的 lines 做一轮确定性、可解释的规则审查：
  * rhythm     节奏：开场钩子（第一句是否抓人 / 是否被寒暄或背景铺垫拖住）、句长与信息密度、前 2 句是否直接抛出主题；
  * colloquial 口语：套话/演讲稿腔（"大家好""今天给大家介绍""接下来我们来看"等）与书面连接词堆叠；
  * freshness  新鲜度："最近/刷屏/刚刚/2024年" 等时效锚点与未经验证的断言词（最好/第一/唯一/绝对），提示补出处或去绝对化；
  * structure  结构：hook 开场 / outro 收尾、重复句、句数过少/过多、章节跳号或缺失、每句字数与字幕上限提示。

设计原则（clean-room，仅借思路，规则全部自写）
----------------------------------------------
  1) **只建议不改稿**：输出 findings + rewrite_suggestions + confidence；原 film.json 一个字节都不写（applied 恒为 false）；
     改写由作者或人决定；review 类评委只作 adversarial 提醒，不替代确定性门禁。
  2) **确定性规则优先**：同输入同输出（不打分随机数、不联网、不调用模型）；规则 id 稳定可判，便于测试与台账引用。
  3) **默认 advisory**：CLI 退出码 0（除非显式 --strict）；propose.py 集成也默认只提示不阻断。
  4) **可选 LLM 记录**（--llm-record）：只接受**离线 JSON 记录**（外部/人工或代理用 llmroute 调模型后落盘的评审结论），
     本脚本不调用任何模型/网络。记录必须带 schema + model + at + findings；脚本会把记录并入结果但**永远不当作门禁依据**，
     也不替代规则结论（标 source="llm" 与 source="rule" 区分）。

用法
----
    python scriptjudge.py --script film.json
    python scriptjudge.py --script film.json --json
    python scriptjudge.py --script film.json --json --out work/script-judge.json
    python scriptjudge.py --script film.json --strict          # 有 high 级发现时退出码 1（可选严格模式）
    python scriptjudge.py --selftest

退出码：0 = 完成评审（默认仅建议）；1 = --strict 且有 high 级发现；2 = 输入错误（缺/坏 film.json、无 lines）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

JUDGE_SCHEMA = 1

# 维度顺序固定（输出与汇总都按这个顺序，测试/台账稳定）。
DIMENSIONS = ("rhythm", "colloquial", "freshness", "structure")
DIMENSION_TITLES = {
    "rhythm": "节奏官（开场钩子 / 句长与信息密度）",
    "colloquial": "口语官（演讲腔 / 套话 / 书面连接词）",
    "freshness": "新鲜度官（时效锚点 / 绝对化断言 / 陈词）",
    "structure": "结构官（hook·outro / 章节 / 重复 / 字幕长度）",
}

# 口语官一票否决档："大家好"、"今天给大家介绍" 等开场寒暄（与规则 id 绑定，见 references/script-judge.md）。
BANNED_OPENERS = (
    ("greeting_dajiahao", r"^\s*(?:大家好|各位观众|各位朋友|朋友们好|哈喽(?:大家|各位)?|hello\s*(?:everyone|guys)?)",
     "开场不要用「大家好」这类寒暄：第一句直接抛冲突/问题/反常识结论"),
    ("intro_today_introduce", r"(?:今天|本期|这次)\s*(?:给大家|跟大家|我来|带大家)?\s*(?:介绍|分享|讲讲|聊聊|说说)",
     "「今天给大家介绍」是典型演讲腔：删掉预告句，直接说清本集要解决的具体问题"),
    ("subscribe_please", r"(?:欢迎|记得|别忘|请)\s*(?:点赞|关注|转发|收藏|订阅|一键三连)",
     "「点赞关注」类结尾套话挪到片尾或删掉，别占开场的钩子位置"),
)

# 书面/演讲腔词表：命中每一处记 low/warn，命中 >= 2 处升级 medium。
TEMPLATE_PHRASES = (
    "接下来我们来看", "让我们一起来看看", "话不多说", "众所周知", "总而言之", "综上所述",
    "首先", "其次", "最后", "一方面", "另一方面", "值得注意的是", "不难发现", "由此可见",
    "在这个快节奏的时代", "随着科技的发展", "在这个信息爆炸的时代",
)

# 新鲜度：时效锚点（提示核对/加时间限定）+ 绝对化断言（提示补出处或去绝对化）。
FRESHNESS_TIME_PATTERNS = (
    ("time_recent", r"(?:最近|近期|近日|刚刚|上周|昨天|今年|去年|明年|当前|目前|如今|现在[，,]?)\s*[^。！？]{0,16}",
     "时效锚点：成片可能长期在线，建议写具体时间（如「2026 年 12 月」）或改成不依赖时效的表述"),
    ("time_year", r"(?:19|20)\d{2}\s*年",
     "出现年份：确认资料是否最新，并避免口播里说过时的「今年/最新」"),
)
ABSOLUTE_CLAIM_PATTERNS = (
    ("claim_superlative", r"(?:最好|最强|最高|第一|唯一|首个|绝对|肯定|100%|彻底|永远|史上最|全国最|全球最)",
     "绝对化断言：补数据来源/适用条件，或降级为「实测/在我们对比的样本里」"),
    ("claim_stat", r"(?:\d+(?:\.\d+)?\s*(?:倍|%|％|万|亿|千万))",
     "出现数字/倍数：确认屏幕上与口播中的数字都有可追溯来源（与 factcheck.py 分工：那边查来源，这里先提醒）"),
)

# 节奏：开场钩子判据（第一句过短/无信息、或前两句合计过长）。
OPENING_HOOK_STRONG = re.compile(r"(?:为什么|怎么|如何|凭什么|居然|竟然|其实|原来|不是[^。！？]{0,12}而是|秘密|真相|误区|陷阱|反常识|后悔|千万别|注意|第一次|最后一个|没人告诉|被忽略|99%)")

# 结构关键词：段落类型只认 film.json 的 kind（hook/body/quote/outro/emphasis/calm；未知值不报错，只提示）。
LINE_KINDS = ("hook", "body", "quote", "outro", "emphasis", "calm")

# 规则阈值（与 references/script-judge.md 同步，改动请同批改文档）。
THRESHOLDS = {
    "min_lines": 3,
    "max_lines": 40,
    "opening_min_chars": 8,
    "opening_max_chars": 42,
    "long_line_chars": 46,
    "short_line_chars": 6,
    "sub_max_chars_horizontal": 24,
    "sub_max_chars_portrait": 14,
    "open_hook_window": 2,
    "template_phrase_medium_at": 2,
    "freshness_medium_at": 2,
}

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}


class JudgeInputError(ValueError):
    """输入不合法（缺/坏 film.json / 无 lines）。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self):
        return {"ok": False, "error": self.code, "message": self.message}


def _visible_len(text):
    return len(re.sub(r"[\s\W_]+", "", str(text or ""), flags=re.UNICODE))


def _load_film(script_path):
    p = str(script_path or "")
    if not p or not os.path.isfile(p):
        raise JudgeInputError("script_missing", "找不到剧本 %r：scriptjudge 需要真实 film.json（或同契约的 lines JSON）" % p)
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise JudgeInputError("script_invalid_json", "剧本读不了或不是合法 JSON：%s" % str(exc)[:160]) from None
    if not isinstance(data, dict):
        raise JudgeInputError("script_invalid", "剧本顶层必须是对象")
    lines = data.get("lines")
    if not isinstance(lines, list) or not lines:
        raise JudgeInputError("script_lines_missing", "剧本没有 lines[]：无法做生成前评审")
    return data, p


def _finding(dimension, rule_id, severity, message, suggestion="", line_id="", line_no=0, evidence="", confidence=0.8):
    return {"dimension": dimension, "rule_id": rule_id, "severity": severity, "line_id": str(line_id or ""),
            "line_no": int(line_no or 0), "message": message, "suggestion": suggestion,
            "evidence": str(evidence or "")[:160], "confidence": round(float(confidence), 2)}


def _judge_rhythm(lines, kinds, visible):
    findings, suggestions = [], []
    th = THRESHOLDS
    first = lines[0] if lines else {}
    first_text = str(first.get("text") or "")
    first_vis = visible[0] if visible else 0
    if first_vis and first_vis < th["opening_min_chars"]:
        findings.append(_finding("rhythm", "opening_too_short", "medium",
                                 "第一句只有 %d 个可见字，钩子没立起来（开场第一句是「死亡检查点」）" % first_vis,
                                 "把第一句改成带冲突/问题/反常识的完整句子（%d–%d 字），或把最有冲击力的事实提到最前"
                                 % (th["opening_min_chars"], th["opening_max_chars"]),
                                 first.get("id", ""), 1, first_text, 0.75))
        suggestions.append({"line_id": str(first.get("id") or "l01"), "dimension": "rhythm",
                            "action": "重写第一句为钩子（问题/反常识/数字/冲突）", "before": first_text[:80],
                            "after_hint": "例：为什么同样的夜景，你拍出来总比别人的暗一档？"})
    elif first_text and first_vis >= th["opening_min_chars"]:
        if not OPENING_HOOK_STRONG.search(first_text) and not first_text.rstrip().endswith(("？", "?")):
            findings.append(_finding("rhythm", "opening_no_hook", "low",
                                     "第一句陈述平铺直叙，没有钩子信号（疑问/反常识/数字/冲突），前 2 秒容易划走",
                                     "可改成疑问句、反常识判断或带具体数字的事实；保留原信息点，只换开场句式",
                                     first.get("id", ""), 1, first_text, 0.6))
            suggestions.append({"line_id": str(first.get("id") or "l01"), "dimension": "rhythm",
                                "action": "开场句式改成疑问/反常识/冲突", "before": first_text[:80],
                                "after_hint": "保留原意，用「为什么/其实/不是…而是…/被忽略的…」改写"})
    # 钩子窗口：前 2 句如果太长（合计 > 70 字）或都不是 hook/疑问，提示前段拖沓
    win = lines[:int(th["open_hook_window"])]
    win_chars = sum(visible[:len(win)])
    if len(win) >= 2 and win_chars > 70:
        findings.append(_finding("rhythm", "opening_window_too_long", "medium",
                                 "前 2 句合计 %d 个可见字，开场信息密度过高、起势慢" % win_chars,
                                 "把前 2 句压到合计 ≤70 字，或把第二句背景铺垫后移",
                                 str(win[0].get("id") or ""), 1, " / ".join(str(x.get("text") or "")[:28] for x in win), 0.7))
    # 逐句句长：过长（信息挤爆）与过短（节奏散）
    long_n, short_n = 0, 0
    for i, ln in enumerate(lines):
        v = visible[i] if i < len(visible) else 0
        lid = str(ln.get("id") or "l%02d" % (i + 1))
        text = str(ln.get("text") or "")
        if v > th["long_line_chars"]:
            long_n += 1
            findings.append(_finding("rhythm", "line_too_long", "low",
                                     "第 %d 句 %d 字偏长（>%d）：口播会赶、字幕要折 3 行以上" % (i + 1, v, th["long_line_chars"]),
                                     "拆成两句或删修饰，单句尽量 ≤%d 个可见字" % th["long_line_chars"], lid, i + 1, text, 0.75))
            suggestions.append({"line_id": lid, "dimension": "rhythm", "action": "拆句",
                                "before": text[:80], "after_hint": "在逗号/转折处拆成 2 句，每句保留 1 个信息点"})
        elif 0 < v < th["short_line_chars"] and kinds[i] not in ("hook", "outro"):
            short_n += 1
            findings.append(_finding("rhythm", "line_too_short", "low",
                                     "第 %d 句仅 %d 个可见字，节奏容易散" % (i + 1, v),
                                     "与相邻句合并，或补一个具体例子/数字", lid, i + 1, text, 0.55))
    # 平均句长
    avg = (sum(visible) / max(1, len(visible))) if visible else 0.0
    if visible and len(visible) >= 3 and avg > 34:
        findings.append(_finding("rhythm", "avg_line_long", "low",
                                 "平均每句 %.1f 个可见字（>34），整片节奏偏赶" % avg,
                                 "目标平均 18–30 字：长句拆分、删连接词", "", 0, "", 0.65))
    if long_n > len(lines) * 0.4:
        findings.append(_finding("rhythm", "many_long_lines", "medium",
                                 "%d/%d 句偏长（>%d 字）：观众读字幕跟不上口播" % (long_n, len(lines), th["long_line_chars"]),
                                 "整体压缩 20–30% 字数或拆分长句", "", 0, "", 0.7))
    return findings, suggestions


def _judge_colloquial(lines, visible):
    findings, suggestions = [], []
    th = THRESHOLDS
    hit_template = 0
    for i, ln in enumerate(lines):
        lid = str(ln.get("id") or "l%02d" % (i + 1))
        text = str(ln.get("text") or "")
        norm = text.strip()
        for rule_id, pat, advice in BANNED_OPENERS:
            if re.search(pat, norm, flags=re.IGNORECASE):
                sev = "high" if (i <= 1 or rule_id == "intro_today_introduce") else "medium"
                findings.append(_finding("colloquial", rule_id, sev,
                                         "第 %d 句命中套话（%s）" % (i + 1, rule_id),
                                         advice, lid, i + 1, text, 0.9))
                suggestions.append({"line_id": lid, "dimension": "colloquial", "action": "删寒暄/预告套话",
                                    "before": text[:80], "after_hint": advice})
        for phrase in TEMPLATE_PHRASES:
            if phrase in norm:
                hit_template += 1
                findings.append(_finding("colloquial", "template_phrase", "low",
                                         "第 %d 句出现书面/演讲腔短语「%s」" % (i + 1, phrase),
                                         "改成口语短句或直接删掉（例如「首先」直接去掉，用顺序本身表达）",
                                         lid, i + 1, text, 0.7))
        # 单句塞多个并列连接词：演讲提纲味
        conn = sum(1 for w in ("首先", "其次", "最后", "第一", "第二", "第三", "首先", "其次") if w in norm)
        if conn >= 2:
            findings.append(_finding("colloquial", "outline_connectors", "medium",
                                     "第 %d 句出现 %d 个提纲连接词：听起来像念 PPT 目录" % (i + 1, conn),
                                     "删掉连接词，用画面列表/字幕分点承担结构，口播只讲结论", lid, i + 1, text, 0.75))
    if hit_template >= th["template_phrase_medium_at"]:
        findings.append(_finding("colloquial", "template_phrase_many", "medium",
                                 "全文出现 %d 处书面/演讲腔短语：整体偏念稿" % hit_template,
                                 "通读一遍并录下来；读起来拗口的地方改成短句", "", 0, "", 0.7))
    return findings, suggestions


def _judge_freshness(lines, visible):
    findings, suggestions = [], []
    th = THRESHOLDS
    time_hits, abs_hits = [], []
    for i, ln in enumerate(lines):
        lid = str(ln.get("id") or "l%02d" % (i + 1))
        text = str(ln.get("text") or "")
        for rule_id, pat, advice in FRESHNESS_TIME_PATTERNS:
            m = re.search(pat, text)
            if m:
                time_hits.append(i + 1)
                findings.append(_finding("freshness", rule_id, "low",
                                         "第 %d 句含时效表述「%s」：成片上架后可能过期" % (i + 1, m.group(0)[:16]),
                                         advice, lid, i + 1, text, 0.65))
        for rule_id, pat, advice in ABSOLUTE_CLAIM_PATTERNS:
            m = re.search(pat, text)
            if m:
                sev = "medium" if rule_id == "claim_superlative" else "low"
                abs_hits.append(i + 1)
                findings.append(_finding("freshness", rule_id, sev,
                                         "第 %d 句含绝对化/数字表述「%s」：需可追溯来源" % (i + 1, m.group(0)[:18]),
                                         advice, lid, i + 1, text, 0.7))
                if rule_id == "claim_superlative":
                    suggestions.append({"line_id": lid, "dimension": "freshness", "action": "去绝对化或补出处",
                                        "before": text[:80], "after_hint": advice})
    if len(time_hits) >= th["freshness_medium_at"]:
        findings.append(_finding("freshness", "freshness_dated", "medium",
                                 "%d 句带时效表述（第 %s 句）：片子留存越久越显得旧" % (len(time_hits), ",".join(str(x) for x in time_hits[:5])),
                                 "把「最近/今年」改成明确年月，或改成不依赖时间的判断", "", 0, "", 0.7))
    return findings, suggestions


def _judge_structure(film, lines, kinds, visible):
    findings, suggestions = [], []
    th = THRESHOLDS
    n = len(lines)
    if n < th["min_lines"]:
        findings.append(_finding("structure", "too_few_lines", "medium",
                                 "全片只有 %d 句（<%d）：缺少展开，容易变成一句话海报" % (n, th["min_lines"]),
                                 "补到 3 句以上：钩子 → 1–2 个支撑点 → 收尾", "", 0, "", 0.8))
    if n > th["max_lines"]:
        findings.append(_finding("structure", "too_many_lines", "medium",
                                 "全片 %d 句（>%d）：单条短视频信息过载，或该拆成系列" % (n, th["max_lines"]),
                                 "删到 ≤%d 句，或按系列分集（series.py）" % th["max_lines"], "", 0, "", 0.75))
    if kinds and kinds[0] != "hook":
        findings.append(_finding("structure", "first_not_hook", "medium",
                                 "第一句 kind=%r 不是 hook：开场没按钩子写" % kinds[0],
                                 "把第一句 kind 改成 hook，并按钩子重写（疑问/反常识/冲突）",
                                 str(lines[0].get("id") or "l01"), 1, str(lines[0].get("text") or ""), 0.8))
    if kinds and kinds[-1] != "outro":
        findings.append(_finding("structure", "last_not_outro", "low",
                                 "最后一句 kind=%r 不是 outro：收尾没有收束" % kinds[-1],
                                 "把最后一句 kind 改成 outro，回扣本集主题或给行动号召",
                                 str(lines[-1].get("id") or "l%02d" % n), n, str(lines[-1].get("text") or ""), 0.7))
    # 未知 kind（仅提示，不算错）
    for i, k in enumerate(kinds):
        if k and k not in LINE_KINDS:
            findings.append(_finding("structure", "unknown_kind", "info",
                                     "第 %d 句 kind=%r 不在 %s 内（filmcheck 可能已报警）" % (i + 1, k, "/".join(LINE_KINDS)),
                                     "改成合法 kind 以免声线/版式映射不到", str(lines[i].get("id") or ""), i + 1, "", 0.6))
    # 重复句（归一化后相同）
    seen = {}
    for i, ln in enumerate(lines):
        key = re.sub(r"[\s\W_]+", "", str(ln.get("text") or "")).lower()
        if not key:
            continue
        if key in seen:
            findings.append(_finding("structure", "duplicate_line", "medium",
                                     "第 %d 句与第 %d 句重复（归一化后相同）：信息说两遍" % (i + 1, seen[key] + 1),
                                     "删掉重复句，或把其中一句改成递进/举例", str(ln.get("id") or ""), i + 1,
                                     str(ln.get("text") or ""), 0.85))
            suggestions.append({"line_id": str(ln.get("id") or "l%02d" % (i + 1)), "dimension": "structure",
                                "action": "删重复句", "before": str(ln.get("text") or "")[:80],
                                "after_hint": "保留信息更完整的那一句，或改写为递进"})
        else:
            seen[key] = i
    # 章节：首句有 chapter 时，后续章节变化应连续；缺失的给 low 提示
    chapters = [str(ln.get("chapter") or "").strip() for ln in lines]
    if any(chapters):
        for i, ch in enumerate(chapters):
            if not ch:
                findings.append(_finding("structure", "chapter_missing", "low",
                                         "第 %d 句没有 chapter：章节时间码（publishkit 章节/版式轮换）会跳过这句" % (i + 1),
                                         "给同一章内的句子写相同章名，或整片统一不给 chapter（纯单章）",
                                         str(lines[i].get("id") or ""), i + 1, "", 0.55))
                break
    # 字幕长度（若写了 sub）：横屏 ≤24 / 竖屏 ≤14
    video = film.get("video") if isinstance(film.get("video"), dict) else {}
    vw, vh = video.get("width"), video.get("height")
    portrait = isinstance(vw, (int, float)) and isinstance(vh, (int, float)) and vh > vw
    sub_limit = th["sub_max_chars_portrait"] if portrait else th["sub_max_chars_horizontal"]
    for i, ln in enumerate(lines):
        sub = str(ln.get("sub") or "")
        if sub and _visible_len(sub) > sub_limit:
            findings.append(_finding("structure", "sub_too_long", "low",
                                     "第 %d 句字幕 %d 字 > %d（%s）：会被折行/压字或触发 sublint"
                                     % (i + 1, _visible_len(sub), sub_limit, "竖屏" if portrait else "横屏"),
                                     "精简 sub 到 %d 字以内，把细节留给口播" % sub_limit,
                                     str(ln.get("id") or ""), i + 1, sub, 0.75))
    # 标题/首句一致
    title = str(film.get("title") or "").strip()
    if title and lines and title in str(lines[0].get("text") or "") and OPENING_HOOK_STRONG.search(str(lines[0].get("text") or "")) is None:
        findings.append(_finding("structure", "title_echo_opening", "low",
                                 "第一句只是复述片名，没有新增信息",
                                 "片名已在封面/标题出现，开场句直接进入问题或事实",
                                 str(lines[0].get("id") or "l01"), 1, str(lines[0].get("text") or ""), 0.55))
    return findings, suggestions


def _confidence_for(findings):
    if not findings:
        return 0.95
    confs = [float(f.get("confidence") or 0.6) for f in findings]
    return round(min(0.95, sum(confs) / len(confs)), 2)


def _dimension_summary(dim, findings):
    sevs = [f.get("severity") for f in findings if f.get("dimension") == dim]
    if "high" in sevs:
        status = "fail"
    elif "medium" in sevs:
        status = "warn"
    elif sevs:
        status = "pass_with_notes"
    else:
        status = "pass"
    return {"dimension": dim, "title": DIMENSION_TITLES[dim], "status": status,
            "high": sevs.count("high"), "medium": sevs.count("medium"),
            "low": sevs.count("low"), "info": sevs.count("info")}


def _validate_llm_record(rec, script_path):
    """校验离线 LLM 评审记录（--llm-record）。只接受已落盘的 JSON，不调用任何模型/网络。
    返回 (normalized, warnings)；结构不对抛 JudgeInputError(llm_record_invalid)。"""
    if not isinstance(rec, dict):
        raise JudgeInputError("llm_record_invalid", "--llm-record 顶层必须是 JSON 对象")
    warnings = []
    for key in ("schema", "model", "at", "findings"):
        if key not in rec:
            raise JudgeInputError("llm_record_invalid", "--llm-record 缺必填字段 %r（需要 schema/model/at/findings）" % key)
    if rec.get("schema") != 1:
        raise JudgeInputError("llm_record_invalid", "--llm-record 的 schema 必须是 1（收到 %r）" % (rec.get("schema"),))
    if not str(rec.get("model") or "").strip():
        raise JudgeInputError("llm_record_invalid", "--llm-record 的 model 不能为空")
    if not isinstance(rec.get("findings"), list):
        raise JudgeInputError("llm_record_invalid", "--llm-record 的 findings 必须是数组")
    norm = []
    for i, f in enumerate(rec.get("findings") or []):
        if not isinstance(f, dict):
            warnings.append("llm findings[%d] 不是对象，已忽略" % i)
            continue
        dim = str(f.get("dimension") or "")
        if dim not in DIMENSIONS:
            warnings.append("llm findings[%d].dimension=%r 不在四维内，已忽略" % (i, dim))
            continue
        sev = str(f.get("severity") or "low")
        if sev not in SEVERITY_ORDER:
            warnings.append("llm findings[%d].severity=%r 非法，按 low 处理" % (i, sev))
            sev = "low"
        norm.append({"dimension": dim, "rule_id": str(f.get("rule_id") or "llm_finding"), "severity": sev,
                     "line_id": str(f.get("line_id") or ""), "line_no": int(f.get("line_no") or 0),
                     "message": str(f.get("message") or "")[:300], "suggestion": str(f.get("suggestion") or "")[:300],
                     "evidence": str(f.get("evidence") or "")[:160], "confidence": 0.5, "source": "llm"})
    return {"schema": 1, "model": str(rec["model"]), "at": str(rec.get("at") or ""),
            "advisory": True, "findings": norm, "warnings": warnings, "note": str(rec.get("note") or "")[:300]}, warnings


def judge(film, script_path="", llm_record=None):
    """核心入口：输入 film dict，返回评审结果 dict（确定性、只读、不改稿）。"""
    lines = [ln for ln in (film.get("lines") or []) if isinstance(ln, dict)]
    kinds = [str(ln.get("kind") or "").strip().lower() for ln in lines]
    visible = [_visible_len(ln.get("text")) for ln in lines]
    all_findings, all_suggestions = [], []
    for fn, args in ((_judge_rhythm, (lines, kinds, visible)),
                     (_judge_colloquial, (lines, visible)),
                     (_judge_freshness, (lines, visible)),
                     (_judge_structure, (film, lines, kinds, visible))):
        fnd, sug = fn(*args)
        all_findings.extend(fnd)
        all_suggestions.extend(sug)
    all_findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 9), DIMENSIONS.index(f["dimension"]), f["line_no"], f["rule_id"]))
    dims = [_dimension_summary(d, all_findings) for d in DIMENSIONS]
    high = sum(1 for f in all_findings if f["severity"] == "high")
    medium = sum(1 for f in all_findings if f["severity"] == "medium")
    low = sum(1 for f in all_findings if f["severity"] == "low")
    if high:
        verdict = "fail"
    elif medium:
        verdict = "warn"
    else:
        verdict = "pass"
    # 分数：只作排序/参考，不作硬门禁（0–100；high -25 / medium -10 / low -3）
    score = max(0, min(100, 100 - 25 * high - 10 * medium - 3 * low))
    out = {"schema": JUDGE_SCHEMA, "kind": "script-judge", "stage": "pre-propose", "advisory": True,
           "applied": False, "scriptPath": str(script_path or ""), "title": str(film.get("title") or ""),
           "lineCount": len(lines), "dimensions": dims, "findings": all_findings,
           "rewrite_suggestions": all_suggestions,
           "summary": {"verdict": verdict, "score": score, "confidence": _confidence_for(all_findings),
                       "high": high, "medium": medium, "low": low, "total": len(all_findings)},
           "thresholds": dict(THRESHOLDS),
           "note": "生成前四维规则评审：只出结论与改写建议，不自动改稿、不作为硬门禁；作者决定是否采纳。"}
    if llm_record is not None:
        out["llm"] = llm_record
    return out


def judge_file(script_path, out_path="", llm_record_path=""):
    film, p = _load_film(script_path)
    llm, warnings = None, []
    if llm_record_path:
        if not os.path.isfile(str(llm_record_path)):
            raise JudgeInputError("llm_record_missing", "--llm-record 文件不存在：%s" % llm_record_path)
        try:
            with open(str(llm_record_path), "r", encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError) as exc:
            raise JudgeInputError("llm_record_invalid_json", "--llm-record 读不了或不是合法 JSON：%s" % str(exc)[:160]) from None
        llm, warnings = _validate_llm_record(rec, p)
    out = judge(film, script_path=p, llm_record=llm)
    if warnings:
        out["llmWarnings"] = warnings
    if out_path:
        parent = os.path.dirname(os.path.abspath(str(out_path)))
        os.makedirs(parent, exist_ok=True)
        tmp = "%s.part-%d" % (out_path, os.getpid())
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, out_path)
        out["outPath"] = str(out_path)
    return out


def format_text(res):
    s = res.get("summary") or {}
    L = ["== 生成前剧本评审《%s》（%d 句）" % (res.get("title") or "未命名", int(res.get("lineCount") or 0)),
         "   结论：%s（score %s / confidence %s） · high %s / medium %s / low %s"
         % (s.get("verdict"), s.get("score"), s.get("confidence"), s.get("high"), s.get("medium"), s.get("low"))]
    for d in res.get("dimensions") or []:
        L.append("   [%s] %s — high %d / medium %d / low %d" % (d["status"], d["title"], d["high"], d["medium"], d["low"]))
    for f in res.get("findings") or []:
        pos = ("第%d句 %s" % (f["line_no"], f["line_id"])).strip()
        L.append("   - [%s][%s] %s（%s）：%s" % (f["severity"], f["dimension"], pos, f["rule_id"], f["message"]))
        if f.get("suggestion"):
            L.append("       建议：%s" % f["suggestion"])
    if res.get("llm"):
        llm = res["llm"]
        L.append("   LLM 记录（advisory，仅参考，model=%s）：%s 条" % (llm.get("model"), len(llm.get("findings") or [])))
        for f in llm.get("findings") or []:
            L.append("   - [llm][%s][%s] %s：%s" % (f.get("severity"), f.get("dimension"), f.get("rule_id"), f.get("message")))
    L.append("   说明：只出结论与改写建议，未改动剧本（applied=false）。")
    return "\n".join(L)


# ---------------------------------------------------------------- 自检
def _selftest():
    results = []

    def check(name, cond, detail=""):
        results.append((name, bool(cond)))
        print("  [%s] %s%s" % ("PASS" if cond else "FAIL", name, (" — " + detail) if detail else ""))

    good = {"title": "城市夜行", "lines": [
        {"id": "l01", "kind": "hook", "text": "为什么你拍的夜景总比别人的暗一档？", "sub": "夜景为什么拍暗了"},
        {"id": "l02", "kind": "body", "text": "其实是路灯色温偏高，手机自动测光被高光骗了。", "sub": "色温偏高骗了测光"},
        {"id": "l03", "kind": "outro", "text": "下次夜拍，先把曝光往下压半档再拍。", "sub": "曝光压低半档再拍"},
    ]}
    r = judge(good, "good.json")
    check("1. 优质脚本：verdict=pass 且无 high/medium", r["summary"]["verdict"] == "pass", str(r["summary"]))
    check("2. 只建议不改稿：applied=false，原 dict 不变", r["applied"] is False and good["lines"][0]["text"].startswith("为什么"))
    check("3. 四维齐全且顺序固定", [d["dimension"] for d in r["dimensions"]] == list(DIMENSIONS))
    bad = {"title": "测试", "lines": [
        {"id": "l01", "kind": "body", "text": "大家好，今天给大家介绍一个非常好用的工具。", "sub": "今天给大家介绍一个非常好用的工具"},
        {"id": "l02", "kind": "body", "text": "首先，它的性能是史上最强的，速度提升 300%，其次它的价格也是最低的。", "sub": "首先最强其次最低"},
        {"id": "l03", "kind": "body", "text": "首先，它的性能是史上最强的，速度提升 300%，其次它的价格也是最低的。", "sub": "这是一条明显超过二十四个可见字的超长字幕用来测试字幕长度规则"},
    ]}
    r2 = judge(bad, "bad.json")
    ids = {f["rule_id"] for f in r2["findings"]}
    check("4. 套话命中：greeting_dajiahao / intro_today_introduce / template_phrase / outline_connectors",
          {"greeting_dajiahao", "intro_today_introduce", "template_phrase", "outline_connectors"} <= ids, str(sorted(ids))[:160])
    check("5. 新鲜度命中：claim_superlative 与数字断言", {"claim_superlative", "claim_stat"} <= ids)
    check("6. 结构命中：first_not_hook / last_not_outro / duplicate_line / sub_too_long",
          {"first_not_hook", "last_not_outro", "duplicate_line", "sub_too_long"} <= ids, str(sorted(ids))[:200])
    check("7. 寒暄套话 high → colloquial fail 且 verdict=fail",
          r2["summary"]["verdict"] == "fail" and any(d["dimension"] == "colloquial" and d["status"] == "fail" for d in r2["dimensions"]))
    check("8. 改写建议带 line_id/before/after_hint 且不改原稿",
          bool(r2["rewrite_suggestions"]) and all("line_id" in s and "before" in s and "after_hint" in s for s in r2["rewrite_suggestions"]))
    # 确定性：同输入两次输出完全一致
    a1 = json.dumps(judge(bad, "bad.json"), ensure_ascii=False, sort_keys=True)
    a2 = json.dumps(judge(json.loads(json.dumps(bad)), "bad.json"), ensure_ascii=False, sort_keys=True)
    check("9. 确定性：同输入两次结果逐字节一致", a1 == a2)
    # 未声明 video 时结构官按横屏 24 字；竖屏 14 字
    check("10. 无 video 字段不算竖屏（sub 18 字只命中横屏阈值外）",
          not any(f["rule_id"] == "sub_too_long" for f in judge({"title": "x", "lines": [
              {"id": "l01", "kind": "hook", "text": "为什么你拍的夜景总比别人的暗一档？", "sub": "一二三四五六七八九十一二三四五六七八"}, 
              {"id": "l02", "kind": "body", "text": "其实是路灯色温偏高，手机自动测光被高光骗了。", "sub": "短字幕"}, 
              {"id": "l03", "kind": "outro", "text": "下次夜拍，先把曝光往下压半档再拍。", "sub": "短"}]}).get("findings") or []))
    # CLI：缺文件/坏 JSON/无 lines 退出码 2；不写原稿；--out 落盘；--strict 有 high 时退出码 1
    import tempfile, subprocess
    td = tempfile.mkdtemp(prefix="scriptjudge-selftest-")
    try:
        good_p = os.path.join(td, "film.json")
        bad_p = os.path.join(td, "bad.json")
        with open(good_p, "w", encoding="utf-8") as fh:
            json.dump(good, fh, ensure_ascii=False)
        with open(bad_p, "w", encoding="utf-8") as fh:
            json.dump(bad, fh, ensure_ascii=False)
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        me = os.path.abspath(__file__)

        def run(args):
            return subprocess.run([sys.executable, me] + args, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", env=env, timeout=60)
        p = run(["--script", good_p, "--json"])
        d = json.loads((p.stdout or "{}").strip())
        check("11. CLI --json：合法脚本退出码 0 且输出合法 JSON", p.returncode == 0 and d.get("kind") == "script-judge", (p.stderr or "")[:120])
        raw_before = open(good_p, "rb").read()
        out_p = os.path.join(td, "work", "script-judge.json")
        p = run(["--script", good_p, "--json", "--out", out_p])
        check("12. CLI --out 落盘 JSON 且不改剧本原文件", p.returncode == 0 and os.path.isfile(out_p)
              and open(good_p, "rb").read() == raw_before and json.load(open(out_p, encoding="utf-8"))["applied"] is False)
        p = run(["--script", os.path.join(td, "nope.json"), "--json"])
        check("13. 缺剧本退出码 2 且结构化错误 script_missing", p.returncode == 2 and json.loads((p.stdout or "{}").strip()).get("error") == "script_missing")
        p = run(["--script", good_p, "--strict", "--json"])
        check("14. --strict 下优质脚本仍退出 0", p.returncode == 0)
        p = run(["--script", bad_p, "--strict", "--json"])
        check("15. --strict 下有 high 级发现退出 1；不加 --strict 退出 0", p.returncode == 1 and run(["--script", bad_p, "--json"]).returncode == 0)
        rec_p = os.path.join(td, "llm.json")
        with open(rec_p, "w", encoding="utf-8") as fh:
            json.dump({"schema": 1, "model": "fake-model", "at": "2026-12-28T00:00:00", "findings": [
                {"dimension": "rhythm", "severity": "medium", "line_id": "l02", "rule_id": "hook_delay",
                 "message": "第二条才开始讲问题"}]}, fh, ensure_ascii=False)
        p = run(["--script", good_p, "--llm-record", rec_p, "--json"])
        d = json.loads((p.stdout or "{}").strip())
        check("16. --llm-record 离线记录并入结果（标 source=llm）且规则结论不变",
              p.returncode == 0 and d.get("llm", {}).get("model") == "fake-model"
              and any(f.get("source") == "llm" for f in d["llm"].get("findings") or [])
              and d["summary"]["verdict"] == "pass")
        bad_rec = os.path.join(td, "badllm.json")
        with open(bad_rec, "w", encoding="utf-8") as fh:
            json.dump({"schema": 2}, fh)
        p = run(["--script", good_p, "--llm-record", bad_rec, "--json"])
        check("17. 坏 --llm-record 退出码 2 且结构化错误 llm_record_invalid", p.returncode == 2 and json.loads((p.stdout or "{}").strip()).get("error") == "llm_record_invalid")
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)
    npass = sum(1 for _n, ok in results if ok)
    nfail = len(results) - npass
    print("== scriptjudge --selftest：%d PASS / %d FAIL" % (npass, nfail))
    return 0 if nfail == 0 else 1


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                     # noqa: BLE001
            pass
    ap = argparse.ArgumentParser(
        prog="scriptjudge.py",
        description="生成前剧本四维评审（节奏/口语/新鲜度/结构）：只出结论与改写建议，不自动改稿、不联网",
    )
    ap.add_argument("--script", dest="script_path", default="film.json", help="剧本路径（film.json 或同契约 lines JSON；默认 film.json）")
    ap.add_argument("--json", action="store_true", help="stdout 只输出 JSON")
    ap.add_argument("--out", default="", help="把评审结果另存为 JSON 文件（不改剧本）")
    ap.add_argument("--llm-record", default="", help="可选：离线 LLM 评审记录 JSON（schema/model/at/findings；只并入参考，不作门禁）")
    ap.add_argument("--strict", action="store_true", help="严格模式：有 high 级发现时退出码 1（默认只建议退出 0）")
    ap.add_argument("--selftest", action="store_true", help="跑内置自检")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    try:
        res = judge_file(a.script_path, out_path=a.out, llm_record_path=a.llm_record)
    except JudgeInputError as exc:
        if a.json:
            print(json.dumps(exc.as_dict(), ensure_ascii=False))
        else:
            print("[scriptjudge] 失败（%s）：%s" % (exc.code, exc.message))
        return 2
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(format_text(res))
        if res.get("outPath"):
            print("   已写入：%s" % res["outPath"])
    if a.strict and (res.get("summary") or {}).get("verdict") == "fail":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
