# -*- coding: utf-8 -*-
"""precheck.py — Tier 0 静态预检：0 帧、秒级，把「出片后才发现」的缺陷提前拦住。

为什么需要它
------------
2026-12-01 的一次真实会话（8 分 48 秒介绍片）里，四类内容级缺陷全部是**渲染完才发现**的：
  · 29 段 statement 的 text 超过 24 字，被绘制器 [:24] 截尾，成片末尾缺字；
  · 27 段中部大字与底部字幕同句（两条字幕来源共用一个字段）；
  · 深色主题 + wipe 转场在擦边处产生单帧硬跳，G9 判闪烁 → 一次全量重渲；
  · 同一章里连续 4 段 statement，画面同质化，只有独立评审看得出来。
前两类每次都要「改文案 → 重渲 → 重跑 QA（8–10 分钟）」，而它们在**写剧本阶段**就能判定。

本脚本只做静态判定（不渲染、不依赖 numpy/PIL/ffmpeg），把能提前查的全查一遍：
  1. 转调 filmcheck.py 的全部契约判定（单一真源，绝不在这里重写第二套）；
  2. 深色主题 + wipe 转场 → warn（G9 擦边硬跳风险）；
  3. 同类型场景连续超过 N 段 → warn（版式同质化，独立审计发现过）；
  4. design.json 存在时，检查 transition.dur 是否在 [0, 0.6] 且字幕字号与实拍比例合理。

用法
----
    python precheck.py                    # 先找 cwd/film.json，再找 design.json
    python precheck.py film.json --design work/design.json
    python precheck.py film.json --platform douyin --work work   # 显式平台优先；缺省读 film.json.platform / work/intake.json
    python precheck.py film.json --json   # 机读输出（stdout 只有 JSON）

退出码
------
    0  没有 error（warning 不影响，除非 --strict）
    1  有 error（或 --strict 下有 warning）
    2  用法错误 / 文件不存在 / 不是合法 JSON
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 与 filmcheck.py 同源：契约判定只有那一份实现，这里只做「聚合 + 额外静态项」。
import filmcheck as FC  # noqa: E402

# 深色判定阈值：相对亮度 < 0.18 视为暗底（与 designkit 的对比度体检口径一致）。
DARK_LUMA_MAX = 0.18
# 同类型场景连续 N 段就提示版式同质化（独立评审实测：3 段同构图并排已能看出「像同一张图」）。
MAX_SAME_TYPE_RUN = 3
# 转场时长上限与 designkit.validate_design 的区间一致。
TRANSITION_DUR_MAX = 0.60


def _setup_stdio():
    from stdio_setup import setup_stdio
    setup_stdio()


def _rel_luma(rgb):
    """sRGB -> 相对亮度（WCAG 口径，0..1）。"""
    def _ch(v):
        v = float(v) / 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (list(rgb) + [0, 0, 0])[:3]
    return 0.2126 * _ch(r) + 0.7152 * _ch(g) + 0.0722 * _ch(b)


def _color_of(v):
    """接受 [r,g,b] 或 "#rgb"/"#rrggbb"，返回 (r,g,b)；认不出返回 None。"""
    if isinstance(v, (list, tuple)) and len(v) >= 3:
        try:
            return (int(v[0]), int(v[1]), int(v[2]))
        except (TypeError, ValueError):
            return None
    if isinstance(v, str):
        s = v.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(ch * 2 for ch in s)
        if len(s) == 6:
            try:
                return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
            except ValueError:
                return None
    return None


def _err(rows, path, msg, code):
    rows.append(dict(level="error", path=path, code=code, message=msg))


def _warn(rows, path, msg, code):
    rows.append(dict(level="warn", path=path, code=code, message=msg))


def check_design(design, rows):
    """design.json 的静态风险项。没有 design 时调用方不进来。"""
    vis = design.get("visual") if isinstance(design.get("visual"), dict) else {}
    pal = vis.get("palette") if isinstance(vis.get("palette"), dict) else {}
    bg = _color_of(pal.get("bg")) if pal else None
    tr = vis.get("transition") if isinstance(vis.get("transition"), dict) else {}
    kind = str(tr.get("kind") or "")
    dur = tr.get("dur")
    dark = bg is not None and _rel_luma(bg) < DARK_LUMA_MAX
    # wipe 是「硬边界从左扫过」：暗底上边界两侧亮度差大，8x8 分块差会超 G9 阈值，
    # 本次实测 4 处误报都落在擦边帧上。暗底一律建议换 dip（整屏叠化，无硬边界）。
    if kind == "wipe" and dark:
        _warn(rows, "design.visual.transition",
              "深色主题（bg 相对亮度 %.3f）用 wipe 擦入：擦边帧的块间亮度差会触发 G9 单帧闪烁，"
              "实测 4 处误报且每次都要重渲。建议改 dip（dur 0.4–0.6）" % _rel_luma(bg),
              "dark_wipe")
    if dur is not None:
        try:
            d = float(dur)
        except (TypeError, ValueError):
            _err(rows, "design.visual.transition.dur", "transition.dur 必须是数字，收到 %r" % (dur,),
                 "bad_transition_dur")
        else:
            if d < 0 or d > TRANSITION_DUR_MAX + 1e-9:
                _err(rows, "design.visual.transition.dur",
                     "transition.dur=%g 超出允许区间 [0, %.2f]（designkit.validate_design 会拒）"
                     % (d, TRANSITION_DUR_MAX), "bad_transition_dur")
            elif kind == "dip" and d < 0.2:
                _warn(rows, "design.visual.transition.dur",
                      "dip 只有 %g s：叠化太快等于硬切，G9 仍可能判闪烁" % d, "short_dip")
    sub = vis.get("subtitle") if isinstance(vis.get("subtitle"), dict) else {}
    size = sub.get("size")
    if size is not None:
        try:
            s = float(size)
        except (TypeError, ValueError):
            _err(rows, "design.visual.subtitle.size", "subtitle.size 必须是数字", "bad_sub_size")
        else:
            if s < 36:
                _warn(rows, "design.visual.subtitle.size",
                      "字幕字号 %g px 偏小（横屏实测 <36 在 1080p 上可读性差）" % s, "small_sub")
    return dark


def check_scene_rhythm(script, rows):
    """同类型场景连续过长 -> 版式同质化提示（与 grammar 推导口径无关，只看显式 type）。"""
    lines = [ln for ln in (script.get("lines") or []) if isinstance(ln, dict)]
    prev, run, start = None, 0, 0
    for i, ln in enumerate(lines):
        t = str(ln.get("type") or "").strip()
        if not t:
            prev, run = None, 0
            continue
        if t == prev:
            run += 1
        else:
            prev, run, start = t, 1, i
            continue
        if run == MAX_SAME_TYPE_RUN + 1:
            _warn(rows, "lines[%d]" % start,
                  "从第 %d 段起连续 %d 段同为 %s 构图（画面几乎一样，独立评审会判「版式同质化」）。"
                  "从中插一段 list/chart/compare 或换 type 即可"
                  % (start + 1, run, t), "type_run")


# ============================================================================
# 台词时长粗筛（**只预判，不做真源**）
#
# 为什么要有：本项目铁律 4 是"时间轴由 TTS 实测时长反推，绝不按字数估算"。那条铁律
# 约束的是**排轴**，不是"能不能在写稿阶段先发现明显超时"。事故复盘里最贵的一类返工是：
# 写 40 句 -> 跑 TTS -> 发现总时长远超 brief 要求 -> 删句 -> 重跑 TTS -> 重排轴 -> 重渲。
# 粗筛把这一轮从分钟级（TTS + 渲染）压到毫秒级（纯算术）。
#
# 口径：汉字 ~0.25s/字、数字每位 0.25s、英文按词 /2.6、标点停顿 0.4s。这是**估算**，
# 与实测会有 ±20% 偏差；所以它只产出 warn（永不 fail），并且提示语必须写明
# "实测时间轴仍是唯一真源"。
# ============================================================================
SPEECH_SEC_PER_CJK = 0.25
SPEECH_SEC_PER_PUNCT = 0.4
SPEECH_TOLERANCE = 1.25          # 估算超出目标 25% 才提示，避免抖动噪声


def estimate_speech_seconds(text):
    """一句话的口播时长粗估（秒）。纯算术、不联网、不看 TTS。"""
    s = str(text or "")
    cjk = 0
    latin = 0.0
    punct = 0
    for ch in s:
        if ch in "，。！？；：、,.!?;:":
            punct += 1
        elif ch.isdigit():
            latin += 1
        elif ord(ch) < 128:
            latin += 1
        elif ch.strip():
            cjk += 1
    return round(cjk * SPEECH_SEC_PER_CJK + latin / 2.6 + punct * SPEECH_SEC_PER_PUNCT, 2)


def check_speech_budget(script, rows, design=None):
    """整片口播时长粗筛：估算总时长 vs design 里声明的 target_sec。

    没有 target_sec 时只报信息（不 warn）：不是所有人都声明了时长下限。
    超出容差只 warn 不 fail —— 因为**估算不是真源**，实测才作数。
    """
    lines = (script or {}).get("lines") or []
    est = 0.0
    for ln in lines:
        if isinstance(ln, dict):
            est += estimate_speech_seconds(ln.get("text"))
    if est <= 0:
        return
    # target 的三个来源，按可信度取：内存里的 _style（同进程渲染）> design.structure.target_sec
    # （磁盘上真有的那份，precheck 的 --design 就是它）> 没有来源。
    # 以前只读 script["_style"]——而 _style 是渲染期才注入到内存 dict 的键，从 CLI 读进来的
    # film.json 永远没有它。于是 target 恒为 None，speech_budget_over / _under 两条分支
    # **从来没被执行过**，文档承诺的"写稿阶段就能发现口播超时"一次都没发生过。
    target = None
    style = (script or {}).get("_style")
    if isinstance(style, dict):
        target = style.get("target_sec")
    if target is None and isinstance(design, dict):
        target = (design.get("structure") or {}).get("target_sec")
    if target is None:
        msg = ("口播粗估 ≈%.1fs（%d 句；不含停留与转场）。没有声明时长下限，本条只作信息"
               "——排轴仍以 TTS 实测为准" % (est, len(lines)))
        rows.append(dict(level="warn", path="$", code="speech_budget_info", message=msg))
        return
    try:
        target = float(target)
    except (TypeError, ValueError):
        return
    if target <= 0:
        return
    # 目标的方向决定"超了"算不算问题：target_mode="at_least"（问诊里的"不少于 N 分钟"）
    # 是**下限**，超长不是缺陷——实测一部 474 s 的片子对着 180 s 下限，每次出片都刷一条
    # "超出 237%"的假告警，把真正的风险（不足）淹掉。at_most 反过来只查超。
    mode = ""
    style_mode = (style or {}).get("target_mode") if isinstance(style, dict) else None
    if style_mode:
        mode = str(style_mode)
    elif isinstance(design, dict):
        mode = str((design.get("structure") or {}).get("target_mode") or "")
    over_is_bad = mode != "at_least"
    under_is_bad = mode != "at_most"
    if over_is_bad and est > target * SPEECH_TOLERANCE:
        msg = ("口播粗估 ≈%.1fs 超出目标 %.0fs 的 %.0f%%（容差 %.0f%%）：大概要删句或加段。"
               "**这是估算**，实测时间轴才是真源"
               % (est, target, (est / target - 1) * 100, (SPEECH_TOLERANCE - 1) * 100))
        rows.append(dict(level="warn", path="$", code="speech_budget_over", message=msg))
    if under_is_bad and est < target * 0.6:
        msg = ("口播粗估 ≈%.1fs 只到目标 %.0fs 的 %.0f%%：大概率需要更多台词或更长的 hold。"
               "**这是估算**，实测时间轴才是真源" % (est, target, est / target * 100))
        rows.append(dict(level="warn", path="$", code="speech_budget_under", message=msg))


_CN_COUNT = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_COUNT_RE = re.compile(r"([一二两三四五六七八九十0-9]+)\s*(个|条|件|项|套|种|类|步|位)")
_PUNCT_RE = re.compile(r"[\s\u3000，。、；：！？,.;:!?\"'“”‘’（）()\[\]【】《》<>—…·-]")


def _norm_text(text):
    """去掉空白与标点，只留可判"是不是同一句话"的字符（与 qatext._norm_text 同口径）。"""
    return _PUNCT_RE.sub("", str(text or ""))


def _similar(a, b):
    """归一化后的相似度：包含关系给 0.95，否则用 difflib 比例。"""
    a, b = _norm_text(a), _norm_text(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) >= 4 and a in b:
        return 0.95
    if len(b) >= 4 and b in a:
        return 0.95
    return difflib.SequenceMatcher(None, a, b).ratio()


def check_text_repetition(script, rows):
    """同屏文字复述：sub 与同段其它文字说同一件事（0 帧静态查）。

    事故（2026-12-08 会话）：73 句字幕里有 15 处与大字/中部标签/条目/步骤/数据标签
    复述同一句话，机器一条都没报，靠独立评审连开 7 轮人工扫出来。这一类不是几何
    压盖（G13 管不上），也不是契约错误（filmcheck 只查 big==sub 这种**逐字相同**），
    而是"信息说两遍"——静态文本比对就能抓，不必等出片。
    """
    for idx, ln in enumerate((script or {}).get("lines") or []):
        if not isinstance(ln, dict):
            continue
        sub = ln.get("sub")
        if not _norm_text(sub):
            continue
        pool = []
        for key in ("big", "midcap", "kicker", "quote", "by", "title", "end_text"):
            if ln.get(key):
                pool.append((key, ln.get(key)))
        for key in ("items", "steps", "series", "stats"):
            for it in (ln.get(key) or []):
                if isinstance(it, dict):
                    for fld in ("text", "label", "note", "value"):
                        if it.get(fld):
                            pool.append(("%s.%s" % (key, fld), it.get(fld)))
        sides = ln.get("sides") if isinstance(ln.get("sides"), dict) else {}
        for side, box in sides.items():
            if not isinstance(box, dict):
                continue
            if box.get("head"):
                pool.append(("sides.%s.head" % side, box.get("head")))
            for it in (box.get("items") or []):
                if isinstance(it, dict) and it.get("text"):
                    pool.append(("sides.%s.item" % side, it.get("text")))
        for name, other in pool:
            ratio = _similar(sub, other)
            if ratio >= 0.7:
                rows.append(dict(
                    level="warn", path="$.lines[%d].sub" % idx,
                    code="sub_repeats_other_layer",
                    message=("line %s 的字幕 %r 与同段 %s %r 说的是同一件事（相似度 %.2f）："
                             "观众会在同一屏把这句话读两遍；把 sub 换成补充信息"
                             "（后果/数字/对比），或删掉另一处"
                             % (ln.get("id") or ("#%d" % (idx + 1)), sub, name, other, ratio))))


def check_count_payload(script, rows):
    """标题里的数量词要与同段实际列出的条目数一致（0 帧静态查）。

    事故：实测同一部片里"缓存三件套"列了 4 项、"不做的 8 项"只列 4 条、
    "两条修法"列 3 条——画面自相矛盾，机器全绿，靠人眼在第 6 轮评审发现。
    """
    for idx, ln in enumerate((script or {}).get("lines") or []):
        if not isinstance(ln, dict):
            continue
        big = str(ln.get("big") or "")
        # 只在标题**尾部**认数量词：像"一条命令，只渲两段"这种，数量词修饰的是动作不是
        # 条目数，按全文匹配会误报（实测一次 5 条告警里 2 条是这类）。标题的计数习惯
        # 写在结尾（"不做的 8 项" / "缓存三件套" / "两条修法"）。
        tail = big[-10:]
        m = _COUNT_RE.search(tail)
        if not m:
            continue
        tok = m.group(1)
        said = _CN_COUNT.get(tok)
        if said is None:
            try:
                said = int(tok)
            except ValueError:
                continue
        stype = str(ln.get("type") or "")
        sides = ln.get("sides") if isinstance(ln.get("sides"), dict) else {}
        # 口径按构图定：compare 的"两条"指左右两栏（不是栏内条目总数）；
        # chart 的标题数字通常讲的是**标量总和**（"五模块 150 条"），与 series 条数
        # 不是一回事，静态侧无从核对，跳过（硬算会把正确的标题判成矛盾）。
        if stype == "compare" and sides:
            payload = {"sides": len([k for k in ("left", "right") if sides.get(k)])}
        elif stype == "chart":
            continue
        else:
            payload = {
                "items": len(ln.get("items") or []),
                "steps": len(ln.get("steps") or []),
                "series": len(ln.get("series") or []),
                "stats": len(ln.get("stats") or []),
                "sides": sum(len((v or {}).get("items") or [])
                             for v in sides.values() if isinstance(v, dict)),
            }
        main = max(payload.values()) if payload else 0
        # 说"1 个/1 条"的标题通常不是计数（"一个缺文件，整条崩"讲的是因果），跳过。
        if said <= 1:
            continue
        if main >= 2 and said != main:
            rows.append(dict(
                level="warn", path="$.lines[%d].big" % idx, code="count_vs_payload",
                message=("line %s 的标题写「%s」（%d %s），但同段只列了 %d 条（%s）："
                         "观众会以为少放了内容。改标题、补条目，或写明「举其中 N 条」"
                         % (ln.get("id") or ("#%d" % (idx + 1)), big, said,
                            m.group(2), main,
                            "、".join("%s=%d" % (k, v) for k, v in payload.items() if v)))))


def check_craft(script, design, rows):
    """大字层：big 是否超容量上限、整份剧本是否一个 big 都没有。返回 big 段数。

    查什么（旧 docstring 说查"big 比 text 短 / 字幕撞句"，实现里其实没有，这里如实写）：
      · big 的长度是否超过 scenes.py 的 STATEMENT_MAX_CHARS 上限。filmcheck 只对
        statement 报 error，这里**所有类型**都提示（hero 的大字也会挤成多行/触发截断）；
      · 整份剧本是否完全没有 big（>6 段时提示：全交给自动推导构图，画面容易同质化）。
    不查什么：**「字幕与大字撞句」不在本函数**。它有唯一真源——filmcheck 的
    dup_big_sub（跨字段文本比对，见 filmcheck.py）。precheck 只转调 filmcheck 的契约
    判定，不在这里实现第二套规则；也不为它引进 PIL/numpy 重栈——本模块的前提是
    0 帧、秒级（见文件头），一帧都不渲染。
    design 参数只为调用签名兼容（main 里按 script/design/rows 传），当前不参与判定。
    """
    lines = [ln for ln in (script.get("lines") or []) if isinstance(ln, dict)]
    cap, known = FC._statement_cap()
    if not known:
        _warn(rows, "assets/scenes.py",
              "读不到 STATEMENT_MAX_CHARS：statement 容量按档案值 %d 判" % cap,
              "statement_cap_unknown")
    bigs = 0
    for i, ln in enumerate(lines):
        b = ln.get("big")
        if not isinstance(b, str) or not b.strip():
            continue
        bigs += 1
        if len(b.strip()) > cap:
            # filmcheck 已按 statement 报错；这里对**所有类型**都提示（hero 也会挤成三行）
            _warn(rows, "lines[%d].big" % i,
                  "big 有 %d 字，超过 %d 字的上限附近：大字号构图会挤成多行或触发截断" % (len(b.strip()), cap),
                  "big_long")
    if bigs == 0 and len(lines) > 6:
        _warn(rows, "$", "整份剧本没有一个 big：%d 段全靠自动推导构图，画面容易同质化" % len(lines),
              "no_big")
    # 内置 list 版式最低行高 56px、正文区约 614px 可用：最多约 6–10 条随标题高度变化；
    # 超过 6 条在常见的“长标题 + 多行副标”下会触发运行期省略。自定义 scenes 容量各不相同，
    # 这里按内置版式的保守上限做静态提示，超限不再等整片渲完才发现少条。
    for i, ln in enumerate(lines):
        its = ln.get("items")
        if isinstance(its, list) and len(its) > 6:
            text = "items 有 %d 条：内置 list 版式在标题/副标较高时只放得下约 4–6 条，" % len(its)
            text += "渲染会静默省略（自定义 scenes 也可能如此）；请拆成多段或删减条目"
            # 这里用 _warn：普通项目合法短标题仍可能塞下更多条；不阻断不渲染的静态门禁。
            _warn(rows, "lines[%d].items" % i, text, "list_capacity")
    return bigs


def check_platform(script, rows, *, work_dir, explicit="", intake_path=None):
    """平台交付规格（与 render.py 的 G17 同源 platformcheck.py）：真的调 check_delivery。

    - 平台来源优先级：--platform > film.json.platform > intake.json.platform（推断会 warn）
    - 静态预检没有 probe：尺寸取 film.video / 当前画布；时长只取 work/timeline.json 的 total，
      没有就明确记 duration_unverified（skipped != 通过），不按字数猜时长。
    - 无平台 -> platform 块 status=n/a + platform_absent 警告（不默认 generic、不冒充通过）。
    - 认不出平台 id / check_delivery fail -> error 行（退出码 1）；其余提醒进 warns。
    返回 platform 块（失败时可能为 None）。
    """
    try:
        import platformcheck as PLT
    except Exception as e:                                # noqa: BLE001
        _warn(rows, "platform", "platformcheck.py 不可用（%s）：平台交付规格没查（不等于通过）" % e,
              "platform_check_unavailable")
        return None
    if intake_path is not None:
        ip = Path(intake_path).expanduser()
        try:
            intake = json.loads(ip.read_text(encoding="utf-8")) if ip.is_file() else None
        except (OSError, json.JSONDecodeError):
            intake = None
    else:
        intake = PLT.load_intake(work_dir)
    workload = Path(work_dir)
    width, height = PLT.delivery_size_from_film(script)
    duration, duration_source = None, "unknown"
    tl_candidates = [workload / "timeline.json"]
    try:
        cwd_tl = Path.cwd() / workload / "timeline.json"
        if cwd_tl.resolve() not in [x.resolve() for x in tl_candidates]:
            tl_candidates.append(cwd_tl)
    except OSError:
        pass
    for tlp in tl_candidates:
        if tlp.is_file():
            try:
                _tj = json.loads(tlp.read_text(encoding="utf-8"))
                _total = float(_tj.get("total")) if isinstance(_tj, dict) else 0.0
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                _total = 0.0
            if _total > 0:
                duration, duration_source = _total, "timeline"
                break
    try:
        resolved = PLT.resolve_platform(explicit=explicit, film=script, intake=intake)
    except ValueError as e:
        film_raw = str((script or {}).get("platform") or "").strip()
        raw = explicit.strip() if explicit else film_raw
        origin = (PLT.ORIGIN_EXPLICIT if explicit else
                  (PLT.ORIGIN_FILM if film_raw else PLT.ORIGIN_INTAKE))
        block = PLT.invalid_block(str(e), raw=raw, origin=origin)
    else:
        if resolved.get("id") is None:
            block = PLT.no_platform_block(resolved)
        else:
            safe, sub, lsize = (PLT.layout_safe_for(width, height) if width and height
                                else (None, None, None))
            block = PLT.check(resolved["id"], resolved=resolved, width=width, height=height,
                              duration_s=duration, duration_source=duration_source,
                              size_source=("film" if width and height else "unknown"),
                              layout_safe=safe, layout_sub_band=sub, layout_size=lsize)
    if block.get("status") == "n/a":
        _warn(rows, "platform", block.get("detail") or "未指定平台：平台规格检查 n/a（未执行）",
              "platform_absent")
    else:
        for f in block.get("fails") or []:
            _err(rows, "platform", f.get("message"), "platform_" + str(f.get("code")))
        for w in block.get("warns") or []:
            _warn(rows, "platform", w.get("message"), "platform_" + str(w.get("code")))
    return block


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="Tier 0 静态预检（0 帧）：filmcheck 全量 + 转场/版式/大字的出片前风险项")
    ap.add_argument("path", nargs="?", default="", help="film.json 路径（缺省找 cwd/film.json）")
    ap.add_argument("--design", default="", help="design.json 路径（缺省找 cwd/work/design.json）")
    ap.add_argument("--strict", action="store_true", help="warning 也算失败（退出码 1）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="机读输出")
    ap.add_argument("--scenes", default="",
                    help="自定义渲染器 scenes.py（缺省读技能内置 assets/scenes.py）")
    # 落盘一份给下游读：独立终检要拿 warning 清单逐条要答复（reviewscore.check_warn_answers），
    # 而 stdout 会被 make.py 吞掉/转发。--out 与 --json 写的是**同一份** payload（单一口径）。
    ap.add_argument("--out", dest="out_json", default="",
                    help="把机读结果同时写到这个路径（如 work/precheck.json）")
    ap.add_argument("--platform", default="",
                    help="显式目标平台 id/别名（优先级高于 film.json.platform 与 intake.json 推断）")
    ap.add_argument("--work", default="", help="work 目录（读 intake.json / timeline.json；缺省用 --design 的同级目录或 cwd/work）")
    ap.add_argument("--intake", default="", help="intake.json 路径（缺省 <work>/intake.json）")
    args = ap.parse_args(argv)
    if getattr(args, "scenes", ""):
        # 契约层（filmcheck）的容量/采集口径必须与**实际渲染用的** scenes.py 一致。
        FC._SCENES_PATH = Path(args.scenes).expanduser().resolve()

    path = Path(args.path).expanduser() if args.path else FC._default_path()
    if path is None or not path.exists():
        msg = "找不到 film.json：先 cd 到项目目录，或显式传路径"
        if args.as_json:
            sys.stdout.write(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) + "\n")
        else:
            print("[precheck] " + msg)
        return 2
    try:
        script = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        msg = "%s 不是合法 JSON：第 %d 行第 %d 列 %s" % (path, e.lineno, e.colno, e.msg)
        if args.as_json:
            sys.stdout.write(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) + "\n")
        else:
            print("[precheck] " + msg)
        return 2
    if FC._classify(script) != "film":
        msg = "这不是 film.json（顶层没有 title/lines）"
        if args.as_json:
            sys.stdout.write(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) + "\n")
        else:
            print("[precheck] " + msg)
        return 2

    # ---- 1) 契约（单一真源：filmcheck） ----
    rep = FC.Report()
    ctx = {"timeline": None}
    try:
        FC._check(script, FC.SCRIPT_SPEC, "$", rep, ctx)
        FC.check_cross(script, Path(path), rep, ctx)
    except Exception as e:                                    # noqa: BLE001
        # filmcheck 自己崩了也不能把「没查」写成「通过」。
        msg = "filmcheck 判定过程抛异常（契约这层没查成）：%s" % e
        if args.as_json:
            sys.stdout.write(json.dumps({"ok": False, "error": msg}, ensure_ascii=False) + "\n")
        else:
            print("[precheck] " + msg)
        return 1
    rows = []
    for e in rep.errors:
        rows.append(dict(level="error", path=e["path"], code=e.get("code", "invalid"),
                         message=e["message"]))
    for w in rep.warnings:
        rows.append(dict(level="warn", path=w["path"], code=w.get("code", "warning"),
                         message=w["message"]))

    # ---- 2) 设计层风险（可选：没有 design 就明说没查，不冒充通过） ----
    dpath = Path(args.design).expanduser() if args.design else None
    if dpath is None:
        guess = Path("work/design.json")
        if guess.is_file():
            dpath = guess
    design = None
    design_state = "absent"
    if dpath is not None and dpath.is_file():
        try:
            design = json.loads(dpath.read_text(encoding="utf-8"))
            design_state = "loaded"
        except (OSError, json.JSONDecodeError) as e:
            _warn(rows, str(dpath), "design.json 读不了（%s）：转场/字幕风险项未查" % e, "design_unreadable")
            design_state = "unreadable"
    else:
        _warn(rows, "$", "没有 design.json：转场/字幕/暗底 wipe 三项**没查**"
                         "（propose --confirm 之后带 --design work/design.json 重跑）", "design_absent")

    dark = False
    if isinstance(design, dict):
        dark = check_design(design, rows)

    # ---- 3) 版式节奏与大字号（脚本层） ----
    check_scene_rhythm(script, rows)
    check_speech_budget(script, rows, design if isinstance(design, dict) else None)  # 口播时长粗筛（只 warn；实测才是真源）
    check_text_repetition(script, rows)   # 同屏复述（sub vs 其它层）：0 帧静态查
    check_count_payload(script, rows)     # 标题数量词 vs 实际条目数：0 帧静态查
    bigs = check_craft(script, design if isinstance(design, dict) else None, rows)

    # ---- 4) 平台交付规格（G17 静态侧）：真正执行 platforms.check_delivery；没确认就记 skipped/n/a ----
    if args.work:
        work_dir = Path(args.work).expanduser()
    elif dpath is not None:
        work_dir = dpath.parent
    else:
        work_dir = Path("work")
    platform_block = check_platform(script, rows, work_dir=work_dir, explicit=args.platform,
                                    intake_path=(args.intake or None))

    errors = [r for r in rows if r["level"] == "error"]
    warns = [r for r in rows if r["level"] == "warn"]
    failed = bool(errors) or (bool(args.strict) and bool(warns))

    payload = {
        "ok": not failed, "file": str(path), "design": str(dpath) if dpath else "",
        "design_state": design_state, "dark": bool(dark), "bigs": bigs,
        "platform": platform_block,
        "errors": errors, "warnings": warns,
        "counts": {"errors": len(errors), "warnings": len(warns)},
    }
    if args.out_json:
        try:
            op = Path(args.out_json)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        except OSError as e:
            print("[precheck] WARN: --out 写不进去（%s）：%s（本次结论不受影响）" % (args.out_json, e))
    if args.as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        print("[precheck] %s" % path)
        if design_state == "loaded":
            print("   设计：%s（%s）" % (dpath, "深色主题" if dark else "浅色主题"))
        if isinstance(platform_block, dict) and platform_block.get("status") not in (None, "n/a"):
            print("   平台：%s（%s）" % (platform_block.get("name") or platform_block.get("id"),
                                      platform_block.get("status")))
        for r in errors:
            print("  [ERROR] %s: %s" % (r["path"], r["message"]))
        for r in warns:
            print("  [WARN]  %s: %s" % (r["path"], r["message"]))
        if not errors and not warns:
            print("  结论：静态预检通过（0 error / 0 warning）")
        else:
            tail = "（--strict：warning 也算失败）" if args.strict else ""
            print("  结论：%d error / %d warning%s%s"
                  % (len(errors), len(warns), " → 失败" if failed else " → 通过", tail))
        if errors:
            print("  先改上面 [ERROR] 再出片：这些在渲染阶段不会报错，只会让成片变差。")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
