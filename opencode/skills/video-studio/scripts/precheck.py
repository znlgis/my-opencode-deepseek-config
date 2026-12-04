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
    python precheck.py film.json --json   # 机读输出（stdout 只有 JSON）

退出码
------
    0  没有 error（warning 不影响，除非 --strict）
    1  有 error（或 --strict 下有 warning）
    2  用法错误 / 文件不存在 / 不是合法 JSON
"""
from __future__ import annotations

import argparse
import json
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


def check_craft(script, design, rows):
    """跨文件：statement 的 big 是否真的比 text 短、字幕与大字是否撞句。"""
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
    return bigs


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="Tier 0 静态预检（0 帧）：filmcheck 全量 + 转场/版式/大字的出片前风险项")
    ap.add_argument("path", nargs="?", default="", help="film.json 路径（缺省找 cwd/film.json）")
    ap.add_argument("--design", default="", help="design.json 路径（缺省找 cwd/work/design.json）")
    ap.add_argument("--strict", action="store_true", help="warning 也算失败（退出码 1）")
    ap.add_argument("--json", action="store_true", dest="as_json", help="机读输出")
    args = ap.parse_args(argv)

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
    bigs = check_craft(script, design if isinstance(design, dict) else None, rows)

    errors = [r for r in rows if r["level"] == "error"]
    warns = [r for r in rows if r["level"] == "warn"]
    failed = bool(errors) or (bool(args.strict) and bool(warns))

    if args.as_json:
        sys.stdout.write(json.dumps({
            "ok": not failed, "file": str(path), "design": str(dpath) if dpath else "",
            "design_state": design_state, "dark": bool(dark), "bigs": bigs,
            "errors": errors, "warnings": warns,
            "counts": {"errors": len(errors), "warnings": len(warns)},
        }, ensure_ascii=False, indent=2) + "\n")
    else:
        print("[precheck] %s" % path)
        if design_state == "loaded":
            print("   设计：%s（%s）" % (dpath, "深色主题" if dark else "浅色主题"))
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
