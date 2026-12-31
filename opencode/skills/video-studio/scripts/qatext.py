# -*- coding: utf-8 -*-
"""qatext.py — 版式文字冲突门禁（G13）。

为什么需要它
------------
filmkit.qa_text_safe 只量**字幕**的宽高/行数/触底，**不看任意两个文本框是否相交**；
PIL 路线的十种构图各自摆绝对坐标（kicker/title/sub/panel），一旦两个元素算到同一块位置，
成片里就是"字压字"，而容器层、信号层、时间层门禁全都查不出来（实测整片压字、
12 道门禁全绿）。web 引擎有 overlaps 检测（webengine.py 的 textqa），PIL 路线没有——
**同一个产品里的两条渲染路线，质检能力不对等**。本模块把这条补齐。

判据
----
采集：scenes.py 的 _draw_text() 是所有文字的唯一出口，text_qa_start() 打开后
每画一行就记一条最终落笔矩形（align/tracking/视差/入场偏移都已算进去）。

判定（按场景，取段内若干关键帧）：
  * 采样点必须覆盖**逐字显现期**：语句/引文在 min(1.6, dur*0.45) 秒内逐字显现，
    旧版只取 0.35/0.55/0.8，对 5.5 s 的段而言 0.35 已经落在显现结束之后——
    实测一个 56 px 的字形重叠连续躲过三轮全量 QA。现在前置 0.05/0.10/0.18。
  * 两个不同文本的框**相交面积** >= 较小框面积的 18% -> error；
  * 同一帧里两处画了**归一化后相同**的文字（去标点/空白）-> warning：
    典型成因是脚本/设计把同一句同时给了中部标签与底部字幕（"信息说两遍"，
    不是几何压盖，旧判据一条都不报）。渲染器已不再让 midcap 缺省回退 sub；
    仍出现重复时按 warning 报警交由人工确认。
  * 框越出 SAFE 安全区（上下左右各 2px 容差）-> error；
  * 框落进字幕带 SUB_BAND -> warning（字幕带由 frame 层叠在画面上，正文不该压进去）；
  * 角色为 hud / number / decor 的框不参与两两相交判定（设计允许它们与正文重叠）；
  * 框内文字被渲染器硬截断（剧本字数 > 该构图的显示上限）-> error。
    这是**静态**判定：scenes.py 的画面上限由它自己的 display_cap(scene) 声明
    （statement 是 24 字），这里只负责拿剧本去比——门禁不抄第二个上限数字。
    旧版 scenes.py 没有 display_cap 时只记一行 skipped 说明，不冒充查过。

三档语义（与其它门禁一致）：
  * pass：真的查了，且 0 error；
  * fail：查了，有 error（阻断）；
  * skipped：没有 scenes.py / 场景不支持采集 / 本段没有文字 —— **写明原因，不算通过**。
"""
from __future__ import annotations

import json
import os
import re

MIN_SIDE = 8.0          # 小于这个边长的框当"点装饰"，不参与相交（如单字标点）
OVERLAP_FRAC = 0.18     # 相交面积 >= 较小框的 18% 判冲突
SAFE_TOL = 2.0          # 安全区容差（像素）
ROLE_EXEMPT = ("hud", "number", "decor")


def _area(b):
    """box 是 (text, x0, y0, x1, y1, size, role)，面积取 1..4 四个坐标。"""
    return max(0.0, b[3] - b[1]) * max(0.0, b[4] - b[2])


def _inter(a, b):
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return (x1 - x0) * (y1 - y0)


def find_conflicts(boxes, safe=None, sub_band=None):
    """纯函数：给一组 (text,x0,y0,x1,y1,size,role)，返回 (errors, warnings)。"""
    errs, warns = [], []
    rows = [b for b in boxes if _area(b) > 0]
    # 角色豁免**只**作用于下面的两两相交循环：hud/number/decor 按设计允许与正文重叠
    # （品牌名压正文是常见的），但"越出安全区 / 压进字幕带"是对画面本身的约束，与角色
    # 无关。旧实现把 continue 写在这里，这三类框连越界都不查——而 frame-qa.md 写的是
    # "不参与两两相交"，代码却顺手把 SAFE / 字幕带一起放过了。
    for b in rows:
        x0, y0, x1, y1 = b[1], b[2], b[3], b[4]  # noqa: E501 (box: text,x0,y0,x1,y1,size,role)
        if safe:
            if (x0 < safe[0] - SAFE_TOL or x1 > safe[2] + SAFE_TOL
                    or y0 < safe[1] - SAFE_TOL or y1 > safe[3] + SAFE_TOL):
                errs.append("文字越出安全区：%r [%.0f,%.0f]-[%.0f,%.0f]（SAFE %s）"
                            % (str(b[0])[:18], x0, y0, x1, y1, tuple(int(v) for v in safe)))
        if sub_band and _inter((x0, y0, x1, y1), (sub_band[0], sub_band[1],
                                                  sub_band[2], sub_band[3])) > 0:
            warns.append("正文压进字幕带：%r y=%.0f..%.0f（字幕带 %s）"
                         % (str(b[0])[:18], y0, y1, tuple(int(v) for v in sub_band)))
    body = [b for b in rows if b[6] not in ROLE_EXEMPT]
    for i in range(len(body)):
        for j in range(i + 1, len(body)):
            a, b = body[i], body[j]
            if str(a[0]).strip() == str(b[0]).strip():
                continue                    # 同一个字不跟自己报
            if min(a[3] - a[1], a[4] - a[2]) < MIN_SIDE or \
               min(b[3] - b[1], b[4] - b[2]) < MIN_SIDE:
                continue
            ov = _inter((a[1], a[2], a[3], a[4]), (b[1], b[2], b[3], b[4]))
            if ov <= 0:
                continue
            frac = ov / max(1.0, min(_area(a), _area(b)))
            if frac >= OVERLAP_FRAC:
                errs.append("文字压盖 %.0f%%：%r 与 %r（框 %s / %s）"
                            % (frac * 100, str(a[0])[:16], str(b[0])[:16],
                               [int(x) for x in a[1:5]], [int(x) for x in b[1:5]]))
    # 同帧重复文字（归一化后相同）：不是压盖，是"同一句话在屏幕上出现两遍"。
    # 旧判据只算几何相交，于是重复文字一条都不报（实测独立评审连开多轮）。
    # 这里记 warning；渲染器侧 midcap 缺省已不再回退 sub。
    seen = {}
    for b in body:
        key = _norm_text(b[0])
        if len(key) < 2:
            continue
        first = seen.get(key)
        if first is None:
            seen[key] = b
            continue
        warns.append("同帧重复文字 %r：两处都画了同一句（y=%.0f 与 y=%.0f）"
                     % (str(b[0])[:18], first[2], b[2]))
    return errs, warns


def _norm_text(text):
    """归一化：去掉空白与标点，只留可判"是不是同一句话"的字符。"""
    out = []
    for ch in str(text or ""):
        if ch.isspace():
            continue
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
            out.append(ch)
    return "".join(out)


# 采样点：前三帧专门覆盖逐字显现期（语句/引文在 min(1.6, dur*0.45) 秒内显完），
# 后三帧看落定后的版式。只取后三帧会让"显现期字形重叠"结构性逃检——实测连续三轮
# 全量 QA 都没看见 56 px 的重叠，根因就在这里。
REVEAL_FRACS = (0.05, 0.10, 0.18)
_SETTLED_FRACS = (0.35, 0.55, 0.8)


def _scene_frames(scene, fracs=None):
    if fracs is None:
        fracs = REVEAL_FRACS + _SETTLED_FRACS
    dur = float(scene.get("dur") or 0.0)
    return [max(0.0, min(dur - 1e-3, dur * float(f))) for f in fracs]


# ================================================================ P0-4 文字体检（advisory）
# 2026-12 开源对标（open-edit numbers.ts / hyperframes layout+contrast audit / explainroo
# readability / VEFX rubric）：G13 只查"两个框相交 >=18% / 越界 / 截断"。以下四项都是**加法**：
# 对比度（WCAG 大字 3:1、正文 4.5:1）、手机宽度下最小等效字号（854 视宽 <16px）、
# 遮挡比例（正文 >=15%、原子标签任意遮挡）、屏幕数字可追溯（口播/剧本/brief）。
# 默认 audit=False 时 scan() 输出与旧版一致（G13 语义不动）；audit=True 时只往
# warnings 追加 advisory 文本，并把结构化结果放 rep["audit"]（供 G21 与 work/qa/text_audit.json）。
VIEW_W = 854.0                 # 手机视宽（与 platform 竖屏物理宽同量级；等效字号按此换算）
CANVAS_W_DEFAULT = 1920.0
MIN_READ_PX = 16.0             # 854 视宽下等效字号下限（px）
LARGE_TEXT_VIEW_PX = 24.0      # 854 视宽下等效 >=24px 算"大字"（WCAG large text ≈18pt/24px）
CONTRAST_LARGE = 3.0
CONTRAST_NORMAL = 4.5
PROSE_OCC_FRAC = 0.15          # 正文被遮挡 >=15% 才告警（hyperframes proseCoverageFloor 同口径）
ATOMIC_OCC_FRAC = 0.0          # 原子标签（短标签/数字/hud）任意可见遮挡即告警（>1%）
ATOMIC_MAX_CHARS = 6
_CJK_LO = chr(0x4e00)
_CJK_HI = chr(0x9fff)

_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_BIG = {"万": 10000, "亿": 100000000}
_CN_NUM_CHARS = set(_CN_DIGIT) | set(_CN_UNIT) | set(_CN_BIG) | {"点"}
_NUM_MULT = {"万": 10000.0, "亿": 100000000.0, "千": 1000.0, "百": 100.0}
_PCT_UNITS = ("%", "％", "‰")
# 常见中文/英文单位后缀：只用于判断"数字有没有量纲"（有量纲的 1 位有效数字也查），不改数值。
_SUFFIX_UNITS = ("个", "条", "项", "种", "款", "步", "次", "年", "月", "日", "天",
                 "周", "小时", "分钟", "秒", "倍", "成", "度", "米", "公里", "厘米",
                 "毫米", "公斤", "千克", "克", "升", "毫升", "元", "美元", "欧元",
                 "人", "台", "套", "页", "行", "字", "帧", "张", "幅", "版", "层",
                 "档", "级", "组", "类", "份", "句", "段", "集", "期", "届", "岁",
                 "GB", "MB", "KB", "TB", "ms", "s", "kg", "km", "cm", "mm", "px")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
                     r"|\b[A-Za-z0-9-]+\.(?:com|cn|net|org|io|ai|dev|app)\b", re.I)
_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_VERSION_RE = re.compile(r"\bv?\d+(?:\.\d+){2,}\b", re.I)
_NUM_LEAD_RE = re.compile(r"^\s*0?\d{1,2}\s*[·.、．)）:：]\s*")
_ORDINAL_RE = re.compile(r"第\s*(?:\d{1,3}|[零〇一二两三四五六七八九十百]+)\s*[章节条步部分项名集期季级档组类]?")
_HASH_ORD_RE = re.compile(r"(?:No\.?|#|TOP|PART|EP|Vol\.?)\s*\d+", re.I)
_AR_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*(%|％|‰|万|亿|千|百)?")
_SUFFIX_RE = re.compile(r"\s*(%|％|‰|万|亿|千|百|倍|" +
                        "|".join(sorted(_SUFFIX_UNITS, key=len, reverse=True)) + r")")
_CN_RE = re.compile(r"(百分之)?([零〇一二两三四五六七八九十百千万亿点]+)")


def _srgb_lin(c):
    """sRGB 通道（0–255）→ 线性光（WCAG 2.x 相对亮度定义）。"""
    v = max(0.0, min(255.0, float(c))) / 255.0
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def rel_luminance(rgb):
    """sRGB [r,g,b]（0–255）→ WCAG 相对亮度。"""
    r, g, b = (float(x) for x in list(rgb)[:3])
    return 0.2126 * _srgb_lin(r) + 0.7152 * _srgb_lin(g) + 0.0722 * _srgb_lin(b)


def contrast_ratio(rgb1, rgb2):
    """WCAG 对比度 (Lmax+0.05)/(Lmin+0.05)，1–21。"""
    a, b = rel_luminance(rgb1), rel_luminance(rgb2)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _canvas_width(frame=None):
    try:
        if frame is not None and hasattr(frame, "size"):
            w = int(frame.size[0])
            if w > 0:
                return float(w)
    except Exception:                       # noqa: BLE001
        pass
    return CANVAS_W_DEFAULT


def equiv_font_px(size, canvas_w=CANVAS_W_DEFAULT, view_w=VIEW_W):
    """画布字号 → 手机视宽下的等效字号（px）。"""
    try:
        return float(size) * float(view_w) / max(1.0, float(canvas_w))
    except (TypeError, ValueError):
        return 0.0


def audit_readability(boxes, canvas_w=CANVAS_W_DEFAULT, *, view_w=VIEW_W,
                      min_px=MIN_READ_PX):
    """手机宽度下等效字号体检：返回 {"checked", "below": [{text,size,equiv,role}]}。"""
    below = []
    checked = 0
    for b in boxes or []:
        try:
            text = str(b[0] or "")
            size = float(b[5])
            role = str(b[6] or "body")
        except (TypeError, IndexError, ValueError):
            continue
        if role == "decor":
            continue
        core = [c for c in text if c.isalnum() or _CJK_LO <= c <= _CJK_HI]
        if not core:
            continue
        checked += 1
        eq = equiv_font_px(size, canvas_w, view_w)
        if eq < float(min_px) - 1e-6:
            below.append({"text": text[:24], "size": round(size, 1), "equiv": round(eq, 1),
                          "role": role})
    return {"checked": checked, "below": below,
            "view_w": float(view_w), "min_px": float(min_px)}


def audit_occlusion(boxes, *, prose_frac=PROSE_OCC_FRAC, atomic_frac=ATOMIC_OCC_FRAC):
    """按绘制顺序估计每个文字框被后画的框遮挡的比例（advisory）。

    判据：正文（>6 字且非 number/hud）遮挡 >= 15% 告警；原子标签（<=6 字或 number/hud）
    任何 >1% 的遮挡都告警。绘制顺序即 boxes 顺序（后画的盖先画的）；同文本重复由 G13 既有
    warning 负责，这里不重复算。返回 {"checked", "prose": [...], "atomic": [...]}。
    """
    rows = []
    for b in boxes or []:
        if _area(b) <= 0:
            continue
        if min(b[3] - b[1], b[4] - b[2]) < MIN_SIDE:
            continue
        rows.append(b)
    prose, atomic = [], []
    for i, a in enumerate(rows):
        area = _area(a)
        if area <= 0:
            continue
        occluded = 0.0
        by = []
        for j in range(i + 1, len(rows)):
            b = rows[j]
            if _norm_text(a[0]) == _norm_text(b[0]):
                continue
            ov = _inter((a[1], a[2], a[3], a[4]), (b[1], b[2], b[3], b[4]))
            if ov <= 0:
                continue
            occluded += ov
            by.append({"text": str(b[0])[:16], "role": str(b[6] or "body")})
        if occluded <= 0:
            continue
        frac = min(1.0, occluded / area)
        text = str(a[0] or "")
        role = str(a[6] or "body")
        core_len = len(_norm_text(text))
        is_atomic = (role in ("number", "hud") or core_len <= ATOMIC_MAX_CHARS)
        row = {"text": text[:20], "role": role, "frac": round(frac, 3),
               "box": [round(float(x), 1) for x in a[1:5]], "by": by[:4]}
        if is_atomic:
            if frac > max(float(atomic_frac), 0.01) - 1e-9:
                atomic.append(row)
        elif frac >= float(prose_frac) - 1e-9:
            prose.append(row)
    return {"checked": len(rows), "prose": prose, "atomic": atomic}


def _rgb_of(pixel):
    return [int(x) for x in list(pixel)[:3]]


def audit_contrast(box, frame, *, canvas_w=None, large_ratio=CONTRAST_LARGE,
                   normal_ratio=CONTRAST_NORMAL):
    """量一个文字框在帧上的 WCAG 对比度（从像素估计墨色与背景色）。

    为什么从像素估而不是读主题色：PIL 路线的文字颜色/背板/底图叠加由多源决定（theme.ink、
    bg、bg2、背景、装饰），主题色只覆盖一部分；像素法对所有文字（含字幕）通用。
    估计：框内通道中位数 = 背景；亮度最低/最高 5% 像素的均值各算一次与背景的对比度，
    取较大者作"墨色对比度"。框内几乎无明暗差（std<2 灰度级）→ measured=False（量不了），
    绝不把"没墨迹"当"对比度不足"或"通过"。
    """
    out = {"measured": False, "ratio": None, "fg": None, "bg": None,
           "large": False, "need": float(normal_ratio), "pass": None, "reason": ""}
    try:
        text = str(box[0] or "")
        size = float(box[5])
        x0, y0, x1, y1 = (float(box[1]), float(box[2]), float(box[3]), float(box[4]))
    except (TypeError, IndexError, ValueError):
        out["reason"] = "框字段不合法"
        return out
    cw = float(canvas_w) if canvas_w else _canvas_width(frame)
    out["large"] = equiv_font_px(size, cw) >= LARGE_TEXT_VIEW_PX
    out["need"] = float(large_ratio if out["large"] else normal_ratio)
    if frame is None or not hasattr(frame, "crop"):
        out["reason"] = "没有帧图像（draw_frame 未返回 PIL.Image）"
        return out
    try:
        import numpy as _np
    except Exception:                       # noqa: BLE001
        out["reason"] = "缺 numpy"
        return out
    try:
        W, H = frame.size
        ix0 = max(0, min(int(W), int(round(x0))))
        iy0 = max(0, min(int(H), int(round(y0))))
        ix1 = max(0, min(int(W), int(round(x1))))
        iy1 = max(0, min(int(H), int(round(y1))))
    except Exception:                       # noqa: BLE001
        out["reason"] = "框坐标不可用"
        return out
    if ix1 - ix0 < 4 or iy1 - iy0 < 4:
        out["reason"] = "框太小（<4px），量不了对比度"
        return out
    try:
        crop = frame.crop((ix0, iy0, ix1, iy1)).convert("RGB")
        arr = _np.asarray(crop, dtype=_np.float32).reshape(-1, 3)
    except Exception as e:                  # noqa: BLE001
        out["reason"] = "裁帧失败：%s" % e
        return out
    if arr.size == 0:
        out["reason"] = "框内没有像素"
        return out
    luma = 0.2126 * arr[:, 0] + 0.7152 * arr[:, 1] + 0.0722 * arr[:, 2]
    if float(luma.std()) < 2.0:
        out["reason"] = ("框内几乎无明暗差（std %.2f < 2.0）：可能无墨迹或文字全透明，"
                         "量不了" % float(luma.std()))
        return out
    bg = _np.median(arr, axis=0)
    order = _np.argsort(luma)
    k = max(1, int(len(order) * 0.05))
    dark = arr[order[:k]].mean(axis=0)
    bright = arr[order[-k:]].mean(axis=0)
    c_dark = contrast_ratio(_rgb_of(dark), _rgb_of(bg))
    c_bright = contrast_ratio(_rgb_of(bright), _rgb_of(bg))
    if c_dark >= c_bright:
        fg, ratio = dark, c_dark
    else:
        fg, ratio = bright, c_bright
    out["measured"] = True
    out["ratio"] = round(float(ratio), 2)
    out["fg"] = [int(v) for v in fg]
    out["bg"] = _rgb_of(bg)
    out["pass"] = bool(ratio >= float(out["need"]) - 1e-9)
    out["text"] = text[:20]
    return out


def _cn_int(text):
    """中文整数（含 万/亿/零/两）→ int；解析不了返回 None。"""
    total, section, number = 0, 0, 0
    for ch in str(text or ""):
        if ch in _CN_DIGIT:
            number = _CN_DIGIT[ch]
        elif ch in _CN_UNIT:
            u = _CN_UNIT[ch]
            if number == 0:
                number = 1
            section += number * u
            number = 0
        elif ch in _CN_BIG:
            section += number
            number = 0
            if section == 0:
                section = 1
            total += section * _CN_BIG[ch]
            section = 0
        else:
            return None
    return total + section + number


def cn_to_number(text):
    """中文数字串 → float（支持 点 小数、两、万/亿）；空/非法返回 None。"""
    s = str(text or "").strip()
    if not s:
        return None
    if "点" in s:
        ip, _, fp = s.partition("点")
        iv = _cn_int(ip) if ip else 0
        if iv is None:
            return None
        digits = ""
        for ch in fp:
            if ch not in _CN_DIGIT:
                return None
            digits += str(_CN_DIGIT[ch])
        if not digits:
            return None
        return float(iv) + float("0." + digits)
    iv = _cn_int(s)
    return None if iv is None else float(iv)


def _mask_patterns(text):
    """把 URL / 邮箱 / 域名 / 时钟 / 版本号替换成等长空格（保留索引，避免误抓数字）。"""
    out = str(text or "")
    for rx in (_URL_RE, _CLOCK_RE, _VERSION_RE):
        out = rx.sub(lambda m: " " * len(m.group(0)), out)
    return out


def _sig_digits(int_part, frac):
    ip = str(int_part or "").lstrip("0")
    if frac:
        raw = ip + str(frac)
        return len(raw.lstrip("0"))
    if not ip:
        return 0
    return len(ip.rstrip("0")) or len(ip)


def _arabic_token(int_part, frac, unit):
    """把一个阿拉伯数字 token 变成 {value, decimals, sig, tol, kind, unit}。"""
    ip = str(int_part or "").replace(",", "")
    try:
        mant = float((ip or "0") + ("." + frac if frac else ""))
    except ValueError:
        return None
    sig = _sig_digits(ip, frac)
    mult = 1.0
    mult_log = 0
    if unit in _NUM_MULT:
        mult = _NUM_MULT[unit]
        mult_log = {"万": 4, "亿": 8, "千": 3, "百": 2}.get(unit, 0)
    value = mant * mult
    # 允许四舍五入的步长：小数位 / 整数尾零决定；至少 2 位有效数字才允许舍入
    if sig >= 2:
        if mult_log > 0:
            # 带 万/亿 量纲：显示精度由量纲与小数位共同决定（1.2 万 → ±500；12 万 → ±5000）
            dec = int(mult_log) - (len(frac) if frac else 0)
        else:
            tz = len(ip) - len(ip.rstrip("0")) if ip.strip("0") else 0
            dec = (-len(frac)) if frac else tz
        tol = max(0.5 * (10.0 ** dec), 1e-6)
    else:
        tol = 0.0
    kind = "pct" if unit in _PCT_UNITS else "plain"
    return {"value": round(value, 6), "decimals": (len(frac) if frac else 0),
            "sig": sig, "tol": tol, "kind": kind, "unit": unit or "",
            "mult": mult}


def _has_suffix_unit(text, end):
    """数字 token 之后（允许空格）是否紧跟量纲/单位。"""
    return _SUFFIX_RE.match(str(text or "")[end:end + 12]) is not None


def _unit_after(text, end):
    """取数字 token 之后紧跟的单位/量纲（% / 万 / 条 …），没有返回空串。"""
    m = _SUFFIX_RE.match(str(text or "")[end:end + 12])
    return m.group(1) if m else ""


def extract_numbers(text, *, screen=False):
    """从文本抽数值 token。返回 [{raw, value, kind, sig, tol, unit, skip, reason}]。

    排除：URL/邮箱/域名、时钟、三段版本号、编号（第 N 章 / 01 · / No.1）；
    screen=True 时还排除"无单位的 1 位有效数字"（过短显示，没法定量追溯）。
    """
    src = str(text or "")
    masked = _mask_patterns(src)
    n = len(masked)
    taken = [False] * n
    out = []
    if screen:
        m = _NUM_LEAD_RE.match(masked)
        if m:
            for k in range(m.start(), m.end()):
                taken[k] = True
        for rx in (_ORDINAL_RE, _HASH_ORD_RE):
            for m in rx.finditer(masked):
                for k in range(m.start(), m.end()):
                    taken[k] = True
    for m in _CN_RE.finditer(masked):
        if any(taken[m.start():m.end()]):
            continue
        pre, body = m.group(1) or "", m.group(2) or ""
        if not body:
            continue
        # 纯量纲字（万/亿/百/千）不是数："1.2 万" 的 万 交给阿拉伯数字规则当单位；
        # 只有单独的"十"仍按 10 处理（"十秒"）。避免把"万"误当 10000 并把
        # 前面 1.2 的 token 因 taken 标记整段丢弃。
        if not any(ch in _CN_DIGIT for ch in body) and body != "十":
            continue
        val = cn_to_number(body)
        if val is None:
            continue
        kind = "pct" if pre else "plain"
        raw = pre + body
        if screen and m.start() > 0 and masked[m.start() - 1] == "第":
            continue
        has_unit = bool(pre) or _has_suffix_unit(masked, m.end()) or kind == "pct"
        sig = len(str(int(abs(val)))) if val else 0
        if float(val) != int(val):
            sig = max(sig, 2)
        for k in range(m.start(), m.end()):
            taken[k] = True
        if screen and sig < 2 and not has_unit:
            out.append({"raw": raw, "value": val, "kind": kind, "sig": sig,
                        "tol": 0.0, "unit": "", "skip": True,
                        "reason": "短数字（1 位有效数字且无量纲）不追溯"})
            continue
        out.append({"raw": raw, "value": val, "kind": kind, "sig": sig,
                    "tol": 0.0, "unit": "", "skip": False, "reason": ""})
    for m in _AR_RE.finditer(masked):
        if any(taken[m.start():m.end()]):
            continue
        int_part, frac, unit = m.group(1), m.group(2), m.group(3)
        # 数字与单位之间允许空格（"1.2 万" / "3 条"）：正则没吃掉的后缀在这里补
        # 注意：正则的 group(3) 允许数字后带空格，但 '%' 等若因 taken 检查走了
        # 另一条路径（如被 URL 掩码截断），这里统一从原文尾部再取一次单位。
        _u = _unit_after(masked, m.end())
        if not unit:
            if _u in ("%", "％", "‰", "万", "亿", "千", "百"):
                unit = _u
        elif _u and unit in ("%", "％", "‰"):
            pass
        tok = _arabic_token(int_part, frac, unit)
        if tok is None:
            continue
        raw = m.group(0).strip()
        nxt = masked[m.end():m.end() + 1]
        prv = masked[m.start() - 1:m.start()] if m.start() > 0 else ""
        if screen and (prv.isalpha() or (nxt.isalpha() and not _has_suffix_unit(masked, m.end()))):
            continue
        has_unit = bool(unit) or _has_suffix_unit(masked, m.end())
        if screen and tok["sig"] < 2 and not has_unit and tok["kind"] == "plain":
            out.append(dict(tok, raw=raw, skip=True,
                            reason="短数字（1 位有效数字且无量纲）不追溯"))
            continue
        out.append(dict(tok, raw=raw, skip=False, reason=""))
    return out


def _flatten_text(obj, _depth=0):
    """递归收集对象里的所有字符串（跳过明显的标识/路径/数值配置键）。"""
    if _depth > 8:
        return []
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, (int, float)) and not isinstance(obj, bool):
        return []
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k).lower()
            if ks in ("id", "file", "path", "dir", "url", "href", "src", "output",
                      "schema", "version", "created_at", "at", "start", "end",
                      "dur", "fps", "seed", "hash", "color", "colors", "hex",
                      "size", "plate_alpha", "radius"):
                continue
            out.extend(_flatten_text(v, _depth + 1))
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out.extend(_flatten_text(v, _depth + 1))
    return out


def _num_match(screen_tok, src_numbers):
    """屏幕数值能否在源数值里找到：同量纲按屏幕精度允许舍入，异量纲要求数值相等。"""
    sv = float(screen_tok["value"])
    for s in src_numbers:
        if s.get("skip"):
            continue
        dv = float(s["value"])
        diff = abs(sv - dv)
        if screen_tok.get("kind") == s.get("kind"):
            if diff <= float(screen_tok.get("tol") or 0.0) + 1e-6:
                return s
        else:
            # 百分比 vs 普通数：单位可能被渲染器拆成独立文字框（stat 构图里 35 与 % 分行画），
            # 屏幕 token 只剩 35；此时按屏幕精度允许舍入匹配，否则会把"35% 与 35.2%"
            # 这种正常四舍五入误报成无出处。仍要求屏幕至少 2 位有效数字（tol>0）。
            if diff <= max(float(screen_tok.get("tol") or 0.0), 1e-6) + 1e-6:
                return s
    return None


def trace_numbers(screen_texts, sources):
    """屏幕数字可追溯性（open-edit numbers.ts 口径，advisory）。

    screen_texts：字符串列表，或 [{"text","role","box"}]；sources：口播/剧本/brief 文本或 dict/list。
    规则：屏幕数字必须出现在源数值集合里；屏幕展示精度允许四舍五入（>=2 位有效数字），
    例如屏幕 35% 可由口播 35.2% 舍入、屏幕 120 可由 118 舍入（两位有效数字取整到十位）；
    1 位有效数字且无量纲的数字（如"3"）、URL/邮箱/时钟/三段版本号、编号（第 1 章 / 01 ·）
    一律不追溯并记 skipped。返回 {judged, checked, matched, unmatched, skipped, source_numbers}。
    """
    if isinstance(screen_texts, str):
        screen_texts = [screen_texts]
    src_text = "\n".join(_flatten_text(sources))
    src_nums = extract_numbers(src_text, screen=False)
    rep = {"judged": True, "checked": 0, "matched": [], "unmatched": [],
           "skipped": [], "source_numbers": len([x for x in src_nums if not x.get("skip")])}
    for item in screen_texts or []:
        if isinstance(item, dict):
            text = str(item.get("text") or "")
            meta = {k: item.get(k) for k in ("role", "box", "t", "scene") if item.get(k) is not None}
        else:
            text, meta = str(item or ""), {}
        for tok in extract_numbers(text, screen=True):
            row = {"text": text[:24], "raw": tok["raw"], "value": tok["value"],
                   "kind": tok["kind"], "sig": tok["sig"]}
            row.update(meta)
            if tok.get("skip"):
                rep["skipped"].append(dict(row, reason=tok.get("reason") or "排除"))
                continue
            rep["checked"] += 1
            hit = _num_match(tok, src_nums)
            if hit is not None:
                rep["matched"].append(dict(row, source=hit["raw"], source_value=hit["value"]))
            else:
                rep["unmatched"].append(row)
    if rep["source_numbers"] == 0:
        rep["judged"] = False
        rep["reason"] = "源文本（口播/剧本/brief）里没有可解析的数值"
    return rep


def collect_sources(script=None, brief=None, extra=None):
    """汇总数值源：剧本（lines 的 text/sub/big/items/stats/quote…）+ brief + 显式 extra。"""
    parts = []
    if script:
        def _clean(obj, depth=0):
            if depth > 6:
                return None
            if isinstance(obj, dict):
                return {k: _clean(v, depth + 1) for k, v in obj.items()
                        if not str(k).startswith("_") and str(k) not in
                        ("style", "theme", "design", "qa", "video", "words", "sub_max_hold")}
            if isinstance(obj, (list, tuple)):
                return [_clean(v, depth + 1) for v in obj]
            return obj
        parts.extend(_flatten_text(_clean(script)))
    if brief:
        parts.extend(_flatten_text(brief))
    if extra:
        parts.extend(_flatten_text(extra))
    return "\n".join(parts)


def _new_audit_acc():
    return {"frames": 0, "contrasts": [], "contrast_skipped": [],
            "readability": [], "occlusion_prose": [], "occlusion_atomic": [],
            "screen_texts": [], "subtitle_meta": 0, "skipped": []}


def _audit_frame(acc, boxes, frame, t, scene_id, sources=None, collect_numbers=True):
    """对一帧的文字框做单项体检并累积（供 scan(audit=True) 调用）。"""
    acc["frames"] += 1
    cw = _canvas_width(frame)
    rd = audit_readability(boxes, canvas_w=cw)
    for r in rd["below"]:
        acc["readability"].append(dict(r, t=round(float(t), 2), scene=str(scene_id)))
    occ = audit_occlusion(boxes)
    for r in occ["prose"]:
        acc["occlusion_prose"].append(dict(r, t=round(float(t), 2), scene=str(scene_id)))
    for r in occ["atomic"]:
        acc["occlusion_atomic"].append(dict(r, t=round(float(t), 2), scene=str(scene_id)))
    has_frame = frame is not None and hasattr(frame, "crop")
    for b in boxes or []:
        if collect_numbers:
            acc["screen_texts"].append({"text": str(b[0] or ""), "role": str(b[6] or "body"),
                                        "scene": str(scene_id), "t": round(float(t), 2)})
        if has_frame:
            c = audit_contrast(b, frame, canvas_w=cw)
            if c.get("measured"):
                acc["contrasts"].append(dict(c, t=round(float(t), 2), scene=str(scene_id)))
            else:
                acc["contrast_skipped"].append(dict(c, t=round(float(t), 2),
                                                    scene=str(scene_id),
                                                    box_text=str(b[0] or "")[:16]))
    if not has_frame:
        acc["contrast_skipped"].append({"scene": str(scene_id), "t": round(float(t), 2),
                                        "reason": "draw_frame 没有返回帧图像", "box_text": ""})


def _draw_audit_subtitle(frame, scenes, tg, script, theme=None):
    """audit 专用：在帧上补画字幕并取回真实落笔框（与 render 同参：subtitle_kwargs/sub_at）。

    为什么 audit 要画字幕：G13 采集只覆盖 scenes._draw_text（场景文字），成片里字幕是
    render 在场景帧画完之后另画的。数字追溯与对比度/字号体检必须把字幕也算进去。
    无法导入 filmkit 或旧版没有字幕元数据钩子时返回 (frame, [], reason)。
    """
    try:
        import filmkit as K
    except Exception as e:              # noqa: BLE001
        return frame, [], "filmkit 不可用：%s" % e
    if frame is None or not hasattr(frame, "size"):
        return frame, [], "没有帧图像，字幕未画"
    # 精简 timeline（只有 start/dur、缺 end/voice_*）也要能算字幕窗口：补默认值，不改入参。
    _sub_scenes = []
    for s in scenes or []:
        if not isinstance(s, dict):
            continue
        row = dict(s)
        try:
            _st = float(row.get("start") or 0.0)
            _en = float(row.get("end")) if row.get("end") is not None else _st + float(row.get("dur") or 0.0)
            row.setdefault("start", _st)
            row["end"] = _en
            row.setdefault("voice_start", _st)
            row.setdefault("voice_end", _en)
        except (TypeError, ValueError):
            continue
        _sub_scenes.append(row)
    try:
        hold = (script or {}).get("sub_max_hold")
        text = K.sub_at(_sub_scenes, float(tg), hold)
    except Exception as e:              # noqa: BLE001
        return frame, [], "sub_at 失败：%s" % e
    if not text:
        return frame, [], None
    plan = (script or {}).get("_style") if isinstance((script or {}).get("_style"), dict) else None
    theme = theme if isinstance(theme, dict) else (plan or {}).get("theme")
    start = getattr(K, "subtitle_meta_start", None)
    take = getattr(K, "subtitle_meta_take", None)
    if not callable(start) or not callable(take):
        return frame, [], "filmkit 无字幕元数据钩子（subtitle_meta_start/take）：字幕框未采集"
    try:
        words = K.sub_words_at(_sub_scenes, float(tg), hold) if hasattr(K, "sub_words_at") else None
        kw = K.subtitle_kwargs(plan) if hasattr(K, "subtitle_kwargs") else {}
        start()
        try:
            frame = K.draw_subtitle(frame, text, theme=theme, words=words, **kw)
            meta = take()
        except Exception:
            try:
                take()
            except Exception:           # noqa: BLE001
                pass
            raise
    except Exception as e:              # noqa: BLE001
        return frame, [], "字幕重画失败：%s" % e
    boxes = []
    for m in meta or []:
        try:
            b = m.get("box") or []
            if len(b) != 4:
                continue
            boxes.append((str(m.get("text") or text), float(b[0]), float(b[1]),
                          float(b[2]), float(b[3]), float(m.get("size") or 0),
                          str(m.get("role") or "subtitle")))
        except (TypeError, ValueError):
            continue
    return frame, boxes, None


def summarize_audit(acc, *, sources=None, script=None, brief=None):
    """把 _audit_frame 累积结果收口成 work/qa/text_audit.json 的结构（advisory）。"""
    contrasts = acc.get("contrasts") or []
    below = [c for c in contrasts if not c.get("pass")]
    src = sources if sources is not None else collect_sources(script, brief)
    nt = trace_numbers(acc.get("screen_texts") or [], src)
    warns = []
    for c in below[:20]:
        warns.append("对比度不足：%r 实测 %.2f:1 < 需 %.1f:1（%s字，%s@%.2fs）"
                     % (c.get("text"), float(c.get("ratio") or 0), float(c.get("need") or 0),
                        "大" if c.get("large") else "正文", c.get("scene"), float(c.get("t") or 0)))
    for r in (acc.get("readability") or [])[:20]:
        warns.append("字号偏小：%r %.0fpx 在 %d 宽视口等效 %.1fpx < %.0fpx（%s@%.2fs）"
                     % (r.get("text"), float(r.get("size") or 0), int(VIEW_W),
                        float(r.get("equiv") or 0), MIN_READ_PX, r.get("scene"), float(r.get("t") or 0)))
    for o in (acc.get("occlusion_prose") or [])[:20]:
        warns.append("正文被遮挡 %.0f%%：%r（被 %s 盖住，%s@%.2fs）"
                     % (float(o.get("frac") or 0) * 100, o.get("text"),
                        "/".join(str(x.get("text")) for x in (o.get("by") or [])[:2]),
                        o.get("scene"), float(o.get("t") or 0)))
    for o in (acc.get("occlusion_atomic") or [])[:20]:
        warns.append("原子标签被遮挡 %.0f%%：%r（被 %s 盖住，%s@%.2fs）"
                     % (float(o.get("frac") or 0) * 100, o.get("text"),
                        "/".join(str(x.get("text")) for x in (o.get("by") or [])[:2]),
                        o.get("scene"), float(o.get("t") or 0)))
    for u in (nt.get("unmatched") or [])[:20]:
        warns.append("屏幕数字无出处：%r（%r=%s，口播/剧本/brief 里找不到对应数值）"
                     % (u.get("text"), u.get("raw"), u.get("value")))
    contrast_judged = bool(contrasts) or bool(acc.get("contrast_skipped"))
    read_judged = bool(acc.get("frames"))
    return {
        "schema": "text-audit/1",
        "advisory": True,
        "frames": int(acc.get("frames") or 0),
        "subtitle_boxes": int(acc.get("subtitle_meta") or 0),
        "contrast": {"judged": contrast_judged, "checked": len(contrasts),
                     "below": below[:60], "thresholds": {"large": CONTRAST_LARGE,
                                                           "normal": CONTRAST_NORMAL},
                     "skipped": len(acc.get("contrast_skipped") or []),
                     "skipped_reason": ((acc.get("contrast_skipped") or [{}])[0].get("reason")
                                        if acc.get("contrast_skipped") else None)},
        "readability": {"judged": read_judged, "checked": int(acc.get("frames") or 0),
                        "view_w": VIEW_W, "min_px": MIN_READ_PX,
                        "below": (acc.get("readability") or [])[:60]},
        "occlusion": {"judged": bool(acc.get("frames")), "prose_frac": PROSE_OCC_FRAC,
                      "atomic_frac": ATOMIC_OCC_FRAC,
                      "prose": (acc.get("occlusion_prose") or [])[:40],
                      "atomic": (acc.get("occlusion_atomic") or [])[:40]},
        "number_trace": nt,
        "warnings": warns,
    }


def audit_gate_result(audit, name="G21"):
    """把 summarize_audit 结果转成账本行（advisory 门禁 G21；旧 G13 语义不动）。

    三档：有告警 -> fail（由 gates.ADVISORY_GATES 决定不阻断）；真的量了且 0 告警 -> pass；
    一帧都没量到（没有帧/没有采集）-> skipped（写明原因，绝不冒充通过）。
    """
    if not isinstance(audit, dict) or not audit.get("frames"):
        return dict(gate=name, status="skipped",
                    detail="屏幕文字体检没有执行（没有可检查的帧/文字框）",
                    values={"frames": int((audit or {}).get("frames") or 0)})
    warns = list(audit.get("warnings") or [])
    vals = {"frames": int(audit.get("frames") or 0),
            "contrast_checked": int((audit.get("contrast") or {}).get("checked") or 0),
            "contrast_below": len((audit.get("contrast") or {}).get("below") or []),
            "readability_below": len((audit.get("readability") or {}).get("below") or []),
            "occlusion_prose": len((audit.get("occlusion") or {}).get("prose") or []),
            "occlusion_atomic": len((audit.get("occlusion") or {}).get("atomic") or []),
            "numbers_unmatched": len((audit.get("number_trace") or {}).get("unmatched") or []),
            "numbers_checked": int((audit.get("number_trace") or {}).get("checked") or 0)}
    if warns:
        return dict(gate=name, status="fail",
                    detail="屏幕文字体检 %d 条告警：%s" % (len(warns), "；".join(warns[:3])),
                    values=vals)
    return dict(gate=name, status="pass",
                detail="%d 帧 / 对比度 %d 框 / 数字 %d 个，无告警"
                % (vals["frames"], vals["contrast_checked"], vals["numbers_checked"]),
                values=vals)


def write_audit(work_dir, audit_rep):
    """落盘 work/qa/text_audit.json，返回路径。"""
    out_dir = os.path.join(str(work_dir), "qa")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "text_audit.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(audit_rep, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    return path


def audit_scan(tl, scenes_mod, script, *, brief=None, safe=None, sub_band=None,
               work=None, theme=None, sources=None, max_scenes=None):
    """一站式：跑 scan(audit=True) 并收口体检结果（advisory，不改 G13）。

    返回 {"audit": <work/qa/text_audit.json 结构>, "layout": <scan rep>, "gate": <G21 账本行>}；
    传了 work 时自动写 work/qa/text_audit.json。调用方（render.py）推荐：
        res = qatext.audit_scan(tl, scenes_mod, script, safe=K.SAFE, sub_band=K.SUB_BAND,
                                work=work, brief=brief_doc)
        lg.add('G21', '屏幕文字真实性与可读性', res['gate']['status'], res['gate']['detail'])
    """
    rep = scan(tl, scenes_mod, script, safe=safe, sub_band=sub_band,
               max_scenes=max_scenes, audit=True, brief=brief, theme=theme, sources=sources)
    acc = rep.pop("_audit_acc", None) or _new_audit_acc()
    audit = summarize_audit(acc, sources=sources, script=script, brief=brief)
    if work:
        try:
            audit["path"] = write_audit(work, audit)
        except Exception as e:              # noqa: BLE001
            audit["write_error"] = str(e)
    return {"audit": audit, "layout": rep, "gate": audit_gate_result(audit)}



def scan(tl, scenes_mod, script, safe=None, sub_band=None, max_scenes=None, *,
         audit=False, brief=None, theme=None, sources=None):
    """逐场景重渲关键帧并收集文字框，返回报告 dict。

    约束：必须**进程内**调用 scenes_mod（采集器是模块级全局），不能起子进程。

    audit=True（2026-12 起，可选）时额外做**屏幕文字真实性与版式体检**（P0-4，advisory）：
    对比度 / 手机宽度等效字号 / 遮挡比例 / 屏幕数字可追溯，结果放进 rep["audit"] 并
    把告警追加进 rep["warnings"]（**不**改 errors / gate_result 语义；默认 audit=False
    时输出与旧版完全一致）。体检需拿到真实帧（draw_frame 返回 PIL.Image）才能量对比度；
    拿不到帧时对比度记 skipped，其余项照查。
    """
    rep = {"errors": [], "warnings": [], "checked": 0, "skipped": [],
           "failed": [], "boxes": 0}
    if scenes_mod is None or not hasattr(scenes_mod, "text_qa_start"):
        rep["skipped"].append("scenes.py 不支持文字框采集（旧版/自写渲染器）：本片没查")
        return rep
    _audit_acc = _new_audit_acc() if audit else None
    _audit_src = None
    if audit:
        _audit_src = sources if sources is not None else collect_sources(script, brief)
    # 显示上限由渲染器声明（scenes.display_cap），门禁端不复制这个数字：
    # 两边各写一份 24 会悄悄漂移——这正是本次「画面少了一半字、G13 全绿」的成因。
    cap_fn = getattr(scenes_mod, "display_cap", None)
    if not callable(cap_fn):
        # 旧版 scenes.py 没有声明上限：这一类错误**没查**，必须写进 skipped，
        # 否则报告里和「查了 0 处」长得一样。
        rep["skipped"].append(
            "scenes.py 没有 display_cap()（旧版/自写渲染器）：本片没查「框内文字被裁」"
            "（框相交/越界照查）")
        cap_fn = None
    scenes = list((tl or {}).get("scenes") or [])
    if max_scenes:
        scenes = scenes[:int(max_scenes)]
    for s in scenes:
        stype = str(s.get("scene_type") or s.get("type") or "")
        # 字段白名单必须覆盖渲染器真的会用 _draw_text 画的文本字段，否则只有
        # chapter/midcap/lead/by/sub 的段会被当成"无文字"跳过——实测 chapter-only
        # 段确实画出章节标题（big 为空时回退 chapter），midcap-only 的 statement
        # 段画出中部副标，旧白名单把两者都标"本段无文字"，G13 整段跳过。
        any_txt = bool(s.get("big") or s.get("text") or s.get("kicker")
                       or s.get("chapter") or s.get("midcap") or s.get("lead")
                       or s.get("by") or s.get("sub")
                       or s.get("items") or s.get("stats") or s.get("series")
                       or s.get("steps") or s.get("sides") or s.get("quote"))
        if not any_txt:
            rep["skipped"].append("%s: 本段无文字" % s.get("id"))
            continue
        # 「框内文字被裁」：渲染器把超长大字硬截断（statement 只画前 24 字），
        # 框本身再合规也救不回来——观众看到的是断句。这条静态查，不依赖关键帧。
        if cap_fn is not None:
            try:
                cap = cap_fn(s)
            except Exception as e:                          # noqa: BLE001
                rep["failed"].append("%s: display_cap() 调用失败 %s" % (s.get("id"), e))
                cap = None
            if cap is not None:
                want = str(s.get("big") or s.get("text") or "")
                try:
                    cap = int(cap)
                except (TypeError, ValueError):
                    cap = None
                if cap is not None and len(want) > cap:
                    rep["errors"].append(
                        "%s: 文字被渲染器截断（%d 字 > 上限 %d，只画前 %d 字，开头 %r）"
                        % (s.get("id"), len(want), cap, cap, want[:20]))
        got = 0
        failed = False
        for lt in _scene_frames(s):
            scenes_mod.text_qa_start()
            try:
                _tg = float(s.get("start") or 0.0) + lt
                _frame = scenes_mod.draw_frame(s, lt, float(s.get("dur") or 0.0),
                                               _tg, script,
                                               int(round(_tg * float(tl.get("fps") or 30))))
            except Exception as e:                              # noqa: BLE001
                # 渲染失败**不是**"本段没文字"：它意味着这一段的压盖查不到。
                # 单独记进 failed，由 gate_result 降级为 skipped——以前混进 skipped，
                # 其他段查到 0 错就整条记 pass，"有段没查成"被当成"全片无压盖"。
                rep["failed"].append("%s: 采集帧渲染失败 %s" % (s.get("id"), e))
                scenes_mod.text_qa_take()
                failed = True
                break
            boxes = scenes_mod.text_qa_take()
            got += len(boxes)
            errs, warns = find_conflicts(boxes, safe=safe, sub_band=sub_band)
            for e in errs:
                rep["errors"].append("%s@%.2fs %s" % (s.get("id"), lt, e))
            for w in warns:
                rep["warnings"].append("%s@%.2fs %s" % (s.get("id"), lt, w))
            if audit:
                # 体检在**同一帧**上补画字幕（与 render 同参），再合并场景框与字幕框：
                # 对比度/字号/遮挡/数字追溯都必须覆盖字幕；G13 的 find_conflicts 用的
                # 仍是场景框（上面那两行），避免把"字幕压正文"变成新的 G13 error。
                _sub_boxes = []
                try:
                    _frame, _sub_boxes, _sub_why = _draw_audit_subtitle(
                        _frame, scenes, _tg, script, theme=theme)
                    if _sub_boxes:
                        _audit_acc["subtitle_meta"] += len(_sub_boxes)
                    if _sub_why:
                        _audit_acc["skipped"].append(_sub_why)
                except Exception as e:                      # noqa: BLE001
                    _audit_acc["skipped"].append("字幕体检失败：%s" % e)
                # 数字追溯只采**稳定帧**（>=30% 段长）：逐字/滚动数字在显现期会扫出一串
                # 中间值（15/25/33…），它们不是屏幕上最终给观众的数字，收进来只会
                # 制造"数字无出处"的假告警。对比度/字号/遮挡仍逐帧查（显现期也是成片内容）。
                _dur_s = float(s.get("dur") or 0.0)
                _stable = (lt >= _dur_s * 0.30) if _dur_s > 0 else True
                _audit_frame(_audit_acc, list(boxes) + list(_sub_boxes), _frame,
                             _tg, s.get("id"), sources=_audit_src,
                             collect_numbers=_stable)
        if failed:
            continue
        rep["checked"] += 1
        rep["boxes"] += got
        if got == 0:
            rep["skipped"].append("%s(%s): 采集到 0 个文字框" % (s.get("id"), stype))
    if audit:
        _audit = summarize_audit(_audit_acc, sources=_audit_src, script=script, brief=brief)
        if _audit_acc.get("skipped"):
            _audit["skipped"] = _audit_acc["skipped"][:20]
        rep["audit"] = _audit
        rep["warnings"].extend(_audit.get("warnings") or [])
        rep["_audit_acc"] = _audit_acc
    return rep


def gate_result(rep, name="G13"):
    """把 scan() 的结果转成账本行（与 render.py 的 GateLedger 对齐）。

    三档语义必须严格（顺序也有讲究）：
      * 有 error 就是 fail——**哪怕同时有段没查完**：错就是错，不能被 skipped 吞掉
        （旧实现先判"checked==0 且全跳过"，于是"首帧查到压盖、次帧渲染崩"会被记成
        skipped，压盖证据直接消失）；
      * 一段都没真正检查（checked==0）记 skipped，不能因为"没报错"就写成 pass；
      * 有文字的场景**一个文字框都没采到**（boxes==0）说明采集钩子失效/全被裁掉，
        这不是"0 处压盖"，只能记 skipped。
    """
    checked = int(rep.get("checked") or 0)
    boxes = int(rep.get("boxes") or 0)
    why = [str(x) for x in (rep.get("skipped") or [])]
    if rep.get("errors"):
        return dict(gate=name, status="fail",
                    detail="%d 处版式冲突：%s" % (len(rep["errors"]),
                                                 "；".join(rep["errors"][:3])),
                    values={"errors": rep["errors"][:20],
                            "scenes": checked, "boxes": boxes})
    if checked == 0:
        return dict(gate=name, status="skipped",
                    detail="没有可检查的场景（%s）"
                           % ("；".join(why[:2]) or "时间轴里没有段"))
    if rep.get("failed"):
        return dict(gate=name, status="skipped",
                    detail="%d 段采集帧渲染失败，这些段的压盖无法证明（不能当 0 处压盖）：%s"
                           % (len(rep["failed"]), "；".join(str(x) for x in rep["failed"][:2])),
                    values={"scenes": checked, "boxes": boxes,
                            "failed": [str(x) for x in rep["failed"][:10]]})
    if boxes == 0:
        return dict(gate=name, status="skipped",
                    detail="%d 段有文字但一个文字框都没采到（采集钩子失效或框全被裁掉，"
                           "不能当作 0 处压盖）：%s"
                           % (checked, "；".join(why[:2]) or "采集端没记录任何落笔矩形"),
                    values={"scenes": checked, "boxes": 0})
    if rep.get("skipped"):
        return dict(gate=name, status="pass",
                    detail="%d 段 / %d 个文字框，0 处压盖（%d 段跳过：%s）"
                           % (rep["checked"], rep["boxes"], len(rep["skipped"]),
                              rep["skipped"][0]),
                    values={"scenes": rep["checked"], "boxes": rep["boxes"]})
    return dict(gate=name, status="pass",
                detail="%d 段 / %d 个文字框，0 处压盖" % (rep["checked"], rep["boxes"]),
                values={"scenes": rep["checked"], "boxes": rep["boxes"]})


# ---------------------------------------------------------------- 自检
def _selftest():
    """字段白名单回归：只含 chapter / midcap 的段也必须进入扫描（不能标“本段无文字”）。"""
    class FakeScenes:
        def __init__(self):
            self.drawn = []
            self._boxes = []

        def text_qa_start(self):
            self._boxes = []

        def text_qa_take(self):
            out, self._boxes = self._boxes, []
            return out

        def draw_frame(self, scene, t_local, dur, t_global, script, frame):
            self.drawn.append(scene.get("id"))
            self._boxes = [(str(scene.get("big") or scene.get("chapter") or scene.get("midcap")),
                           100.0, 100.0, 400.0, 160.0, 40, "body")]
            return None

        def display_cap(self, scene):
            return None

    mod = FakeScenes()
    tl = {"fps": 30, "total": 6.0, "scenes": [
        {"id": "s_chapter", "type": "chapter", "start": 0.0, "end": 2.0, "dur": 2.0,
         "chapter": "03 · 章节"},
        {"id": "s_midcap", "type": "statement", "scene_type": "statement", "start": 2.0,
         "end": 4.0, "dur": 2.0, "midcap": "仅中部副标"},
        {"id": "s_none", "type": "chapter", "start": 4.0, "end": 6.0, "dur": 2.0},
    ]}
    rep = scan(tl, mod, {})
    skipped = " ".join(rep["skipped"])
    fails = []
    if rep["checked"] != 2 or rep["failed"]:
        fails.append("checked=%r failed=%r" % (rep["checked"], rep["failed"]))
    if "s_chapter" in skipped or "s_midcap" in skipped:
        fails.append("chapter/midcap 段仍被标无文字：%r" % rep["skipped"])
    if "s_none" not in skipped:
        fails.append("真正无文字的段没有被跳过：%r" % rep["skipped"])
    if sorted(set(mod.drawn)) != ["s_chapter", "s_midcap"]:
        fails.append("渲染器实际被调用的段不对：%r" % mod.drawn)
    # ---- P0-4 文字体检纯函数回归（advisory；不改 G13 语义）----
    if "audit" in rep:
        fails.append("audit=False 时不应产出 audit 字段（默认行为必须与旧版一致）")
    if rep["warnings"]:
        fails.append("audit=False 时 warnings 应保持不变：%r" % rep["warnings"][:2])
    # 中文数字/单位表
    cn_cases = {"十": 10, "十五": 15, "二十": 20, "一百零五": 105, "两千": 2000,
                "三万": 30000, "一点五": 1.5, "一百二十三": 123}
    for s, want in cn_cases.items():
        got = cn_to_number(s)
        if got is None or abs(got - want) > 1e-9:
            fails.append("cn_to_number(%r)=%r，期望 %r" % (s, got, want))
    # 屏幕数字抽取：排除编号/时钟/URL/版本号/短数字；单位与小数保留
    nums = extract_numbers("01 · 章节 增长 35.2% 与 120 条 3 步 12:30 见 https://a.com/v1.2.3", screen=True)
    vals = [(t["raw"], t["value"], t.get("skip")) for t in nums]
    if not any(v[0] == "35.2%" and abs(v[1] - 35.2) < 1e-9 and not v[2] for v in vals):
        fails.append("屏幕数字 35.2%% 未抽取：%r" % vals)
    if not any(v[0] == "120" and abs(v[1] - 120) < 1e-9 and not v[2] for v in vals):
        fails.append("屏幕数字 120 未抽取：%r" % vals)
    if any(v[1] in (12.0, 30.0, 1.2, 2.3) for v in vals):
        fails.append("时钟/URL/版本号里的数字被误抽：%r" % vals)
    if any("01" in v[0] for v in vals):
        fails.append("编号 01 未排除：%r" % vals)
    # 数字可追溯：35% 由 35.2% 舍入、120 由 118 舍入、1.2 万由 1.2 万精确匹配；无出处要报
    src = {"lines": [{"text": "增长 35.2%，约 118 条，1.2 万用户"}]}
    tr_ok = trace_numbers(["增长 35% 与 120 条", "1.2万用户", "01 · 章节"], src)
    if not tr_ok["judged"] or tr_ok["unmatched"]:
        fails.append("可追溯数字被误报：%r" % (tr_ok["unmatched"],))
    tr_bad = trace_numbers(["增长 99%"], src)
    if len(tr_bad["unmatched"]) != 1:
        fails.append("无出处数字 99%% 未报：%r" % (tr_bad["unmatched"],))
    # 对比度：1.2:1 必不过（大字 3:1）；10:1 必过；纯色框 measured=False 不冒充通过
    try:
        from PIL import Image as _I, ImageDraw as _D, ImageFont as _F
        try:
            _fnt = _F.truetype(r"C:\Windows\Fonts\msyh.ttc", 56)
        except Exception:                       # noqa: BLE001
            _fnt = _F.load_default()
        im = _I.new("RGB", (400, 200), (20, 22, 26))
        _dd = _D.Draw(im)
        _dd.rectangle([20, 20, 380, 100], fill=(28, 30, 34))
        _dd.text((40, 26), "低对比字", font=_fnt, fill=(44, 46, 50))
        _dd.rectangle([20, 120, 380, 190], fill=(245, 247, 250))
        _dd.text((40, 126), "高对比字", font=_fnt, fill=(10, 12, 16))
        c_bad = audit_contrast(("低对比", 20.0, 20.0, 380.0, 100.0, 60.0, "body"), im)
        if not c_bad["measured"] or c_bad["pass"] or c_bad["ratio"] > 2.0:
            fails.append("低对比度框未被判不足：%r" % c_bad)
        c_ok = audit_contrast(("高对比", 20.0, 120.0, 380.0, 190.0, 60.0, "body"), im)
        if not c_ok["measured"] or c_ok["ratio"] < 3.0:
            fails.append("高对比度框被误判：%r" % c_ok)
        c_flat = audit_contrast(("无墨", 0.0, 0.0, 400.0, 200.0, 60.0, "body"),
                                _I.new("RGB", (400, 200), (20, 22, 26)))
        if c_flat["measured"]:
            fails.append("纯色框不应量出对比度：%r" % c_flat)
        # 手机宽度等效字号：30px@1920 -> 13.3 < 16 告警；46px -> 20.5 不告警
        rd = audit_readability([("小标签", 0, 0, 100, 30, 30, "body"),
                                ("正常字幕", 0, 0, 100, 50, 46, "body")], canvas_w=1920)
        if len(rd["below"]) != 1 or rd["below"][0]["text"] != "小标签":
            fails.append("手机等效字号判定不对：%r" % rd)
        # 遮挡：正文被盖 50% -> prose；小于 15% -> 不报；短标签被盖 -> atomic
        occ = audit_occlusion([
            ("这是一段比较长的正文内容用于遮挡测试", 0, 0, 400, 60, 40, "body"),
            ("盖住它", 0, 0, 200, 60, 40, "body"),
            ("03", 0, 100, 100, 160, 40, "number"),
            ("贴纸", 0, 100, 60, 160, 30, "body"),
        ])
        if not occ["prose"] or not occ["atomic"]:
            fails.append("遮挡比例告警缺失：%r" % occ)
    except Exception as e:                          # noqa: BLE001
        fails.append("对比度/字号/遮挡自检异常：%s" % e)
    # audit=True 且无帧（FakeScenes 返回 None）：对比度记 skipped，不崩溃、不改 errors
    rep_audit = scan(tl, mod, {"title": "t", "lines": []}, audit=True)
    if "audit" not in rep_audit or rep_audit["audit"]["frames"] != 12:
        fails.append("audit=True 未产出 audit 或帧数不对：%r" % rep_audit.get("audit"))
    elif rep_audit["audit"]["contrast"]["judged"] and rep_audit["audit"]["contrast"]["checked"]:
        fails.append("无帧时对比度不应冒充 measured")
    if rep_audit["errors"]:
        fails.append("audit 不应新增 G13 errors：%r" % rep_audit["errors"])
    ag = audit_gate_result(rep_audit["audit"])
    if ag["gate"] != "G21":
        fails.append("audit_gate_result 门禁 id 不对：%r" % (ag,))
    for f in fails:
        print("  FAIL " + f)
    print("qatext --selftest: %s（checked=%d boxes=%d skipped=%r；audit=%s）"
          % ("PASS" if not fails else "FAIL", rep["checked"], rep["boxes"], rep["skipped"],
             "ok" if not fails else "FAIL"))
    return 0 if not fails else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv[1:]:
        sys.exit(_selftest())
    print("qatext.py 是 G13 门禁库（被 render.py 导入）；自检：python qatext.py --selftest")
    sys.exit(0)
