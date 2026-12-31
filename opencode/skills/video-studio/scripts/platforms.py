# -*- coding: utf-8 -*-
"""platforms.py — 国内短视频平台交付规格矩阵 + 平台识别 + 交付前校验。

为什么需要这个文件
------------------
成片在平台侧被裁掉标题、卡在时长上限外、或者拿横屏素材直接发竖屏平台，都是
**渲染完、上传后**才发现的缺陷：重导要重排字幕、重混音、把门禁再跑一遍。
本文件把「交付规格」收成一份可执行的判据：出片参数定下来之后、真正渲染之前，
拿交付参数（目标画布、时长）比一遍，能当场拦下，而不是等观众告诉你「字被挡了」。

平台识别用来回答「这条片子准备发哪」。识别不出来就返回 None，**绝不默认按 generic
交付**——那是猜，猜错就是白做一版。

声明与实测分离（本文件最重要的一条纪律）
--------------------------------------
每条平台规格都有 source / verified_at 两个字段，含义固定：

  * official_verified —— 回到该平台官方帮助中心/开放文档逐条核对过。verified_at 是
                        核对月份，note 里必须写依据（URL / 文档名）。**本表目前 0 条**：
                        本次是移植，没有逐条打开官方文档核对。
  * observed         —— 从生产用规格表/公开资料移植（本表数据与 dsh-montagex 的
                        src/providers/platform-spec.ts 同源），没有回到官方核对。
                        verified_at 是数据快照月份，**不是官方确认日期**。
  * inferred         —— 没有可靠来源，或来源自相矛盾，是按画幅/经验推出来的。
                        --list 里必须显式标 ⚠️inferred；不得当官方规格对外引用。

还有一条同样重要：**safe_area 百分比全部是经验值**。平台不会公布「安全区占画面百分之几」，
这些数字是「避开状态栏 / 底部文案 / 评论按钮」的排版经验。即使某行 source=observed，
也只能说明尺寸/时长有生产规格表来源，安全区仍然是经验值。

已知的数据矛盾（诚实记账，不悄悄改数）
-------------------------------------
视频号 1080x1260 的实际画幅比是 6:7（≈0.857），与声明的 aspect="3:4"（0.75）相差约 14%，
超过本文件 2% 的比例容差。本文件保留任务书给的原值，但把**尺寸当几何真值**：
check_delivery 的比例判定以 size 为准，aspect 只用于人读和画幅方向提示；该行 note 里
写明了这个矛盾。要么它其实是封面尺寸，要么 aspect 写错了——两种都需要人工核对后改。

用法
----
    python platforms.py --list
    python platforms.py --detect "发到抖音"
    python platforms.py --check douyin --w 1080 --h 1920 --dur 60
    python platforms.py --selftest

退出码
------
    0  正常：--list / --detect（包括没识别出来）/ --check 全部通过 / --selftest 全 PASS
    1  --check 有 fail，或 --selftest 有 FAIL
    2  用法错误：未知平台 id、缺参数、宽度/时长非法
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import io
import sys
import unicodedata

# ---------------------------------------------------------------- 来源三档

SOURCE_OFFICIAL = "official_verified"
SOURCE_OBSERVED = "observed"
SOURCE_INFERRED = "inferred"
SOURCE_LEVELS = (SOURCE_OFFICIAL, SOURCE_OBSERVED, SOURCE_INFERRED)

# 平台声明顺序：detect_platform 同分时按这个顺序取先者，保证结果确定可复现。
# generic 放最后：它是兜底项，只有显式指定时才会被用到，不参与「猜」。
PLATFORM_ORDER = (
    "douyin",
    "wechat-channels",
    "xiaohongshu",
    "bilibili",
    "kuaishou",
    "generic",
)

# 画幅容差：任务书要求「比例差 > 2% fail」。2% 是给「1080x1920 的 9:16 与 1080x1430
# 这类手滑尺寸」留的余量；差得更多就不是同一画幅了，平台会补边或裁切。
ASPECT_TOL = 0.02

# 时长上限本次没有核对的平台：max_duration_s=None 在这几行**不是「无上限」**，
# 而是「不知道上限」。check_delivery 会显式给一条 warn，绝不静默当通过。
DURATION_LIMIT_UNVERIFIED = frozenset(("wechat-channels", "xiaohongshu"))

# 规格矩阵。字段说明：
#   name            中文名（打印用）
#   size            (宽, 高) 像素，交付画布必须完全相等（等比缩放需人工确认）
#   aspect          "w:h" 人类可读画幅；几何判定以 size 为准（见模块头「已知矛盾」）
#   max_duration_s  时长上限（秒）；None 的含义看该行 note：generic 是「无上限」，
#                   DURATION_LIMIT_UNVERIFIED 里的平台是「未核对」
#   safe_area       安全区四边占比（top/bottom/left/right_pct，0–100，各边独立）
#   note            一句话人话说明
#   source          来源三档之一（见模块头）
#   verified_at     核对月份；inferred 的行写「未核对」（没有核对日期可写）
PLATFORMS = {
    "douyin": {
        "name": "抖音",
        "size": (1080, 1920),
        "aspect": "9:16",
        "max_duration_s": 180.0,
        "safe_area": {"top_pct": 15.0, "bottom_pct": 15.0,
                      "left_pct": 0.0, "right_pct": 0.0},
        "note": "竖屏主战场：上下各让 15% 避开状态栏与底部文案区。",
        "source": SOURCE_OBSERVED,
        "verified_at": "2026-12",
    },
    "wechat-channels": {
        "name": "视频号",
        "size": (1080, 1260),
        "aspect": "3:4",
        "max_duration_s": None,
        "safe_area": {"top_pct": 0.0, "bottom_pct": 18.0,
                      "left_pct": 0.0, "right_pct": 0.0},
        "note": "微信生态入口；1080x1260 实为 6:7，与声明 3:4 不自洽（比例按尺寸判），时长上限未核对。",
        "source": SOURCE_INFERRED,
        "verified_at": "未核对",
    },
    "xiaohongshu": {
        "name": "小红书",
        "size": (1080, 1440),
        "aspect": "3:4",
        "max_duration_s": None,
        "safe_area": {"top_pct": 0.0, "bottom_pct": 20.0,
                      "left_pct": 0.0, "right_pct": 0.0},
        "note": "种草向 3:4 竖版：底部让 20% 避开标题与互动区；时长上限未核对。",
        "source": SOURCE_OBSERVED,
        "verified_at": "2026-12",
    },
    "bilibili": {
        "name": "B 站",
        "size": (1920, 1080),
        "aspect": "16:9",
        "max_duration_s": 3600.0,
        "safe_area": {"top_pct": 12.0, "bottom_pct": 12.0,
                      "left_pct": 12.0, "right_pct": 12.0},
        "note": "横屏长视频：四周各让 12%；超过 3600s 需要分 P 或申请长视频权限。",
        "source": SOURCE_OBSERVED,
        "verified_at": "2026-12",
    },
    "kuaishou": {
        "name": "快手",
        "size": (1080, 1920),
        "aspect": "9:16",
        "max_duration_s": 300.0,
        "safe_area": {"top_pct": 0.0, "bottom_pct": 15.0,
                      "left_pct": 0.0, "right_pct": 0.0},
        "note": "老铁向竖屏：底部让 15% 避开评论区。",
        "source": SOURCE_OBSERVED,
        "verified_at": "2026-12",
    },
    "generic": {
        "name": "通用（无平台约束）",
        "size": (1920, 1080),
        "aspect": "16:9",
        "max_duration_s": None,
        "safe_area": {"top_pct": 0.0, "bottom_pct": 0.0,
                      "left_pct": 0.0, "right_pct": 0.0},
        "note": "通用兜底：1920x1080、16:9、不限时长；只在明确没有平台约束时用。",
        "source": SOURCE_INFERRED,
        "verified_at": "未核对",
    },
}


# ---------------------------------------------------------------- 归一化与别名

def _norm(text):
    """NFKC 归一 + 小写 + 去掉全部空白。

    为什么三步都要：中文文案里平台名常被写成「抖 音」「Ｂ 站」，英文有大写
    「Douyin」，全角符号来自微信输入法。不归一的话它们都命中不了关键词表。
    """
    normalized = unicodedata.normalize("NFKC", str(text)).lower()
    return "".join(normalized.split())


# 关键词表：权重按「判别力」给。只收判别力足够的词——
# 不收 "短视频"（每个平台都发短视频）、不收 "dy"/"ks"（会命中英文单词内部），
# 否则普通文案会被猜成平台，猜错比不猜更糟。
_KEYWORDS = (
    ("douyin", (("抖音", 10.0), ("douyin", 8.0), ("抖音号", 8.0), ("竖屏短视频", 4.0))),
    ("wechat-channels", (("微信视频号", 12.0), ("视频号", 10.0), ("微信", 5.0), ("wechat", 4.0))),
    ("xiaohongshu", (("小红书", 10.0), ("红书", 7.0), ("种草", 4.0), ("xiaohongshu", 8.0), ("xhs", 6.0))),
    ("bilibili", (("哔哩哔哩", 12.0), ("bilibili", 10.0), ("b站", 10.0), ("小破站", 8.0))),
    ("kuaishou", (("快手", 10.0), ("kuaishou", 8.0))),
)
_KEYWORDS_NORM = tuple(
    (pid, tuple((_norm(keyword), weight) for keyword, weight in keywords))
    for pid, keywords in _KEYWORDS
)

# 平台 id 别名：允许 --check 抖音 / --check b站 这类写法。表里的键都已归一化。
_ALIASES = {
    "抖音": "douyin",
    "视频号": "wechat-channels",
    "微信": "wechat-channels",
    "wechat": "wechat-channels",
    # 发布矩阵（publishkit）按产品名 shipinhao 取「视频号」规格：别名指向唯一真源 wechat-channels，
    # 不另立规格行——否则同一平台两份数值早晚漂移。canonical_id("shipinhao") == "wechat-channels"。
    "shipinhao": "wechat-channels",
    "小红书": "xiaohongshu",
    "xhs": "xiaohongshu",
    "b站": "bilibili",
    "哔哩哔哩": "bilibili",
    "bilibili": "bilibili",
    "快手": "kuaishou",
    "kuaishou": "kuaishou",
    "通用": "generic",
    "generic": "generic",
}


def _canonical(platform_id):
    """把 id/别名解析成 PLATFORMS 的规范键；None/空串返回 None；未知 id 抛 ValueError。"""
    if platform_id is None:
        return None
    if not isinstance(platform_id, str):
        raise ValueError("platform_id 必须是字符串或 None，收到 %s" % type(platform_id).__name__)
    key = _norm(platform_id)
    if key == "":
        return None
    key = _ALIASES.get(key, key)
    if key not in PLATFORMS:
        raise ValueError(
            "未知平台 id %r；可用 id：%s；也接受别名：%s"
            % (platform_id, " / ".join(PLATFORM_ORDER), " / ".join(sorted(_ALIASES)))
        )
    return key


def canonical_id(platform_id):
    """公开的规范化入口：别名/大小写 -> 规范 id；None/空串 -> None；未知 -> ValueError。"""
    return _canonical(platform_id)


# ---------------------------------------------------------------- 平台识别

def score_platforms(text):
    """返回 {平台 id: 关键词总分}。

    对外暴露是为了让「为什么识别成这个平台」可查（--detect 会打印它）；
    普通调用请用 detect_platform。
    """
    scores = {pid: 0.0 for pid in PLATFORM_ORDER}
    if text is None:
        return scores
    normalized = _norm(text)
    if not normalized:
        return scores
    for pid, keywords in _KEYWORDS_NORM:
        total = 0.0
        for keyword, weight in keywords:
            if keyword in normalized:
                total += weight
        scores[pid] = total
    return scores


def detect_platform(text):
    """按关键词打分识别平台：最高分胜出，都不命中返回 None。

    同分时按 PLATFORM_ORDER 取先者（抖音 > 视频号 > 小红书 > B 站 > 快手），
    保证同一段文本永远得到同一个答案。识别不出来返回 None，调用方必须自己
    指定平台——不要拿 generic 糊过去。
    """
    scores = score_platforms(text)
    best_id = None
    best_score = 0.0
    for pid in PLATFORM_ORDER:
        if scores[pid] > best_score:
            best_id = pid
            best_score = scores[pid]
    return best_id


# ---------------------------------------------------------------- 规格查询

def spec_for(platform_id):
    """按 id/别名取平台规格的**副本**；None/空串返回 None；未知 id 抛 ValueError。

    返回副本而不是原字典：调用方改自己的局部变量不该污染全局矩阵（否则一次
    「试改一下」就把单一真源改了，后面所有判定都跟着错）。
    """
    canonical = _canonical(platform_id)
    if canonical is None:
        return None
    return copy.deepcopy(PLATFORMS[canonical])


def _as_int(value, name):
    """转正整数入参；非法值抛 ValueError（参数错误，不是交付缺陷）。"""
    if isinstance(value, bool):
        raise ValueError("%s 必须是整数，收到布尔值 %r" % (name, value))
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("%s 必须是整数，收到 %r" % (name, value))
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s 必须是整数，收到 %r" % (name, value)) from exc
    return number


def _as_positive_float(value, name):
    """转正浮点入参；0/负数/非数字抛 ValueError。"""
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("%s 必须是数字，收到 %r" % (name, value)) from exc
    if not number > 0.0:
        raise ValueError("%s 必须 > 0（0 或负数是参数错误，不是交付缺陷），收到 %r" % (name, value))
    return number


def _as_pct(safe_area, key):
    """取安全区百分比并校验区间 [0, 100)。"""
    raw = safe_area.get(key)
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("safe_area.%s 不是数字：%r" % (key, raw)) from exc
    if value < 0.0 or value >= 100.0:
        raise ValueError("safe_area.%s=%r 必须在 [0, 100) 内" % (key, value))
    return value


def safe_rect(platform_id, w, h):
    """按平台安全区百分比，把 w x h 画布换算成像素安全矩形 (x0, y0, x1, y1)。

    百分比语义（与 PLATFORMS 的字段一一对应，四边互不重叠）：
      top_pct    顶部让出的高度占比 -> y0 = round(h * top_pct / 100)
      bottom_pct 底部让出的高度占比 -> y1 = h - round(h * bottom_pct / 100)
      left_pct   左侧让出的宽度占比 -> x0 = round(w * left_pct / 100)
      right_pct  右侧让出的宽度占比 -> x1 = w - round(w * right_pct / 100)

    返回值是 int 像素，可直接喂给绘制/裁切；四舍五入到最近像素（half 向上，Python 默认）。
    """
    canonical = _canonical(platform_id)
    if canonical is None:
        raise ValueError("safe_rect 需要明确的平台 id（platform_id=None/空串不合法）")
    w = _as_int(w, "w")
    h = _as_int(h, "h")
    if w <= 0 or h <= 0:
        raise ValueError("w/h 必须为正整数，收到 %dx%d" % (w, h))
    safe_area = PLATFORMS[canonical]["safe_area"]
    top = _as_pct(safe_area, "top_pct")
    bottom = _as_pct(safe_area, "bottom_pct")
    left = _as_pct(safe_area, "left_pct")
    right = _as_pct(safe_area, "right_pct")
    if top + bottom >= 100.0 or left + right >= 100.0:
        raise ValueError(
            "安全区百分比把画布吃完了：上%.1f+下%.1f / 左%.1f+右%.1f"
            % (top, bottom, left, right)
        )
    x0 = int(round(w * left / 100.0))
    x1 = w - int(round(w * right / 100.0))
    y0 = int(round(h * top / 100.0))
    y1 = h - int(round(h * bottom / 100.0))
    return (x0, y0, x1, y1)


# ---------------------------------------------------------------- 交付校验

def _finding(code, message):
    """统一 fail/warn 条目结构：code 稳定可判，message 人话可修。"""
    return {"code": code, "message": message}


def _orientation_of(ratio):
    """按宽高比分类画幅方向：方形留 ±2% 余量（1080x1080 与 1080x1070 都算方形）。"""
    if ratio < 0.98:
        return "portrait"
    if ratio > 1.02:
        return "landscape"
    return "square"


def _orientation_message(expected, actual, exp_w, exp_h, width, height):
    """画幅方向不一致时的 warn 文案；方形/竖屏混用要单独点明。"""
    labels = {"portrait": "竖屏", "landscape": "横屏", "square": "方形"}
    pair = {expected, actual}
    mixed = "方形/竖屏混用" if pair == {"portrait", "square"} else "画幅方向不一致"
    advice = {
        ("portrait", "square"): "方屏发竖屏平台会上下补黑边（或内容被缩小），按平台竖屏画布重排",
        ("portrait", "landscape"): "横屏发竖屏平台会被裁掉两侧（或缩成小窗口），按平台竖屏画布重排",
        ("landscape", "portrait"): "竖屏发横屏平台两侧大面积留黑边，按平台横屏画布重排",
        ("landscape", "square"): "方屏发横屏平台会左右补黑边，按平台横屏画布重排",
        ("square", "portrait"): "平台给的是方形位，竖屏内容会被上下裁切",
        ("square", "landscape"): "平台给的是方形位，横屏内容会被左右裁切",
    }.get((expected, actual), "按平台画幅重排后再导出")
    return "%s：平台要%s（参考 %dx%d），交付是%s（%dx%d）；%s" % (
        mixed, labels[expected], exp_w, exp_h, labels[actual], width, height, advice
    )


def check_delivery(platform_id, *, width, height, duration_s):
    """把交付参数与平台规格比一遍，返回 {ok, fails, warns}。

    判据（与任务书一一对应）：
      * 尺寸必须完全等于规格 -> 不等 fail（code=size_mismatch）；
      * 画幅比与规格相差 > 2% -> fail（code=aspect_mismatch，比例以 size 为真值）；
      * 时长超过上限 -> fail（code=duration_exceeded）；上限未核对的平台给 warn；
      * 画幅方向不一致（含方形/竖屏混用）-> warn（code=orientation_mixed）。

    fails/warns 是 [{code, message}]：code 稳定可判，message 是能照着修的说明。
    ok = 没有 fail；warn 不改判定，但「未核对」类 warn 表示那一项**没有查**，不是通过。
    """
    canonical = _canonical(platform_id)
    if canonical is None:
        raise ValueError("check_delivery 需要明确的平台 id（platform_id=None/空串不合法）")
    spec = PLATFORMS[canonical]
    width = _as_int(width, "width")
    height = _as_int(height, "height")
    if width <= 0 or height <= 0:
        raise ValueError("width/height 必须为正整数，收到 %dx%d" % (width, height))
    duration = _as_positive_float(duration_s, "duration_s")

    fails = []
    warns = []

    exp_w, exp_h = spec["size"]
    if (width, height) != (exp_w, exp_h):
        fails.append(_finding(
            "size_mismatch",
            "尺寸不符：交付 %dx%d，%s 要求 %dx%d；按目标画布重出"
            "（平台若允许等比缩放，如 %dx%d，需人工确认后再放过）"
            % (width, height, spec["name"], exp_w, exp_h,
               max(1, exp_w // 2), max(1, exp_h // 2)),
        ))

    exp_ratio = float(exp_w) / float(exp_h)
    act_ratio = float(width) / float(height)
    ratio_diff = abs(act_ratio - exp_ratio) / exp_ratio
    if ratio_diff > ASPECT_TOL:
        fails.append(_finding(
            "aspect_mismatch",
            "画幅比不符：交付 %dx%d（%.4f）与规格 %dx%d（%.4f）相差 %.1f%%，超过 %.0f%% 容差；按 %s 画幅重出"
            % (width, height, act_ratio, exp_w, exp_h, exp_ratio,
               ratio_diff * 100.0, ASPECT_TOL * 100.0, spec["aspect"]),
        ))

    limit = spec["max_duration_s"]
    if limit is not None:
        limit = float(limit)
        if duration > limit:
            fails.append(_finding(
                "duration_exceeded",
                "时长超限：%.2fs 超过 %s 上限 %.0fs（超 %.2fs）；剪到 %.0fs 以内或拆成多段"
                % (duration, spec["name"], limit, duration - limit, limit),
            ))
    elif canonical in DURATION_LIMIT_UNVERIFIED:
        warns.append(_finding(
            "duration_limit_unverified",
            "时长上限未核对：%s 的 max_duration_s 本次没有来源（None 不等于「无上限」），"
            "这一项没查；发布前到平台帮助中心确认" % spec["name"],
        ))

    exp_orientation = _orientation_of(exp_ratio)
    act_orientation = _orientation_of(act_ratio)
    if exp_orientation != act_orientation:
        warns.append(_finding(
            "orientation_mixed",
            _orientation_message(exp_orientation, act_orientation, exp_w, exp_h, width, height),
        ))

    return {"ok": not fails, "fails": fails, "warns": warns}


# ---------------------------------------------------------------- 打印与 CLI

def _can_encode(stream, text):
    """当前流编码能否直接装下 text（装不下就会 UnicodeEncodeError）。"""
    encoding = getattr(stream, "encoding", None) or "ascii"
    try:
        text.encode(encoding)
        return True
    except (LookupError, UnicodeEncodeError):
        return False


def _utf8_stdout():
    """需要时把 stdout/stderr 切到 UTF-8（与 stdio_setup.py 同一口径，本地实现避免 import 仓库模块）。

    --list / --help 会打印 ⚠️ 这类 GBK 里没有的字符。Windows 上被重定向到管道/文件时
    默认 cp936，直接写会 UnicodeEncodeError 把脚本打崩。判据分两种：
      * 不是 tty（管道/日志/CI）：按仓库惯例切 UTF-8；
      * 是 tty 但当前编码装不下 ⚠️（如 MSYS 的 /dev/null 报 isatty=True 而编码仍是 gbk）：
        同样切 UTF-8，否则打印到坏字符就崩。
    真终端且编码装得下时保持用户原编码不动。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None:
                continue
            if not stream.isatty() or not _can_encode(stream, "\u26a0"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                  # noqa: BLE001
            pass


def _duration_text(platform_id, spec):
    """时长上限的人类可读写法：数字 / 无上限（generic）/ 未核对。"""
    limit = spec["max_duration_s"]
    if limit is None:
        return "无上限" if platform_id == "generic" else "未核对"
    return "%gs" % float(limit)


def _safe_area_text(spec):
    """安全区四边占比的紧凑写法：上/下/左/右。"""
    safe_area = spec["safe_area"]
    return "%g/%g/%g/%g" % (
        safe_area["top_pct"], safe_area["bottom_pct"],
        safe_area["left_pct"], safe_area["right_pct"],
    )


def _source_text(source):
    """inferred 的行必须显式标 ⚠️，不许混在正常来源里看不出来。"""
    return "⚠️inferred" if source == SOURCE_INFERRED else source


def _display_width(text):
    """终端显示宽度：CJK 全角/宽字符按 2 列算，否则表格会歪。"""
    width = 0
    for char in str(text):
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _pad(text, width):
    """按显示宽度右补空格。"""
    text = str(text)
    return text + " " * max(0, width - _display_width(text))


def _print_table(headers, rows):
    """固定列宽表格（列宽取表头与全部单元格的最大显示宽度）。"""
    widths = []
    for index, head in enumerate(headers):
        width = _display_width(head)
        for row in rows:
            width = max(width, _display_width(row[index]))
        widths.append(width)
    print("  ".join(_pad(head, width) for head, width in zip(headers, widths)).rstrip())
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(_pad(cell, width) for cell, width in zip(row, widths)).rstrip())


def summary_lines():
    """每平台一行人读文本（含 ⚠️inferred 标记）。**兼容入口**：给 selfcheck 与诊断用。

    本模块的正式输出是 format_platform_row / --list 的表格；这里只是把同一份数据
    压成一行一条，保证"声明与实测分离"的标记在**任何**调用形式下都看得见。
    """
    out = []
    for pid in PLATFORM_ORDER:
        spec = PLATFORMS[pid]
        size = spec.get("size") or (0, 0)
        sa = spec.get("safe_area") or {}
        out.append("%s = %s %dx%d %s 上限 %s 安全区 上%.0f%%/下%.0f%%/左%.0f%%/右%.0f%% [%s]"
                   % (pid, spec.get("name") or pid, int(size[0]), int(size[1]),
                      spec.get("aspect") or "", _duration_text(pid, spec),
                      _as_pct(sa, "top_pct"), _as_pct(sa, "bottom_pct"),
                      _as_pct(sa, "left_pct"), _as_pct(sa, "right_pct"),
                      _source_text(spec.get("source"))))
    return out


def format_platform_row(platform_id):
    """一行平台规格（--list 用）。"""
    spec = PLATFORMS[platform_id]
    return [
        platform_id,
        spec["name"],
        "%dx%d" % (spec["size"][0], spec["size"][1]),
        spec["aspect"],
        _duration_text(platform_id, spec),
        _safe_area_text(spec),
        _source_text(spec["source"]),
        spec["verified_at"],
        spec["note"],
    ]


def _cmd_list():
    """--list：表格打印全部平台，含 source / verified_at，inferred 显式标 ⚠️。"""
    print("国内短视频平台交付规格（platforms.py，共 %d 条）" % len(PLATFORM_ORDER))
    print("来源三档：official_verified=官方文档逐条核对过（本表 0 条）；"
          "observed=生产规格表/公开资料移植（二手，未回官方核对）；"
          "inferred=没有来源或自相矛盾（标 ⚠️，不能当官方规格用）")
    print("")
    headers = ["id", "平台", "尺寸", "画幅", "时长上限", "安全区 上/下/左/右 %",
               "source", "verified_at", "说明"]
    rows = [format_platform_row(platform_id) for platform_id in PLATFORM_ORDER]
    _print_table(headers, rows)
    print("")
    print("声明与实测分离：")
    print("  · 本表没有任何一条 official_verified；所有数值都从二手规格表移植，未逐条回官方帮助中心核对。")
    print("  · safe_area 百分比全部是经验值（避开状态栏/底部文案/评论按钮），平台不公布这类数字。")
    print("  · 时长上限写「未核对」的两条：max_duration_s=None 不是「无上限」，check_delivery 会给 warn。")
    print("  · 视频号 1080x1260 实为 6:7，与声明 aspect=3:4 不自洽；比例判定以 size 为准（见该行说明）。")
    return 0


def _scores_text(scores):
    """按声明顺序打印各平台得分（--detect 未命中时给证据）。"""
    return "、".join("%s=%g" % (pid, scores[pid]) for pid in PLATFORM_ORDER)


def _cmd_detect(text):
    """--detect：打印识别结果；没识别出来明确说 none，不默认 generic。"""
    platform_id = detect_platform(text)
    print("文本：%s" % text)
    if platform_id is None:
        print("识别：none（没有命中任何平台关键词；各平台得分 %s）" % _scores_text(score_platforms(text)))
        print("      不默认按 generic 交付——先人工确定平台，再用 --check <platform> 校验。")
        return 0
    spec = PLATFORMS[platform_id]
    print("识别：%s（%s）%s %dx%d，时长上限 %s" % (
        platform_id, spec["name"], spec["aspect"],
        spec["size"][0], spec["size"][1], _duration_text(platform_id, spec),
    ))
    print("      校验示例：python platforms.py --check %s --w %d --h %d --dur 60"
          % (platform_id, spec["size"][0], spec["size"][1]))
    return 0


def _cmd_check(platform_id, width, height, duration_s):
    """--check：打印规格/交付/结论；有 fail 返回 1，参数错误返回 2。"""
    try:
        canonical = _canonical(platform_id)
        result = check_delivery(platform_id, width=width, height=height, duration_s=duration_s)
    except ValueError as exc:
        print("错误：%s" % exc)
        return 2
    if canonical is None:
        print("错误：--check 需要明确的平台 id（不能为空）")
        return 2
    spec = PLATFORMS[canonical]
    print("平台：%s（%s）%s %dx%d，时长上限 %s" % (
        canonical, spec["name"], spec["aspect"],
        spec["size"][0], spec["size"][1], _duration_text(canonical, spec),
    ))
    print("交付：%dx%d，%.2fs" % (width, height, float(duration_s)))
    if result["ok"]:
        print("结果：PASS（尺寸 / 画幅 / 时长都在规格内）")
    else:
        print("结果：FAIL（%d 项）" % len(result["fails"]))
    for item in result["fails"]:
        print("  [fail] %s：%s" % (item["code"], item["message"]))
    for item in result["warns"]:
        print("  [warn] %s：%s" % (item["code"], item["message"]))
    if result["warns"]:
        print("  说明：warn 不改变本次判定；但「未核对」类 warn 表示那一项**没有查**，不是通过。")
    return 0 if result["ok"] else 1


def main(argv=None):
    """CLI 入口；返回退出码（0 正常 / 1 校验失败 / 2 用法错误）。"""
    _utf8_stdout()
    parser = argparse.ArgumentParser(
        prog="platforms.py",
        description="国内短视频平台交付规格矩阵：查规格、识别平台、校验交付参数",
        epilog=(
            "示例：\n"
            "  python platforms.py --list\n"
            "  python platforms.py --detect \"发到抖音\"\n"
            "  python platforms.py --check douyin --w 1080 --h 1920 --dur 60\n"
            "  python platforms.py --selftest"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--list", action="store_true", dest="list_",
                        help="表格打印全部平台规格（含 source/verified_at，inferred 标 ⚠️）")
    parser.add_argument("--detect", metavar="TEXT", default=None,
                        help="按关键词识别文本准备发哪个平台；识别不出来返回 none")
    parser.add_argument("--check", metavar="PLATFORM", default=None,
                        help="校验交付参数，如 --check douyin --w 1080 --h 1920 --dur 60")
    parser.add_argument("--w", type=int, default=None, help="交付画布宽（像素）")
    parser.add_argument("--h", type=int, default=None, help="交付画布高（像素）")
    parser.add_argument("--dur", type=float, default=None, help="交付时长（秒）")
    parser.add_argument("--selftest", action="store_true",
                        help="跑内置自检（纯标准库、不联网、<3 s，逐条 PASS/FAIL）")
    args = parser.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.list_:
        return _cmd_list()
    if args.detect is not None:
        return _cmd_detect(args.detect)
    if args.check is not None:
        missing = []
        if args.w is None:
            missing.append("--w")
        if args.h is None:
            missing.append("--h")
        if args.dur is None:
            missing.append("--dur")
        if missing:
            parser.error("--check 需要 %s（例：--check douyin --w 1080 --h 1920 --dur 60）"
                         % " ".join(missing))
        return _cmd_check(args.check, args.w, args.h, args.dur)
    parser.print_help()
    return 2


# ---------------------------------------------------------------- 自检

def _capture_main(argv):
    """跑 main(argv) 并把 stdout 抓成字符串；selftest 用，不启子进程。"""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(argv)
    return code, buffer.getvalue()


def selftest():
    """内置自检：纯标准库、不联网、不依赖当前目录；每条打印 PASS/FAIL 与实测值。"""
    results = []

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as exc:                           # noqa: BLE001
            ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
        status = "PASS" if ok else "FAIL"
        results.append((name, status, detail))
        print("  [%s] %-30s %s" % (status, name, detail))

    def c_matrix():
        bad = []
        for platform_id in PLATFORM_ORDER:
            spec = PLATFORMS[platform_id]
            for key in ("name", "size", "aspect", "max_duration_s",
                        "safe_area", "note", "source", "verified_at"):
                if key not in spec:
                    bad.append("%s 缺字段 %s" % (platform_id, key))
            if set(spec["safe_area"]) != {"top_pct", "bottom_pct", "left_pct", "right_pct"}:
                bad.append("%s safe_area 字段不对：%r" % (platform_id, sorted(spec["safe_area"])))
            if spec["source"] not in SOURCE_LEVELS:
                bad.append("%s source 不在枚举内：%r" % (platform_id, spec["source"]))
            if not isinstance(spec["verified_at"], str) or not spec["verified_at"]:
                bad.append("%s verified_at 不是非空字符串" % platform_id)
            if len(spec["size"]) != 2 or any(not isinstance(v, int) for v in spec["size"]):
                bad.append("%s size 不是两个整数" % platform_id)
            parts = str(spec["aspect"]).split(":")
            if len(parts) != 2 or not all(part.isdigit() for part in parts):
                bad.append("%s aspect 不是 w:h 形式：%r" % (platform_id, spec["aspect"]))
        if list(PLATFORMS) != list(PLATFORM_ORDER):
            bad.append("PLATFORMS 的键/顺序与 PLATFORM_ORDER 不一致")
        if bad:
            return False, "；".join(bad)
        return True, "6 个平台 × 8 字段齐全；source 全在枚举内；aspect 都是 w:h"

    def c_data():
        want = {
            "douyin": ((1080, 1920), "9:16", 180.0,
                       {"top_pct": 15.0, "bottom_pct": 15.0, "left_pct": 0.0, "right_pct": 0.0}),
            "wechat-channels": ((1080, 1260), "3:4", None,
                                {"top_pct": 0.0, "bottom_pct": 18.0, "left_pct": 0.0, "right_pct": 0.0}),
            "xiaohongshu": ((1080, 1440), "3:4", None,
                            {"top_pct": 0.0, "bottom_pct": 20.0, "left_pct": 0.0, "right_pct": 0.0}),
            "bilibili": ((1920, 1080), "16:9", 3600.0,
                         {"top_pct": 12.0, "bottom_pct": 12.0, "left_pct": 12.0, "right_pct": 12.0}),
            "kuaishou": ((1080, 1920), "9:16", 300.0,
                         {"top_pct": 0.0, "bottom_pct": 15.0, "left_pct": 0.0, "right_pct": 0.0}),
            "generic": ((1920, 1080), "16:9", None,
                        {"top_pct": 0.0, "bottom_pct": 0.0, "left_pct": 0.0, "right_pct": 0.0}),
        }
        bad = []
        for platform_id, (size, aspect, limit, safe_area) in want.items():
            spec = PLATFORMS[platform_id]
            if tuple(spec["size"]) != size:
                bad.append("%s size=%r != %r" % (platform_id, spec["size"], size))
            if spec["aspect"] != aspect:
                bad.append("%s aspect=%r != %r" % (platform_id, spec["aspect"], aspect))
            if spec["max_duration_s"] != limit:
                bad.append("%s max_duration_s=%r != %r" % (platform_id, spec["max_duration_s"], limit))
            if spec["safe_area"] != safe_area:
                bad.append("%s safe_area=%r != %r" % (platform_id, spec["safe_area"], safe_area))
        if bad:
            return False, "；".join(bad)
        return True, "6 条数值与任务书逐条一致（视频号 1080x1260 与 3:4 的矛盾见 note）"

    def c_detect_cn():
        cases = [
            ("发到抖音", "douyin"),
            ("做条小红书的", "xiaohongshu"),
            ("发到视频号", "wechat-channels"),
            ("传 B 站", "bilibili"),
            ("发个快手", "kuaishou"),
            ("这是一条竖屏短视频", "douyin"),
            ("红书种草笔记", "xiaohongshu"),
        ]
        bad = []
        for text, expect in cases:
            got = detect_platform(text)
            if got != expect:
                bad.append("%r -> %r（期望 %r）" % (text, got, expect))
        if bad:
            return False, "；".join(bad)
        return True, "%d 条中文关键词全命中（含「发到抖音」「做条小红书的」）" % len(cases)

    def c_detect_latin():
        cases = [
            ("Douyin", "douyin"),
            ("bilibili 投稿", "bilibili"),
            ("B 站", "bilibili"),
            ("B站", "bilibili"),
            ("XHS 笔记", "xiaohongshu"),
            ("Xiaohongshu", "xiaohongshu"),
            ("WeChat Channels", "wechat-channels"),
            ("Kuaishou", "kuaishou"),
        ]
        bad = []
        for text, expect in cases:
            got = detect_platform(text)
            if got != expect:
                bad.append("%r -> %r（期望 %r）" % (text, got, expect))
        if bad:
            return False, "；".join(bad)
        return True, "8 条英文/大小写/带空格写法全命中（NFKC+小写+去空白）"

    def c_detect_none():
        texts = ["放网页上做背景", "公司年会记录", "", "   "]
        got = [detect_platform(text) for text in texts]
        if any(item is not None for item in got):
            return False, "不含平台关键词的文本被猜成平台：%r" % got
        return True, "4 条不含平台关键词的文本都返回 None"

    def c_detect_score():
        got = detect_platform("抖音和微信视频号都发")
        if got != "wechat-channels":
            return False, "多平台文本应按总分取视频号，实际 %r" % got
        scores = score_platforms("抖音和微信视频号都发")
        if scores["douyin"] != 10.0 or scores["wechat-channels"] <= scores["douyin"]:
            return False, "得分不对：%r" % scores
        first = detect_platform("抖音快手")
        second = detect_platform("快手抖音")
        if first != "douyin" or second != "douyin":
            return False, "同分应按声明顺序取抖音，实际 %r / %r" % (first, second)
        return True, "总分：抖音 %g vs 视频号 %g；同分文本两种写法都稳定取抖音" % (
            scores["douyin"], scores["wechat-channels"])

    def c_spec_for():
        spec = spec_for("douyin")
        if not isinstance(spec, dict) or spec["name"] != "抖音":
            return False, "spec_for(douyin) 取不到规格：%r" % (spec,)
        if spec_for(None) is not None or spec_for("") is not None:
            return False, "None/空串应返回 None"
        alias = spec_for("抖音")
        if alias is None or alias["name"] != "抖音":
            return False, "中文别名取不到规格：%r" % (alias,)
        spec["name"] = "被调用方改了"
        if PLATFORMS["douyin"]["name"] != "抖音":
            return False, "返回值不是副本：改了它污染了全局矩阵"
        try:
            spec_for("douyin2")
        except ValueError as exc:
            if "douyin2" not in str(exc):
                return False, "ValueError 没带未知 id：%s" % exc
        else:
            return False, "未知 id 没抛 ValueError（静默回落了）"
        alias_sp = spec_for("shipinhao")
        if alias_sp is None or alias_sp["name"] != "视频号":
            return False, "shipinhao 别名未指向视频号（wechat-channels）规格：%r" % (alias_sp,)
        return True, "已知 id/别名取到副本（含 shipinhao→wechat-channels）；None/空串->None；未知 id->ValueError"

    def c_safe_rect():
        cases = [
            ("douyin", 1080, 1920, (0, 288, 1080, 1632)),
            ("douyin", 540, 960, (0, 144, 540, 816)),
            ("bilibili", 1920, 1080, (230, 130, 1690, 950)),
            ("xiaohongshu", 1080, 1440, (0, 0, 1080, 1152)),
            ("kuaishou", 1080, 1920, (0, 0, 1080, 1632)),
            ("generic", 1920, 1080, (0, 0, 1920, 1080)),
        ]
        bad = []
        for platform_id, width, height, expect in cases:
            got = safe_rect(platform_id, width, height)
            if got != expect:
                bad.append("%s %dx%d -> %r（期望 %r）" % (platform_id, width, height, got, expect))
        try:
            safe_rect("douyin", 0, 1920)
        except ValueError:
            pass
        else:
            bad.append("w=0 没抛 ValueError")
        if bad:
            return False, "；".join(bad)
        return True, "6 组换算全对（含半尺寸 540x960）；w=0 抛 ValueError"

    def c_check_pass():
        result = check_delivery("douyin", width=1080, height=1920, duration_s=60.0)
        if result["ok"] is not True or result["fails"]:
            return False, "合法交付被判 fail：%r" % (result,)
        if result["warns"]:
            return False, "合法交付不该有 warn：%r" % (result["warns"],)
        return True, "douyin 1080x1920 / 60s -> PASS，fails=[] warns=[]"

    def c_check_size():
        result = check_delivery("douyin", width=1920, height=1080, duration_s=60.0)
        codes = [item["code"] for item in result["fails"]]
        if result["ok"] or "size_mismatch" not in codes or "aspect_mismatch" not in codes:
            return False, "横屏发抖音应 size+aspect fail，实际 ok=%r codes=%r" % (result["ok"], codes)
        warn_codes = [item["code"] for item in result["warns"]]
        if "orientation_mixed" not in warn_codes:
            return False, "横屏发竖屏平台应给方向 warn，实际 %r" % warn_codes
        return True, "1920x1080 发抖音 -> FAIL（%s）+ warn %s" % (codes, warn_codes)

    def c_check_duration():
        cases = [
            ("douyin", 1080, 1920, 180.0, True),
            ("douyin", 1080, 1920, 180.5, False),
            ("bilibili", 1920, 1080, 3600.0, True),
            ("bilibili", 1920, 1080, 3600.5, False),
            ("kuaishou", 1080, 1920, 300.0, True),
            ("kuaishou", 1080, 1920, 300.1, False),
        ]
        bad = []
        for platform_id, width, height, duration, expect_ok in cases:
            result = check_delivery(platform_id, width=width, height=height, duration_s=duration)
            codes = [item["code"] for item in result["fails"]]
            if result["ok"] != expect_ok:
                bad.append("%s %.1fs -> ok=%r（期望 %r）codes=%r"
                           % (platform_id, duration, result["ok"], expect_ok, codes))
            if not expect_ok and "duration_exceeded" not in codes:
                bad.append("%s %.1fs 超限没报 duration_exceeded：%r" % (platform_id, duration, codes))
        if bad:
            return False, "；".join(bad)
        return True, "边界全对：抖音 180/180.5、B站 3600/3600.5、快手 300/300.1（等于上限算通过）"

    def c_check_aspect_tol():
        near = check_delivery("xiaohongshu", width=1080, height=1441, duration_s=60.0)
        near_codes = [item["code"] for item in near["fails"]]
        if "size_mismatch" not in near_codes or "aspect_mismatch" in near_codes:
            return False, "1080x1441 比例只差 0.09%%，应只报 size，实际 %r" % near_codes
        off = check_delivery("xiaohongshu", width=1080, height=1400, duration_s=60.0)
        off_codes = [item["code"] for item in off["fails"]]
        if "aspect_mismatch" not in off_codes:
            return False, "1080x1400 比例差 2.86%% 应报 aspect，实际 %r" % off_codes
        return True, "2%% 容差：1080x1441（差 0.09%%）只报 size；1080x1400（差 2.86%%）报 size+aspect"

    def c_check_orientation():
        result = check_delivery("douyin", width=1080, height=1080, duration_s=60.0)
        warn_codes = [item["code"] for item in result["warns"]]
        if "orientation_mixed" not in warn_codes:
            return False, "方屏发抖音应给方形/竖屏混用 warn，实际 %r" % warn_codes
        messages = [item["message"] for item in result["warns"] if item["code"] == "orientation_mixed"]
        if "方形/竖屏混用" not in messages[0]:
            return False, "warn 文案没点明方形/竖屏混用：%s" % messages[0]
        return True, "1080x1080 发抖音 -> warn orientation_mixed（方形/竖屏混用），与 fail 并存"

    def c_check_wechat():
        result = check_delivery("wechat-channels", width=1080, height=1260, duration_s=60.0)
        if not result["ok"]:
            return False, "1080x1260 发视频号应 PASS（比例以尺寸为准），实际 fails=%r" % (
                [item["code"] for item in result["fails"]],)
        warn_codes = [item["code"] for item in result["warns"]]
        if "duration_limit_unverified" not in warn_codes:
            return False, "视频号时长上限未核对应给 warn，实际 %r" % warn_codes
        return True, "1080x1260/60s -> PASS；aspect=3:4 未误判；时长未核对给 warn（不是通过）"

    def c_check_generic():
        result = check_delivery("generic", width=1920, height=1080, duration_s=7200.0)
        if not result["ok"] or result["warns"]:
            return False, "generic 1920x1080/7200s 应 PASS 且无 warn，实际 ok=%r warns=%r" % (
                result["ok"], result["warns"])
        wrong = check_delivery("generic", width=1080, height=1920, duration_s=60.0)
        codes = [item["code"] for item in wrong["fails"]]
        if wrong["ok"] or "size_mismatch" not in codes:
            return False, "generic 竖屏应 size fail，实际 ok=%r codes=%r" % (wrong["ok"], codes)
        return True, "generic 无上限 7200s 通过；非 1920x1080 报 size_mismatch"

    def c_bad_args():
        checks = []
        try:
            spec_for("不存在的平台")
        except ValueError:
            checks.append("unknown")
        try:
            safe_rect("douyin", 0, 1920)
        except ValueError:
            checks.append("w0")
        try:
            check_delivery("douyin", width=0, height=1920, duration_s=1.0)
        except ValueError:
            checks.append("width0")
        try:
            check_delivery("douyin", width=1080, height=1920, duration_s=0.0)
        except ValueError:
            checks.append("dur0")
        try:
            check_delivery("douyin", width=1080, height=1920, duration_s=-1.0)
        except ValueError:
            checks.append("durNeg")
        try:
            spec_for(123)
        except ValueError:
            checks.append("nonstr")
        want = ["unknown", "w0", "width0", "dur0", "durNeg", "nonstr"]
        if checks != want:
            return False, "非法参数没全抛 ValueError：%r" % checks
        return True, "6 类非法参数全抛 ValueError（未知 id / 0 宽 / 0 时长 / 负时长 / 非字符串 id）"

    def c_cli_list():
        code, out = _capture_main(["--list"])
        if code != 0:
            return False, "--list 退出码 %r" % (code,)
        missing = [pid for pid in PLATFORM_ORDER if pid not in out]
        if missing:
            return False, "--list 少了平台：%s" % ", ".join(missing)
        if out.count("⚠️inferred") < 2:
            return False, "inferred 没有显式标 ⚠️：出现 %d 次" % out.count("⚠️inferred")
        for token in ("official_verified", "observed", "inferred", "verified_at", "安全区"):
            if token not in out:
                return False, "--list 缺少 %s" % token
        return True, "--list 6 行齐全；⚠️inferred 出现 %d 次；来源三档与安全区说明都在" % out.count("⚠️inferred")

    def c_cli_check():
        code, out = _capture_main(["--detect", "发到抖音"])
        if code != 0 or "douyin" not in out:
            return False, "--detect 命中失败：code=%r out=%r" % (code, out[:80])
        code, out = _capture_main(["--detect", "随便聊聊"])
        if code != 0 or "none" not in out:
            return False, "--detect 未命中应返回 none：code=%r out=%r" % (code, out[:80])
        code, out = _capture_main(["--check", "douyin", "--w", "1080", "--h", "1920", "--dur", "60"])
        if code != 0 or "PASS" not in out:
            return False, "--check 合法参数应 PASS 退 0：code=%r out=%r" % (code, out[:120])
        code, out = _capture_main(["--check", "douyin", "--w", "1080", "--h", "1920", "--dur", "999"])
        if code != 1 or "FAIL" not in out:
            return False, "--check 超时应 FAIL 退 1：code=%r out=%r" % (code, out[:120])
        code, out = _capture_main(["--check", "不存在的平台", "--w", "1080", "--h", "1920", "--dur", "60"])
        if code != 2:
            return False, "--check 未知平台应退 2，实际 %r" % (code,)
        return True, "CLI 退出码全对：--detect 命中/未命中 0，--check PASS 0 / FAIL 1 / 未知平台 2"

    def c_cli_help():
        buffer = io.StringIO()
        code = None
        try:
            with contextlib.redirect_stdout(buffer):
                main(["--help"])
        except SystemExit as exc:
            code = exc.code
        out = buffer.getvalue()
        if code != 0:
            return False, "--help 退出码 %r（应为 0）" % (code,)
        if "usage" not in out.lower() or "--selftest" not in out:
            return False, "--help 没打出 usage/--selftest：%r" % out[:120]
        return True, "--help 退出码 0，打出 usage 与全部参数"

    print("platforms.py --selftest：规格矩阵 / 平台识别 / 安全区 / 交付校验 / CLI（纯标准库，不联网）")
    check("数据矩阵字段完整", c_matrix)
    check("数据与任务书逐条一致", c_data)
    check("中文关键词识别", c_detect_cn)
    check("英文/大小写/空格识别", c_detect_latin)
    check("无关键词返回 None", c_detect_none)
    check("多平台打分与同分顺序", c_detect_score)
    check("spec_for 查询/别名/副本", c_spec_for)
    check("safe_rect 像素换算", c_safe_rect)
    check("check_delivery 合法 PASS", c_check_pass)
    check("尺寸/画幅不符 fail", c_check_size)
    check("时长边界 fail", c_check_duration)
    check("画幅 2% 容差", c_check_aspect_tol)
    check("方形/竖屏混用 warn", c_check_orientation)
    check("视频号矛盾与未核对 warn", c_check_wechat)
    check("generic 兜底规格", c_check_generic)
    check("非法参数抛 ValueError", c_bad_args)
    check("CLI --list 表格与 ⚠️inferred", c_cli_list)
    check("CLI --detect/--check 退出码", c_cli_check)
    check("CLI --help", c_cli_help)

    npass = sum(1 for _name, status, _detail in results if status == "PASS")
    nfail = sum(1 for _name, status, _detail in results if status == "FAIL")
    print("== 结果：%d PASS / %d FAIL" % (npass, nfail))
    return 0 if nfail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
