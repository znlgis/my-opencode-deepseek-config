# -*- coding: utf-8 -*-
"""platformcheck.py — 把 platforms.py 的平台交付规格接进预检、门禁账本与交付报告。

为什么需要它
------------
platforms.py 早就有规格矩阵与 check_delivery()，但产线从未调用它：成片可以 16:9 横屏发
抖音、也可以超时长，直到上传后才发现。本模块只做「接线 + 不确定性标注」，不新增任何
平台数值：画幅 / 比例 / 时长判定全部委托 platforms.check_delivery()（单一真源）。

平台从哪来（优先级从高到低）
----------------------------
  1. 显式 --platform（命令行）
  2. film.json 的 platform 字段（作者显式声明）
  3. work/intake.json 的 platform（intake.detect_platform 的关键词推断）
都没有 -> None。**绝不默认 generic**（没有平台时 G17 记 skipped / n/a，不冒充通过）。

三档诚实口径
------------
  * pass    真的按规格查过并通过（提醒不改变判定；规格来源 observed 的提醒仍保留）；
  * fail    尺寸 / 比例 / 时长超限（check_delivery 的 fails）；
  * skipped 有「没确认」的项：交付尺寸未知、时长未知、时长上限未核对；
  * n/a     没有指定平台（账本里同样记 skipped，文案写明 n/a）；
  * 规格来源 inferred 的提醒、observed 非官方核对的提醒、intake 推断的提醒、安全区
    经验值的提醒都保留在 warns / 报告里——不把二手规格写成官方确认。

安全区
------
platforms.py 的 safe_area 百分比是排版经验值（不是官方数值）。本模块把它换算成参考像素
矩形，并在调用方给出当前布局的 SAFE / SUB_BAND 时比较：布局超出平台经验安全区会记
safe_area_layout_exceeds / safe_area_subtitle_exceeds 提醒（不改变 check_delivery 判定，
但会列进报告「缺口与建议」）。

用法（CLI 只读，不联网、不上传）
--------------------------------
    python platformcheck.py --film film.json --work work --platform douyin \
        --width 1080 --height 1920 --duration 60 [--json] [--out out/PLATFORM-CHECK.md] [--strict]

退出码：0 通过（或 n/a / skipped 且未加 --strict）；1 fail（或 --strict 下 skipped/n/a）；
        2 用法错误或未知平台 id。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import platforms as P

GATE_ID = "G17"
GATE_TITLE = "平台交付规格（画幅 / 比例 / 时长 / 安全区经验值）"

ORIGIN_EXPLICIT = "explicit"
ORIGIN_FILM = "film"
ORIGIN_INTAKE = "intake"
ORIGIN_DIRECT = "direct"
ORIGIN_NONE = "none"
ORIGIN_LABELS = {
    ORIGIN_EXPLICIT: "显式 --platform",
    ORIGIN_FILM: "film.json 的 platform 字段",
    ORIGIN_INTAKE: "intake 关键词推断（未确认）",
    ORIGIN_DIRECT: "直接指定平台 id",
    ORIGIN_NONE: "未指定",
}

# 这些 warn 表示「那一项没有确认」，有它就不能把 G17 记 pass（skipped != 通过）。
UNVERIFIED_CODES = ("duration_limit_unverified", "duration_unverified", "size_unverified")

SAFE_AREA_NOTE = ("安全区四边占比是排版经验值（platforms.py 声明），不是平台官方数值；"
                  "像素矩形按目标规格画布换算。")

ADVICE = {
    "size_mismatch": "按目标平台画布重设输出（film.json 的 video / --layout），或显式 --platform 换成与当前成片匹配的平台。",
    "aspect_mismatch": "按平台画幅重排版式后重出，不要只改文件名或改分辨率数字。",
    "duration_exceeded": "剪到平台上限内或拆成多段；改完重跑 layout 与 qa。",
    "duration_limit_unverified": "该平台时长上限未核对：到平台帮助中心确认后更新 platforms.py 的 max_duration_s / source / verified_at，别把 None 当无上限。",
    "duration_unverified": "当前没有可用的实测/排轴时长：先跑 --stage layout（预检）或成片 QA 的 probe（交付）后再判时长。",
    "size_unverified": "没有可确认的交付尺寸：检查 film.json 的 video 块与渲染产物。",
    "spec_inferred": "平台规格来源 inferred：不能当官方规格引用，需人工核对来源后再作为交付依据。",
    "spec_observed_not_official": "规格是生产规格表快照而非官方核对：发布前对照平台官方帮助中心确认（安全区只是排版经验值）。",
    "platform_inferred": "平台来自 intake 关键词推断：请用 --platform 或 film.json 的 platform 显式确认。",
    "orientation_mixed": "画幅方向与平台不一致：按平台画幅重排。",
    "safe_area_layout_exceeds": "版式正文安全区超出平台经验安全区：调整安全边距/字号让开平台 UI 区域。",
    "safe_area_subtitle_exceeds": "字幕带超出平台经验安全区：上移/收窄字幕带，避免被底部文案或按钮遮住。",
    "unknown_platform": "用 platforms.py --list 查看可用平台 id，然后显式 --platform <id>。",
}


# ---------------------------------------------------------------- 平台解析

def _pick_platform(value, origin):
    """从一个来源取平台 id；空/None 返回 None，类型或 id 非法抛 ValueError（带来源）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("%s 的 platform 必须是字符串（平台 id 或别名），收到 %s"
                         % (ORIGIN_LABELS.get(origin, origin), type(value).__name__))
    raw = value.strip()
    if not raw:
        return None
    try:
        pid = P.canonical_id(raw)
    except ValueError as exc:
        raise ValueError("%s 的 platform=%r 无法识别：%s"
                         % (ORIGIN_LABELS.get(origin, origin), raw, exc)) from exc
    if pid is None:
        return None
    return {"id": pid, "origin": origin, "inferred": origin == ORIGIN_INTAKE,
            "declared": origin in (ORIGIN_EXPLICIT, ORIGIN_FILM), "raw": raw,
            "label": ORIGIN_LABELS.get(origin, origin)}


def resolve_platform(explicit=None, film=None, intake=None):
    """按优先级解析目标平台：--platform > film.json.platform > intake.json.platform。

    返回 {id, origin, inferred, declared, raw, label}；都没有时 id=None、origin="none"。
    平台 id 不认识时抛 ValueError（调用方记 fail，不静默回落 generic）。
    """
    film_value = film.get("platform") if isinstance(film, dict) else None
    intake_value = intake.get("platform") if isinstance(intake, dict) else None
    for origin, value in ((ORIGIN_EXPLICIT, explicit),
                          (ORIGIN_FILM, film_value),
                          (ORIGIN_INTAKE, intake_value)):
        picked = _pick_platform(value, origin)
        if picked is not None:
            return picked
    return {"id": None, "origin": ORIGIN_NONE, "inferred": False, "declared": False,
            "raw": None, "label": ORIGIN_LABELS[ORIGIN_NONE]}


def _normalized_resolved(resolved, platform_id):
    """补全/校验调用方传来的 resolved 信息（没有就按直接指定处理）。"""
    if isinstance(resolved, dict) and resolved.get("id") == platform_id:
        out = dict(resolved)
    else:
        out = {"id": platform_id, "origin": ORIGIN_DIRECT, "inferred": False,
               "declared": True, "raw": platform_id}
    out.setdefault("label", ORIGIN_LABELS.get(out.get("origin"), str(out.get("origin") or "")))
    return out


# ---------------------------------------------------------------- 小工具

def _positive_int(value):
    """正整数 -> int；None/布尔/非整/<=0 -> None（未知，不是 0）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, float) and not value.is_integer():
            return None
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _positive_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _layout_default_size():
    """当前画布缺省尺寸：优先 layoutkit（与渲染同源），导入失败按环境变量兜底。"""
    try:
        import layoutkit as LK
        return int(LK.W), int(LK.H)
    except Exception:                                   # noqa: BLE001
        raw = (os.environ.get("VIDEO_STUDIO_LAYOUT") or "").strip().lower()
        if raw in ("portrait", "portrait-9x16", "9x16", "vertical"):
            return 1080, 1920
        return 1920, 1080


def delivery_size_from_film(film):
    """按 filmkit.video_plan 的优先级静态推交付尺寸（0 帧、不导入 filmkit 重栈）。

    width/height 优先，其次 out_width/out_height，缺省取当前画布 W/H。解析失败返回 (None, None)。
    """
    dw, dh = _layout_default_size()
    v = film.get("video") if isinstance(film, dict) else None
    v = v if isinstance(v, dict) else {}
    try:
        w = int(v.get("width") or v.get("out_width") or dw)
        h = int(v.get("height") or v.get("out_height") or dh)
    except (TypeError, ValueError):
        return None, None
    if w <= 0 or h <= 0:
        return None, None
    return w, h


def layout_safe_for(width, height):
    """当前布局 profile 与交付尺寸一致时返回 (SAFE, SUB_BAND, (W, H))，否则 (None, None, None)。"""
    try:
        import layoutkit as LK
    except Exception:                                   # noqa: BLE001
        return None, None, None
    try:
        w, h = int(LK.W), int(LK.H)
    except (TypeError, ValueError):
        return None, None, None
    if (w, h) != (width, height):
        return None, None, None
    return tuple(LK.SAFE), tuple(LK.SUB_BAND), (w, h)


def load_intake(work):
    """读 work/intake.json；缺失/坏 JSON 返回 None（只是没有来源，不崩）。"""
    p = os.path.join(str(work), "intake.json")
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def load_timeline_duration(work):
    """读 work/timeline.json 的 total（秒）；缺失/坏文件/非正返回 None。"""
    p = os.path.join(str(work), "timeline.json")
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return _positive_float(data.get("total"))


# ---------------------------------------------------------------- 交付评估

def _finding(code, message):
    return {"code": code, "message": message}


def no_platform_block(resolved=None):
    """没有指定平台时的块：status=n/a，账本记 skipped（skipped != 通过）。"""
    res = dict(resolved) if isinstance(resolved, dict) else {
        "id": None, "origin": ORIGIN_NONE, "inferred": False, "declared": False,
        "raw": None, "label": ORIGIN_LABELS[ORIGIN_NONE]}
    return {
        "gate": GATE_ID, "title": GATE_TITLE, "status": "n/a", "gate_status": "skipped",
        "ok": None, "id": None, "name": None, "resolution": res, "spec": None,
        "measured": {"width": None, "height": None, "duration_s": None,
                     "duration_source": "unknown", "size_source": "unknown"},
        "fails": [], "warns": [], "unverified": [], "advice": [], "safe_rect": None,
        "safe_area_note": SAFE_AREA_NOTE,
        "detail": ("未指定目标平台（n/a）：平台交付规格检查未执行（skipped != 通过）。"
                   "要查就传 --platform、写 film.json 的 platform，或在 intake 的 note 里写平台名"),
    }


def invalid_block(message, raw="", origin=ORIGIN_EXPLICIT):
    """平台 id 无法识别时的块：status=fail（不静默回落 generic）。"""
    return {
        "gate": GATE_ID, "title": GATE_TITLE, "status": "fail", "gate_status": "fail",
        "ok": False, "id": None, "name": None,
        "resolution": {"id": None, "origin": origin, "inferred": False, "declared": True,
                       "raw": raw, "label": ORIGIN_LABELS.get(origin, origin)},
        "spec": None,
        "measured": {"width": None, "height": None, "duration_s": None,
                     "duration_source": "unknown", "size_source": "unknown"},
        "fails": [_finding("unknown_platform", str(message))], "warns": [], "unverified": [],
        "advice": [ADVICE["unknown_platform"]], "safe_rect": None,
        "safe_area_note": SAFE_AREA_NOTE,
        "detail": "未知平台：%s" % message,
    }


def _axis_text(x0, y0, x1, y1, rx0, ry0, rx1, ry1):
    sides = []
    if x0 < rx0:
        sides.append("左 %d px" % (rx0 - x0))
    if x1 > rx1:
        sides.append("右 %d px" % (x1 - rx1))
    if y0 < ry0:
        sides.append("上 %d px" % (ry0 - y0))
    if y1 > ry1:
        sides.append("下 %d px" % (y1 - ry1))
    return "、".join(sides)


def _compose_detail(block):
    """把块压成一行给门禁账本 / 报告摘要的 detail（不省略未确认项）。"""
    status = block.get("status")
    if status == "n/a":
        return block.get("detail") or "未指定目标平台（n/a，skipped != 通过）"
    name = block.get("name") or block.get("id") or "平台"
    if status == "fail":
        fails = block.get("fails") or []
        shown = "；".join("[%s] %s" % (f.get("code"), f.get("message")) for f in fails[:2])
        more = "；另有 %d 项" % (len(fails) - 2) if len(fails) > 2 else ""
        return "%s FAIL（%d 项）：%s%s" % (name, len(fails), shown, more)
    m = block.get("measured") or {}
    spec = block.get("spec") or {}
    parts = []
    parts.append("尺寸 %sx%s" % (m.get("width") or "?", m.get("height") or "?"))
    if m.get("duration_s") is not None:
        limit = spec.get("max_duration_s")
        parts.append("时长 %.2fs（上限 %s）" % (float(m["duration_s"]),
                                                 ("%gs" % float(limit)) if limit is not None else "未核对"))
    else:
        parts.append("时长未知")
    src = spec.get("source") or "?"
    head = "%s：%s；规格来源 %s（快照 %s）" % (name, "、".join(parts), src, spec.get("verified_at") or "-")
    warns = block.get("warns") or []
    codes = []
    for w in warns:
        c = w.get("code")
        if c and c not in codes:
            codes.append(c)
    if status == "skipped":
        unv = block.get("unverified") or []
        return "未确认（不计通过）：%s；未确认项 %s" % (head, "、".join(unv) if unv else "见 warns")
    tail = "；提醒 %d 条（%s）" % (len(warns), "、".join(codes[:4])) if warns else ""
    return "通过：%s%s" % (head, tail)


def _build_advice(fails, warns, origin_inferred):
    out = []
    for f in list(fails) + list(warns):
        code = f.get("code") if isinstance(f, dict) else None
        tip = ADVICE.get(code or "")
        if tip and tip not in out:
            out.append(tip)
    if origin_inferred:
        tip = ADVICE["platform_inferred"]
        if tip not in out:
            out.append(tip)
    return out


def check(platform_id, *, resolved=None, width=None, height=None, duration_s=None,
          duration_source="unknown", size_source="unknown",
          layout_safe=None, layout_sub_band=None, layout_size=None):
    """对交付参数执行 platforms.check_delivery，返回平台交付规格块（dict）。

    width/height/duration_s 可以是 None（未知）：不会假称通过——对应检查跳过，并在
    unverified 里列出来，status 记 skipped。全部判定数字来自 platforms.py，本函数不新增规格。
    """
    if platform_id is None or (isinstance(platform_id, str) and not platform_id.strip()):
        return no_platform_block(resolved)
    try:
        canonical = P.canonical_id(platform_id)
    except ValueError as exc:
        return invalid_block(str(exc), raw=str(platform_id))
    if canonical is None:
        return no_platform_block(resolved)
    spec = P.spec_for(canonical)
    spec["id"] = canonical
    exp_w, exp_h = [int(x) for x in spec["size"]]
    spec["safe_rect"] = list(P.safe_rect(canonical, exp_w, exp_h))
    res = _normalized_resolved(resolved, canonical)
    w = _positive_int(width)
    h = _positive_int(height)
    dur = _positive_float(duration_s)
    size_known = w is not None and h is not None
    eff_w = w if w is not None else exp_w
    eff_h = h if h is not None else exp_h
    eff_dur = dur if dur is not None else 1.0
    raw = P.check_delivery(canonical, width=eff_w, height=eff_h, duration_s=eff_dur)
    fails = list(raw.get("fails") or [])
    warns = list(raw.get("warns") or [])
    if not size_known:
        drop = {"size_mismatch", "aspect_mismatch", "orientation_mixed"}
        fails = [f for f in fails if f.get("code") not in drop]
        warns = [x for x in warns if x.get("code") not in drop]
        warns.append(_finding(
            "size_unverified",
            "交付尺寸未知（width=%r, height=%r）：尺寸/比例/画幅方向三项没查，不能据此宣称画幅合规"
            % (width, height)))
    if dur is None:
        fails = [f for f in fails if f.get("code") != "duration_exceeded"]
        warns.append(_finding(
            "duration_unverified",
            "交付时长未知（source=%s）：时长上限检查没做，不能据此宣称时长合规" % duration_source))
    # 规格来源的不确定性：inferred / observed 都写明，不冒充实测或官方确认。
    src = spec.get("source")
    if src == P.SOURCE_INFERRED:
        warns.append(_finding(
            "spec_inferred",
            "%s 的平台规格来源为 inferred（推断/自相矛盾，verified_at=%s）：不能当官方规格引用，"
            "发布前人工核对来源" % (spec.get("name"), spec.get("verified_at"))))
    elif src == P.SOURCE_OBSERVED:
        warns.append(_finding(
            "spec_observed_not_official",
            "%s 的平台规格来源为 observed（生产规格表/公开资料快照 %s，未逐条回官方核对）："
            "发布前请对照平台帮助中心确认" % (spec.get("name"), spec.get("verified_at"))))
    elif src != P.SOURCE_OFFICIAL:
        warns.append(_finding(
            "spec_source_unknown",
            "%s 的规格来源 %r 不在三档枚举内：来源状态未知，不能当已确认" % (spec.get("name"), src)))
    if res.get("origin") == ORIGIN_INTAKE:
        warns.append(_finding(
            "platform_inferred",
            "目标平台 %s 来自 intake 关键词推断（raw=%r），未显式确认；推断有误请用 --platform 或 "
            "film.json 的 platform 声明" % (spec.get("name"), res.get("raw"))))
    # 安全区：布局 profile 的正文安全区/字幕带 vs 平台经验安全区（仅同尺寸画布比较）。
    if size_known and (w, h) == (exp_w, exp_h) and layout_size is not None \
            and tuple(layout_size) == (w, h):
        rx0, ry0, rx1, ry1 = P.safe_rect(canonical, w, h)
        for label, rect, code in (("正文安全区", layout_safe, "safe_area_layout_exceeds"),
                                  ("字幕带", layout_sub_band, "safe_area_subtitle_exceeds")):
            if rect is None:
                continue
            try:
                lx0, ly0, lx1, ly1 = [int(x) for x in rect]
            except (TypeError, ValueError):
                continue
            if lx0 < rx0 or ly0 < ry0 or lx1 > rx1 or ly1 > ry1:
                over = _axis_text(lx0, ly0, lx1, ly1, rx0, ry0, rx1, ry1)
                warns.append(_finding(
                    code,
                    "当前布局%s [%d,%d,%d,%d] 超出 %s 经验安全区 [%d,%d,%d,%d]（超出：%s）："
                    "平台 UI 可能遮挡这部分内容。安全区是排版经验值，不是官方数值；请让位或人工复核"
                    % (label, lx0, ly0, lx1, ly1, spec.get("name"), rx0, ry0, rx1, ry1, over)))
    unverified = []
    for item in warns:
        code = item.get("code")
        if code in UNVERIFIED_CODES and code not in unverified:
            unverified.append(code)
    if fails:
        status = "fail"
    elif unverified:
        status = "skipped"
    else:
        status = "pass"
    gate_status = "skipped" if status in ("skipped", "n/a") else status
    block = {
        "gate": GATE_ID, "title": GATE_TITLE, "status": status, "gate_status": gate_status,
        "ok": not fails, "id": canonical, "name": spec.get("name"), "resolution": res,
        "spec": spec,
        "measured": {"width": w, "height": h, "duration_s": dur,
                     "duration_source": duration_source, "size_source": size_source},
        "fails": fails, "warns": warns, "unverified": unverified,
        "safe_rect": list(spec["safe_rect"]), "safe_area_note": SAFE_AREA_NOTE,
        "advice": _build_advice(fails, warns, bool(res.get("inferred"))),
    }
    block["detail"] = _compose_detail(block)
    return block


# ---------------------------------------------------------------- 报告渲染（纯函数）

def _status_note(block):
    st = block.get("status")
    if st == "pass":
        n = len(block.get("warns") or [])
        return "**pass**" + ("（含 %d 条提醒，规格来源/提醒见下）" % n if n else "")
    if st == "fail":
        return "**fail**（%d 项未通过）" % len(block.get("fails") or [])
    if st == "skipped":
        return "**skipped**（有未确认项，不计通过；skipped != pass）"
    return "**n/a**（未指定平台；skipped != 通过）"


def report_lines(block):
    """把平台块渲染成 Markdown 行（不含小节标题）：给 QC 报告 / 交付检查单共用。"""
    L = []
    if not isinstance(block, dict):
        return ["（没有平台检查记录：本次没跑 --stage qa，或 platformcheck.py 缺失——skipped != 通过）"]
    res = block.get("resolution") or {}
    spec = block.get("spec") or {}
    m = block.get("measured") or {}
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    if block.get("id"):
        L.append("| 目标平台 | %s（%s） |" % (block.get("name") or block.get("id"), block.get("id")))
    else:
        L.append("| 目标平台 | 未指定（n/a） |")
    origin = res.get("origin") or ORIGIN_NONE
    origin_label = res.get("label") or ORIGIN_LABELS.get(origin, origin)
    if res.get("inferred"):
        origin_label += " ⚠ 推断，未显式确认"
    L.append("| 平台来源 | %s |" % origin_label)
    if spec:
        L.append("| 规格来源 | %s · 快照 %s（官方未核对；inferred 不可当官方规格） |"
                 % (spec.get("source") or "?", spec.get("verified_at") or "?"))
        limit = spec.get("max_duration_s")
        if limit is None:
            limit_txt = "无上限" if block.get("id") == "generic" else "未核对（None ≠ 无上限）"
        else:
            limit_txt = "%gs" % float(limit)
        L.append("| 规格依据 | %dx%d · %s · 时长上限 %s |"
                 % (int(spec["size"][0]), int(spec["size"][1]), spec.get("aspect") or "?", limit_txt))
        sa = spec.get("safe_area") or {}
        L.append("| 安全区（经验值） | 上%g%% / 下%g%% / 左%g%% / 右%g%% → 参考矩形 %s |"
                 % (float(sa.get("top_pct") or 0), float(sa.get("bottom_pct") or 0),
                    float(sa.get("left_pct") or 0), float(sa.get("right_pct") or 0),
                    block.get("safe_rect")))
    else:
        L.append("| 规格来源 | —（没有目标平台，规格未查） |")
    if m.get("width") is not None or m.get("duration_s") is not None:
        bits = []
        if m.get("width") is not None and m.get("height") is not None:
            bits.append("%dx%d" % (int(m["width"]), int(m["height"])))
        if m.get("duration_s") is not None:
            bits.append("%.2fs" % float(m["duration_s"]))
            bits.append("(来源 %s)" % (m.get("duration_source") or "unknown"))
        L.append("| 实测 / 输入 | %s |" % " · ".join(bits))
    else:
        L.append("| 实测 / 输入 | 未提供（不猜） |")
    L.append("| 平台结论 | %s |" % _status_note(block))
    gaps = []
    for item in list(block.get("fails") or []) + list(block.get("warns") or []):
        c = item.get("code")
        if c and c not in gaps:
            gaps.append(c)
    L.append("| 平台缺口 | %s |" % ("、".join("「%s」" % c for c in gaps) if gaps else "无"))
    L.append("")
    if spec:
        L.append("> 安全区提示：%s" % (block.get("safe_area_note") or SAFE_AREA_NOTE))
        L.append("")
    fails = block.get("fails") or []
    if fails:
        L.append("**未通过项**：")
        L.append("")
        for item in fails:
            L.append("- [%s] %s" % (item.get("code"), item.get("message")))
        L.append("")
    warns = block.get("warns") or []
    if warns:
        L.append("**提醒 / 未确认项**（提醒不改变 check_delivery 判定；未确认项会让结论记 skipped）：")
        L.append("")
        for item in warns:
            L.append("- [%s] %s" % (item.get("code"), item.get("message")))
        L.append("")
    advice = block.get("advice") or []
    if advice:
        L.append("**缺口与建议**：")
        L.append("")
        for i, tip in enumerate(advice, 1):
            L.append("%d. %s" % (i, tip))
        L.append("")
    return L


def render_markdown(block):
    """独立交付检查单（CLI --out 用）的 Markdown 文本。"""
    L = ["# 平台交付规格检查单（G17）", "",
         "> 由 platformcheck.py 按 platforms.py 的现有规格生成；未联网核对平台官方最新规则，"
         "不自动上传发布。observed = 生产规格表快照、非官方核对；inferred = 推断，不能当官方规格；"
         "安全区百分比是排版经验值。", ""]
    L += report_lines(block)
    L += ["", "> 机器可读源：work/platform.json（--stage qa 写出）与 work/gates.json 的 platform 块。", ""]
    return "\n".join(L)


def write_artifact(work, block):
    """原子写 work/platform.json（供下游 / 交付包读取）。返回路径。"""
    p = os.path.join(str(work), "platform.json")
    d = os.path.dirname(os.path.abspath(p))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = "%s.%d.tmp" % (p, os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(block, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return p


# ---------------------------------------------------------------- CLI

def _read_json(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def main(argv=None):
    try:
        from stdio_setup import setup_stdio
        setup_stdio()
    except Exception:                                   # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(
        description="平台交付规格检查（G17 同源）：解析平台 → platforms.check_delivery → 报告/检查单")
    ap.add_argument("--film", default="", help="film.json 路径（缺省 cwd/film.json，存在才读）")
    ap.add_argument("--work", default="work", help="work 目录（读 intake.json / timeline.json）")
    ap.add_argument("--platform", default="", help="显式目标平台 id 或别名（最高优先级）")
    ap.add_argument("--width", type=int, default=None, help="交付宽度（缺省取 film.video / 画布）")
    ap.add_argument("--height", type=int, default=None, help="交付高度（缺省取 film.video / 画布）")
    ap.add_argument("--duration", type=float, default=None,
                    help="交付时长秒（缺省取 work/timeline.json 的 total；都没有则不判时长）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="stdout 只输出 JSON")
    ap.add_argument("--out", default="", help="把 Markdown 交付检查单写到这个路径（可选）")
    ap.add_argument("--strict", action="store_true", help="skipped / n/a 也算失败（退出码 1）")
    args = ap.parse_args(argv)

    film_path = args.film or "film.json"
    film = _read_json(film_path) if os.path.isfile(film_path) else None
    intake = load_intake(args.work)
    explicit = args.platform.strip()
    try:
        resolved = resolve_platform(explicit=explicit, film=film, intake=intake)
    except ValueError as exc:
        block = invalid_block(str(exc), raw=explicit, origin=ORIGIN_EXPLICIT)
    else:
        if resolved.get("id") is None:
            block = no_platform_block(resolved)
        else:
            fw, fh = delivery_size_from_film(film) if film else (None, None)
            width = args.width if args.width is not None else fw
            height = args.height if args.height is not None else fh
            if args.width is not None or args.height is not None:
                size_source = "cli"
            elif film is not None:
                size_source = "film"
            else:
                size_source = "unknown"
            if args.duration is not None:
                dur, dur_src = args.duration, "cli"
            else:
                dur = load_timeline_duration(args.work)
                dur_src = "timeline" if dur is not None else "unknown"
            safe, sub, lsize = layout_safe_for(width, height) if width and height else (None, None, None)
            block = check(resolved["id"], resolved=resolved, width=width, height=height,
                          duration_s=dur, duration_source=dur_src, size_source=size_source,
                          layout_safe=safe, layout_sub_band=sub, layout_size=lsize)
    if args.out:
        try:
            out_p = os.path.abspath(args.out)
            out_dir = os.path.dirname(out_p)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            with open(out_p, "w", encoding="utf-8") as fhout:
                fhout.write(render_markdown(block))
        except OSError as exc:
            sys.stderr.write("[platformcheck] 写不出 %s：%s\n" % (args.out, exc))
            return 2
    if args.as_json:
        sys.stdout.write(json.dumps(block, ensure_ascii=False, indent=2) + "\n")
    else:
        print("平台交付规格（%s）：%s" % (GATE_ID, block.get("status")))
        print("  " + str(block.get("detail") or ""))
        for item in block.get("fails") or []:
            print("  [fail] %s: %s" % (item.get("code"), item.get("message")))
        for item in block.get("warns") or []:
            print("  [warn] %s: %s" % (item.get("code"), item.get("message")))
        for tip in block.get("advice") or []:
            print("  [建议] " + tip)
        if args.out:
            print("  检查单：" + os.path.abspath(args.out))
    if block.get("status") == "fail" and block.get("id") is None:
        return 2
    if block.get("status") == "fail":
        return 1
    if args.strict and block.get("status") in ("skipped", "n/a"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
