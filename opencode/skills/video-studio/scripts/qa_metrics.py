# -*- coding: utf-8 -*-
"""qa_metrics.py — 成片质量确定性阈值（montagex 12 项里本项目缺的 5 组判决）。

为什么单独一个模块
------------------
qa_frames.py 已经把"逐帧解码 + 找闪烁/空窗/同步偏差"做完了，但它给的是**现象**：
"N 处单帧闪烁""1 段 1.5 s 空窗"。它不回答"8 分钟片里 37 次闪烁算不算多"——
阈值判决和现象扫描是两件事。montagex 的 12 项确定性阈值里，缺的恰好都是
"占比 / 上限 / 区间"型的**判决**：黑帧占比、白帧占比、闪烁频次、冻结时长、
跳变次数、ASL 区间、锐度下限。

拆开的好处：本模块的输入是**已经量好的序列**（yavg / diff / cuts / sobel），
不是 mp4。所以 selftest 能在 0.1 s 内纯标准库跑完，不需要 ffmpeg / numpy /
真视频；qa_frames.py 只管"从 mp4 量出这些序列"。阈值要调时不必重跑解码。

三档语义（pass / fail / skip）——"没执行"绝不能算通过
----------------------------------------------------
数据缺失时一律返回 None，**不返回 0 / 0.0 / True**：
  · black_frame_ratio([]) 是 None，不是 0.0 —— 0.0 会被下游读成"没有黑帧，通过"；
  · evaluate() 里缺 yavg / fps 的项记 level="skip"，且只要有任何 skip，
    顶层 ok 就是 None 而不是 True —— "7 项里查了 6 项"不等于通过。
  · 单指标函数因"数据不足"返回 None（flicker 要 ≥3 帧、jump_cut 要 ≥2 帧、ASL 间隔
    全为 0）时同样记 skip：那是没判，不是不合格。以前写 "pass" if ok else "fail"，
    2 帧片会假报"闪烁失败"；1 帧片在 n <= 0 处直接 TypeError（实测）。
CLI 退出码同步三档：0 全过 / 1 有 fail / 2 没数据没查（2 不是 0，别当通过）。

阈值来源
--------
dsh-montagex 的确定性阈值 + 本仓库 references/frame-qa.md 的实测经验。
每个常量下面都写了"为什么是这个数"，调阈值前先看注释，再跑 --selftest。

用法
----
    python qa_metrics.py --json work/qa/metrics.json
    python qa_metrics.py --json work/qa/metrics.json --fps 30
    python qa_metrics.py --selftest

--json 指向的 report 是**已量好**的序列（由 qa_frames 或别的采集脚本落盘）：
    {"yavg": [每帧平均亮度...], "fps": 30, "cuts": [切点秒...], "sobel": [每帧边缘能量...]}
缺哪个键，就只把依赖它的项记 skip，不会拿 0 顶替。

退出码
------
    0  全部 PASS
    1  有 FAIL
    2  没有可判定的数据（全 SKIP）/ 文件读不了 / JSON 非法 —— 都不等于通过
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time

# ---------------------------------------------------------------- 阈值
# 黑/白帧判定用的 Y'（0..255）区间端点。16/240 是 montagex 的口径：
# 低于 16 已经接近全黑（能看到 16 级灰在多数屏幕上就是"黑"），高于 240 接近全白。
BLACK_YAVG_MAX = 16.0
WHITE_YAVG_MIN = 240.0
# 黑/白帧**占比**上限。为什么是 2%：片头片尾的刻意黑场通常 < 1 s（30 fps 下 30 帧，
# 8 分钟片约 0.6%），超过 2% 说明出现了计划外的空窗，而不是设计好的淡入淡出。
BW_RATIO_MAX = 0.02
# 亮度跳变得够多少级才可能被感知为"闪"。4 级灰是 16 级色带里肉眼可见的最小台阶。
FLICKER_STEP = 4.0
# 闪烁次数上限：max(3, 时长秒 × 2)。至少 3 次是给短片留的余地——2 秒的片子也会
# 有 1~2 次正常亮度波动，一刀切 0 会天天误报；跟时长走是因为长片本来就更容易出现。
FLICKER_MIN_LIMIT = 3
FLICKER_PER_SEC = 2.0
# 冻结：相邻帧亮度差 |Δ| <= 0.5 级灰算"没变化"（编码噪声在暗场也能到 ±0.5）。
FREEZE_TOL = 0.5
# 冻结时长上限 1.0 s：1 秒不动观众会察觉卡帧，超过就是事故；0.5 s 以内是正常的
# 停顿/定格，不该报。
FREEZE_MAX_S = 1.0
# 跳变：非切点相邻 Δ > max(2 × 全片中位差, 20)。乘 2 给缓动/推拉留余地；
# 绝对下限 20 是因为暗场里中位差可能只有 2~3，×2 后会把编码噪声判成跳变。
JUMP_FACTOR = 2.0
JUMP_FLOOR = 20.0
# ASL（平均镜头长度）区间：中文口播片常见 2~8 s/镜头。短于 2 s 像快剪混剪，
# 长于 8 s 像"一个镜头挂到底"。两个端点都可由评估方覆盖。
ASL_LO_DEFAULT = 2.0
ASL_HI_DEFAULT = 8.0
# Sobel 边缘能量下限 15.0：这是 160x90 采样下"画面不是一片糊"的经验线，
# 对应 qa_frames 里锐度告警的同一量级。
SHARPNESS_MIN = 15.0

# evaluate 必须固定产出的 code 清单（缺一条都算"少查了一项"）。
ITEM_CODES = ("black_frame_ratio", "white_frame_ratio", "flicker",
              "freeze", "jump_cut", "asl", "sharpness")


# ---------------------------------------------------------------- 小工具
def _floats(seq):
    """把任意可迭代对象转成"有限 float 列表"，NaN/±inf/非数跳过。

    为什么跳过 NaN 而不是保留：NaN 与任何数比较都是 False，保留它会让占比、
    中位数、上限比较全部静默变成 0 命中——看起来全过，实际一项没判。
    """
    out = []
    if seq is None:
        return out
    try:
        it = iter(seq)
    except TypeError:
        return out
    for v in it:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def _median(vals):
    """中位数（空序列返回 0.0）。用中位数而不是均值：单帧闪白会把均值拉高，
    中位数才代表"这部片平时有多清晰/多稳"。"""
    if not vals:
        return 0.0
    s = sorted(vals)
    n = len(s)
    m = n // 2
    if n % 2:
        return s[m]
    return (s[m - 1] + s[m]) / 2.0


def _fps(fps):
    """fps 转成正的有限 float；非正 / 非数 / None → None（= 没数据，不是 0）。"""
    try:
        v = float(fps)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    return v


def diff_seq_from_yavg(yavg):
    """YAVG 序列 -> 逐帧带符号亮度差（长度 = 帧数 - 1）。

    report 里没给 diff 时用它降级：帧级均值差能抓到"整段卡帧"，虽然抓不到
    局部块的运动（那是 qa_frames 的块级差分管的），作为冻结判据够用。
    """
    vals = _floats(yavg)
    return [vals[i] - vals[i - 1] for i in range(1, len(vals))]


def _cut_frames(cuts, fps):
    """切点秒 -> 帧索引集合（含 ±1 帧），用于把"硬切产生的巨大 Δ"排除出跳变统计。"""
    out = set()
    for c in _floats(cuts):
        idx = int(round(c * fps))
        for k in (idx - 1, idx, idx + 1):
            if k >= 0:
                out.add(k)
    return out


def _sobel_value(sobel):
    """Sobel 边缘能量的代表值：单值原样，序列取中位数（抗单帧闪白）。空/非数 → None。"""
    if isinstance(sobel, bool):          # bool 是 int 子类，先排掉，别把 True 当 1.0
        return None
    if isinstance(sobel, (int, float)):
        v = float(sobel)
        return v if math.isfinite(v) else None
    vals = _floats(sobel)
    return _median(vals) if vals else None


# ---------------------------------------------------------------- 单指标
def black_frame_ratio(frames_yavg, thresh=BLACK_YAVG_MAX):
    """黑帧（YAVG <= thresh）占全片的比例，0.0~1.0。

    空序列返回 None 而不是 0.0：0.0 会被下游读成"没有黑帧，通过"，
    而"一帧都没量到"恰恰是没查。
    """
    vals = _floats(frames_yavg)
    if not vals:
        return None
    n = sum(1 for v in vals if v <= thresh)
    return float(n) / len(vals)


def white_frame_ratio(frames_yavg, thresh=WHITE_YAVG_MIN):
    """白帧（YAVG >= thresh）占比：白闪、过曝空窗、漏了遮罩的纯白底图。

    与黑帧分开算：白闪往往只有 1~2 帧（占比远低于 2%），但人眼刺眼程度
    比黑帧高得多，所以它有自己的阈值口径，不能混进黑帧统计。
    """
    vals = _floats(frames_yavg)
    if not vals:
        return None
    n = sum(1 for v in vals if v >= thresh)
    return float(n) / len(vals)


def flicker_score(yavg, fps):
    """闪烁频次：相邻亮度差 |Δ| >= 4 且**符号交替**记一次闪烁。

    为什么必须符号交替：正常运动的 Δ 同号连成一片（一直变亮/一直变暗，
    或缓动曲线单调），只有 A→B→A 这种来回才会让人眼感到"闪"。只看 |Δ|
    会把每个推镜都算成闪烁。
    上限跟时长走：max(3, 时长秒 × 2)。返回 dict(events, limit, ok,
    duration_s)；帧数 < 3 或 fps 缺失时 ok=None（没数据 ≠ 通过）。
    """
    vals = _floats(yavg)
    rate = _fps(fps)
    if len(vals) < 3 or rate is None:
        return {"events": 0, "limit": FLICKER_MIN_LIMIT, "ok": None, "duration_s": None}
    events = 0
    prev_sign = 0
    for i in range(1, len(vals)):
        d = vals[i] - vals[i - 1]
        if abs(d) < FLICKER_STEP:
            continue                     # 小于一个可见台阶：不参与交替，也不打断已有符号
        sign = 1 if d > 0 else -1
        if prev_sign and sign != prev_sign:
            events += 1
        prev_sign = sign
    duration = len(vals) / rate
    limit = max(FLICKER_MIN_LIMIT, int(round(duration * FLICKER_PER_SEC)))
    return {"events": events, "limit": limit, "ok": events <= limit, "duration_s": duration}


def freeze_seconds(diff_seq, fps, tol=FREEZE_TOL):
    """最长连续"零变化"时长（秒）：|Δ| <= tol 的帧连成一段，取最长段长度。

    为什么取"最长连续段"而不是"累计时长"：8 分钟片里任何静止画面（标题、
    定格微笑）累计起来必然超过 1 s，用累计会全线误报。要抓的是"一次卡了
    1.5 s 没动"这种事故，所以看最长的那一段。
    diff_seq 为空或 fps 缺失返回 None（没数据 ≠ 0 s 通过）。
    """
    vals = _floats(diff_seq)
    rate = _fps(fps)
    if not vals or rate is None:
        return None
    best = 0
    cur = 0
    for d in vals:
        if abs(d) <= tol:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best / rate


def jump_cut(yavg, cuts, fps):
    """非切点处相邻帧的异常大跳变个数。

    Δ > max(2 × 全片中位差, 20)：中位差是"这部片自己的正常波动"，×2 给缓动
    和推拉留余地；20 级灰的绝对下限挡住暗场里把编码噪声判成跳变。
    切点 ±1 帧的邻接对不算——硬切本来就会产生巨大 Δ，那是剪辑语法不是缺陷。
    返回 int；yavg 帧数 < 2 或 fps 缺失返回 None。
    """
    vals = _floats(yavg)
    rate = _fps(fps)
    if len(vals) < 2 or rate is None:
        return None
    deltas = [abs(vals[i] - vals[i - 1]) for i in range(1, len(vals))]
    bar = max(JUMP_FACTOR * _median(deltas), JUMP_FLOOR)
    skip = _cut_frames(cuts, rate)
    n = 0
    for i, d in enumerate(deltas):
        # deltas[i] 是第 i 帧 -> 第 i+1 帧；两端任一帧是切点就豁免
        if i in skip or (i + 1) in skip:
            continue
        if d > bar:
            n += 1
    return n


def asl_seconds(cuts):
    """平均镜头长度（ASL，秒）= 相邻切点间隔的均值。

    切点少于 2 个返回 None：一个切点都没有的片子，"平均镜头长度"就是全片
    时长，需要 duration 才能算，而本函数的输入契约里没有 duration——
    与其拿 0 顶替，不如明确说"算不出"。
    """
    cs = sorted(_floats(cuts))
    if len(cs) < 2:
        return None
    gaps = []
    for i in range(1, len(cs)):
        g = cs[i] - cs[i - 1]
        if g > 0:
            gaps.append(g)
    if not gaps:
        return None
    return sum(gaps) / len(gaps)


def asl_ok(asl, lo=ASL_LO_DEFAULT, hi=ASL_HI_DEFAULT):
    """ASL 是否落在 [lo, hi] 区间内。asl 为 None（没数据）返回 None。

    返回 None 而不是 False：False 是"判了、不合格"，None 是"没判"。
    三档混用会让"缺数据"在报告里长得跟"不合格"一样，排查时白查半天。
    """
    if asl is None:
        return None
    try:
        a = float(asl)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(a):
        return None
    return lo <= a <= hi


def sharpness_ok(sobel_energy, thresh=SHARPNESS_MIN):
    """Sobel 边缘能量是否不低于下限 thresh（默认 15.0）。

    sobel_energy 可以是每帧能量序列（取中位数）或单个 float。
    空 / None / NaN 返回 None（没数据），不返回 False。
    """
    v = _sobel_value(sobel_energy)
    if v is None:
        return None
    return v >= thresh


# ---------------------------------------------------------------- 汇总判定
def _level_of(ok):
    """三档判决 -> item.level：None 一律 skip（没数据既不是不合格，也不是通过）。

    为什么单独一个函数：比较/分支前必须先判 None。以前 flicker 用
    「"pass" if sc["ok"] else "fail"」，ok=None 落进 else 变成假 fail；jump_cut 把
    None 直接拿去比较 n <= 0 则抛 TypeError（1 帧片）。这种"缺数据 -> 假失败/崩溃"
    比漏判更伤：报告指着一个不存在的缺陷让人重渲。
    """
    if ok is None:
        return "skip"
    return "pass" if ok else "fail"


def evaluate(report, fps=None):
    """把一份量好的 report 判成 pass / fail / skip 清单。

    report（缺键 = 没量，不是 0）:
        {"yavg": [...], "fps": 30, "cuts": [...], "sobel": [...], "diff": [...]}
    diff 可选；缺省从 yavg 相邻差推出（见 diff_seq_from_yavg）。
    fps 参数（CLI --fps）优先于 report 里的 fps。

    返回 {"ok": True|False|None, "items": [{code, level, value, limit, message}],
          "counts": {"pass": n, "fail": n, "skip": n}}
    ok 三档：False = 有 fail；True = 全部 pass；None = 有 skip（没查全，不等于通过）。
    每一条都带稳定 code（见 ITEM_CODES）与实测 value，机读/人读都能定位。
    """
    rep = report if isinstance(report, dict) else {}
    yavg = _floats(rep.get("yavg"))
    cuts = _floats(rep.get("cuts"))
    sobel = rep.get("sobel")
    rate = _fps(fps if fps is not None else rep.get("fps"))
    items = []

    def add(code, level, value, limit, message):
        items.append({"code": code, "level": level, "value": value,
                      "limit": limit, "message": message})

    # ① 黑帧占比
    if yavg:
        r = black_frame_ratio(yavg)
        add("black_frame_ratio", "pass" if r <= BW_RATIO_MAX else "fail",
            round(r, 4), BW_RATIO_MAX,
            "黑帧（YAVG<=%.0f）占 %.2f%%，上限 %.1f%%"
            % (BLACK_YAVG_MAX, r * 100, BW_RATIO_MAX * 100))
    else:
        add("black_frame_ratio", "skip", None, BW_RATIO_MAX, "没数据（缺 yavg），没查")

    # ② 白帧占比
    if yavg:
        r = white_frame_ratio(yavg)
        add("white_frame_ratio", "pass" if r <= BW_RATIO_MAX else "fail",
            round(r, 4), BW_RATIO_MAX,
            "白帧（YAVG>=%.0f）占 %.2f%%，上限 %.1f%%"
            % (WHITE_YAVG_MIN, r * 100, BW_RATIO_MAX * 100))
    else:
        add("white_frame_ratio", "skip", None, BW_RATIO_MAX, "没数据（缺 yavg），没查")

    # ③ 闪烁频次（需要 yavg + fps：上限是按时长算的）
    if not yavg:
        add("flicker", "skip", None, None, "没数据（缺 yavg），没查")
    elif rate is None:
        add("flicker", "skip", None, None, "没数据（缺 fps，算不出时长上限），没查")
    else:
        sc = flicker_score(yavg, rate)
        level = _level_of(sc["ok"])
        if level == "skip":
            # 不到 3 帧：符号交替至少要两个差才可能翻转，判不了（以前记成 fail）。
            add("flicker", "skip", None, sc["limit"],
                "没数据（只有 %d 帧，闪烁至少要 3 帧才能判），没查" % len(yavg))
        else:
            add("flicker", level, sc["events"], sc["limit"],
                "亮度符号交替 %d 次（上限 %d，时长 %.1fs）"
                % (sc["events"], sc["limit"], sc["duration_s"] or 0.0))

    # ④ 冻结（diff 优先；没有就从 yavg 推）
    diff = _floats(rep.get("diff"))
    if not diff:
        diff = diff_seq_from_yavg(yavg)
    if not diff:
        add("freeze", "skip", None, FREEZE_MAX_S,
            "没数据（缺 diff，且 yavg 不足两帧），没查")
    elif rate is None:
        add("freeze", "skip", None, FREEZE_MAX_S, "没数据（缺 fps），没查")
    else:
        fs = freeze_seconds(diff, rate)
        level = _level_of(None if fs is None else fs <= FREEZE_MAX_S)
        if level == "skip":
            add("freeze", "skip", None, FREEZE_MAX_S,
                "没数据（算不出连续冻结时长），没查")
        else:
            add("freeze", level, round(fs, 3), FREEZE_MAX_S,
                "最长连续冻结 %.2fs（上限 %.1fs，tol=%.1f 级灰度）"
                % (fs, FREEZE_MAX_S, FREEZE_TOL))

    # ⑤ 跳变（非切点）
    if not yavg:
        add("jump_cut", "skip", None, 0, "没数据（缺 yavg），没查")
    elif rate is None:
        add("jump_cut", "skip", None, 0, "没数据（缺 fps），没查")
    else:
        n = jump_cut(yavg, cuts, rate)
        if n is None:
            # 1 帧片：相邻差至少要 2 帧才有一个对，判不了（以前这里 TypeError）。
            add("jump_cut", "skip", None, 0,
                "没数据（只有 %d 帧，跳变至少要 2 帧才能判），没查" % len(yavg))
        else:
            add("jump_cut", _level_of(n <= 0), n, 0,
                "非切点异常跳变 %d 处（上限 0，阈值 max(2×中位差, %.0f) 级灰度）"
                % (n, JUMP_FLOOR))

    # ⑥ ASL 区间
    if len(cuts) >= 2:
        asl = asl_seconds(cuts)
        level = _level_of(asl_ok(asl, ASL_LO_DEFAULT, ASL_HI_DEFAULT))
        if level == "skip":
            # 切点之间有 0 间隔（重复切点）：算不出 ASL，记没查而不是判失败。
            add("asl", "skip", None, [ASL_LO_DEFAULT, ASL_HI_DEFAULT],
                "没数据（切点间隔全为 0，算不出 ASL），没查")
        else:
            add("asl", level, round(asl, 3), [ASL_LO_DEFAULT, ASL_HI_DEFAULT],
                "平均镜头长度 %.2fs（区间 %.1f~%.1fs）"
                % (asl, ASL_LO_DEFAULT, ASL_HI_DEFAULT))
    else:
        add("asl", "skip", None, [ASL_LO_DEFAULT, ASL_HI_DEFAULT],
            "没数据（切点 %d 个，少于 2 个算不出 ASL），没查" % len(cuts))

    # ⑦ 锐度
    sv = _sobel_value(sobel)
    if sv is None:
        add("sharpness", "skip", None, SHARPNESS_MIN, "没数据（缺 sobel），没查")
    else:
        add("sharpness", "pass" if sv >= SHARPNESS_MIN else "fail", round(sv, 2),
            SHARPNESS_MIN, "Sobel 边缘能量 %.1f（下限 %.1f）" % (sv, SHARPNESS_MIN))

    levels = [it["level"] for it in items]
    if "fail" in levels:
        ok = False
    elif levels and all(lev == "pass" for lev in levels):
        ok = True
    else:
        ok = None
    counts = {"pass": levels.count("pass"), "fail": levels.count("fail"),
              "skip": levels.count("skip")}
    return {"ok": ok, "items": items, "counts": counts}


# ---------------------------------------------------------------- CLI
def _setup_stdio():
    """非 tty（管道/日志）时切 UTF-8；交互终端保持系统编码。与 precheck.py 同口径。"""
    for s in (sys.stdout, sys.stderr):
        try:
            if s is None or s.isatty():
                continue
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _fmt(v):
    """人读的字段格式：None -> '-'，float 保留 3 位，区间用 '~' 连接。"""
    if v is None:
        return "-"
    if isinstance(v, (list, tuple)):
        return "~".join(_fmt(x) for x in v)
    if isinstance(v, float):
        return "%.3f" % v
    return str(v)


def _print_items(res):
    tag = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}
    for it in res["items"]:
        print("[%s] %-18s value=%s limit=%s  %s" % (
            tag[it["level"]], it["code"], _fmt(it["value"]), _fmt(it["limit"]), it["message"]))


def main(argv=None):
    _setup_stdio()                     # 必须在 argparse 之前：--help 中文也要能打印
    ap = argparse.ArgumentParser(
        prog="qa_metrics.py",
        description="成片质量确定性阈值：黑/白帧占比、闪烁频次、冻结、跳变、ASL 区间、锐度")
    ap.add_argument("--json", dest="json_path", default="",
                    help="已量好的 report JSON 路径（yavg/fps/cuts/sobel）")
    ap.add_argument("--fps", type=float, default=None,
                    help="覆盖 report 里的 fps（采集时没记 fps 时用）")
    ap.add_argument("--selftest", action="store_true",
                    help="跑内置自检（纯标准库、不联网、<3 s）")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.json_path:
        ap.error("需要 --json <report.json>（或用 --selftest）")
    try:
        with open(a.json_path, "r", encoding="utf-8") as fp:
            rep = json.load(fp)
    except (OSError, ValueError) as e:
        print("[FAIL] 读不了 report：%s" % e, file=sys.stderr)
        return 2                                  # 没读到 = 没查，不是通过
    res = evaluate(rep, fps=a.fps)
    _print_items(res)
    c = res["counts"]
    print("== 汇总：PASS %d / FAIL %d / SKIP %d" % (c["pass"], c["fail"], c["skip"]))
    if res["ok"] is False:
        print("== 结论：FAIL（%d 项不合格）" % c["fail"])
        return 1
    if res["ok"] is True:
        print("== 结论：PASS（%d 项全过）" % c["pass"])
        return 0
    print("== 结论：没查（有 %d 项缺数据，不算通过）" % c["skip"])
    return 2


# ---------------------------------------------------------------- 自检
def _selftest():
    """内置用例：纯标准库、不联网、<3 s。每条形如「PASS 用例名」。

    覆盖三类：① 每项阈值在边界两侧各一例；② 三档语义（缺数据必须 skip/None，
    不能变 pass/0）；③ 空输入不崩。
    """
    tests = []

    def case(name, fn):
        tests.append((name, fn))

    def _item(res, code):
        """按 code 取一条 item；缺了直接断言失败（防"少判一项也全过"）。"""
        for it in res.get("items") or ():
            if it.get("code") == code:
                return it
        raise AssertionError("缺 %s 这一项：%r" % (code, res))

    # ---- 黑/白帧 ----
    def t_black_over():
        y = [10.0] * 3 + [60.0] * 97            # 3% 黑帧 > 2%
        res = evaluate({"yavg": y, "fps": 30, "cuts": [0.0, 3.0, 6.0], "sobel": [40.0]})
        it = _item(res, "black_frame_ratio")
        assert it["level"] == "fail", it
        assert abs(it["value"] - 0.03) < 1e-9, it

    def t_black_ok():
        y = [10.0] * 1 + [60.0] * 99            # 1% 黑帧
        res = evaluate({"yavg": y, "fps": 30, "cuts": [0.0, 3.0, 6.0], "sobel": [40.0]})
        it = _item(res, "black_frame_ratio")
        assert it["level"] == "pass", it
        assert abs(it["value"] - 0.01) < 1e-9, it

    def t_white_over():
        y = [250.0] * 3 + [60.0] * 97           # 3% 白帧
        res = evaluate({"yavg": y, "fps": 30, "cuts": [0.0, 3.0, 6.0], "sobel": [40.0]})
        it = _item(res, "white_frame_ratio")
        assert it["level"] == "fail", it
        assert abs(it["value"] - 0.03) < 1e-9, it

    # ---- 闪烁：符号交替才计数 ----
    def t_flicker_alternating():
        y = [100.0 + (4.0 if i % 2 else 0.0) for i in range(61)]
        sc = flicker_score(y, 30)               # 60 个差，59 次符号交替
        assert sc["events"] == 59, sc
        res = evaluate({"yavg": y, "fps": 30, "cuts": [0.0, 1.0, 2.0]})
        it = _item(res, "flicker")
        assert it["level"] == "fail" and it["value"] == 59, it

    def t_flicker_not_alternating():
        y = [50.0 + 4.0 * i for i in range(61)]  # 一直变亮，同号
        sc = flicker_score(y, 30)
        assert sc["events"] == 0, sc
        assert sc["ok"] is True, sc

    # ---- 冻结 ----
    def t_freeze_1p5s_fail():
        y = [40.0] * 46                         # 45 个差全 0 -> 1.5 s
        assert abs(freeze_seconds([0.0] * 45, 30) - 1.5) < 1e-9
        res = evaluate({"yavg": y, "fps": 30, "cuts": []})
        it = _item(res, "freeze")
        assert it["level"] == "fail", it
        assert abs(it["value"] - 1.5) < 1e-9, it

    def t_freeze_0p5s_ok():
        y = [40.0] * 16                         # 15 / 30 = 0.5 s
        res = evaluate({"yavg": y, "fps": 30, "cuts": []})
        it = _item(res, "freeze")
        assert it["level"] == "pass", it
        assert abs(it["value"] - 0.5) < 1e-9, it

    # ---- 跳变 ----
    def t_jump_detected():
        y = [100.0] * 30 + [150.0] * 30         # 第 30->31 帧跳 50 级
        n = jump_cut(y, [], 30)
        assert n == 1, n

    def t_jump_cut_exempt():
        y = [100.0] * 30 + [150.0] * 30
        n = jump_cut(y, [1.0], 30)              # 同一处跳变，但它是切点
        assert n == 0, n

    # ---- ASL ----
    def t_asl_out_of_range():
        cuts = [i * 0.2 for i in range(20)]     # ASL = 0.2 s < 2.0
        res = evaluate({"yavg": [100.0 + i for i in range(60)], "fps": 30,
                        "cuts": cuts, "sobel": [40.0]})
        it = _item(res, "asl")
        assert it["level"] == "fail", it
        assert abs(it["value"] - 0.2) < 1e-9, it
        assert asl_ok(0.2, 2.0, 8.0) is False

    def t_asl_in_range():
        assert abs(asl_seconds([0.0, 3.0, 6.0, 9.0]) - 3.0) < 1e-9
        assert asl_ok(3.0, 2.0, 8.0) is True
        assert asl_ok(None, 2.0, 8.0) is None   # 没数据不是 False

    # ---- 锐度 ----
    def t_sharpness_low():
        assert sharpness_ok([10.0, 11.0, 9.0]) is False
        res = evaluate({"yavg": [100.0 + i for i in range(60)], "fps": 30,
                        "cuts": [0.0, 3.0, 6.0], "sobel": [10.0, 11.0, 9.0]})
        assert _item(res, "sharpness")["level"] == "fail"

    def t_sharpness_ok():
        assert sharpness_ok([40.0, 42.0, 38.0]) is True
        assert sharpness_ok(None) is None       # 没数据不是 False

    # ---- 正常片全过 ----
    def t_normal_film_all_pass():
        y = [100.0 + i for i in range(90)]      # 单调 +1，无黑白、无交替、不冻结
        res = evaluate({"yavg": y, "fps": 30, "cuts": [0.0, 3.0, 6.0],
                        "sobel": [40.0, 41.0, 39.0]})
        assert res["ok"] is True, res
        assert all(it["level"] == "pass" for it in res["items"]), res
        assert [it["code"] for it in res["items"]] == list(ITEM_CODES), res["items"]

    # ---- 三档语义：空输入不崩，明确报"没查" ----
    def t_empty_report_is_none():
        res = evaluate({})
        assert res["ok"] is None, res
        assert res["items"] and all(it["level"] == "skip" for it in res["items"]), res
        assert any("没数据" in it["message"] or "没查" in it["message"]
                   for it in res["items"]), res

    def t_empty_series_is_none():
        assert black_frame_ratio([]) is None
        assert white_frame_ratio([]) is None
        assert freeze_seconds([], 30) is None
        assert jump_cut([], [], 30) is None
        assert asl_seconds([]) is None
        assert evaluate(None)["ok"] is None

    def t_missing_fps_is_skip():
        res = evaluate({"yavg": [100.0 + i for i in range(60)]})
        assert _item(res, "flicker")["level"] == "skip", res
        assert _item(res, "freeze")["level"] == "skip", res
        assert _item(res, "jump_cut")["level"] == "skip", res
        assert _item(res, "black_frame_ratio")["level"] == "pass", res
        assert res["ok"] is None, res          # 有 skip 就不是通过

    case("黑帧占比超 2% 判 fail", t_black_over)
    case("黑帧占比 1% 判 pass", t_black_ok)
    case("白帧占比超 2% 判 fail", t_white_over)
    case("闪烁：符号交替计数 59 次并判 fail", t_flicker_alternating)
    case("闪烁：同号变化不计", t_flicker_not_alternating)
    case("冻结 1.5s 判 fail", t_freeze_1p5s_fail)
    case("冻结 0.5s 判 pass", t_freeze_0p5s_ok)
    case("跳变：非切点大跳检出", t_jump_detected)
    case("跳变：切点处的巨大 Δ 豁免", t_jump_cut_exempt)
    case("ASL 区间外判 fail", t_asl_out_of_range)
    case("ASL 区间内判 pass / None 不算 False", t_asl_in_range)
    case("锐度不足判 fail", t_sharpness_low)
    case("锐度达标判 pass / None 不算 False", t_sharpness_ok)
    case("正常片 7 项全 pass 且 code 齐全", t_normal_film_all_pass)
    # ---- 数据不足：None 必须 skip，不许假 fail / 不许崩 ----
    def t_two_frames_no_false_fail():
        # V4 实测：2 帧时 flicker_score 返回 ok=None，过去被写成 fail（假失败）。
        res = evaluate({"yavg": [50.0, 55.0], "fps": 30})
        assert _item(res, "flicker")["level"] == "skip", _item(res, "flicker")
        assert _item(res, "jump_cut")["level"] == "pass", _item(res, "jump_cut")
        assert res["ok"] is None, res          # 有 skip 就不是通过

    def t_one_frame_no_crash():
        # V4 实测：1 帧时 jump_cut 返回 None，过去 n <= 0 直接 TypeError。
        res = evaluate({"yavg": [50.0], "fps": 30})
        assert _item(res, "jump_cut")["level"] == "skip", _item(res, "jump_cut")
        assert _item(res, "flicker")["level"] == "skip", _item(res, "flicker")
        assert res["ok"] is None, res

    case("2 帧：闪烁记 skip 而不是假 fail", t_two_frames_no_false_fail)
    case("1 帧：跳变记 skip 且不崩 TypeError", t_one_frame_no_crash)
    case("空 report 不崩且明确报没查", t_empty_report_is_none)
    case("空序列返回 None（不是 0.0）", t_empty_series_is_none)
    case("缺 fps 时相关项 skip、ok=None", t_missing_fps_is_skip)

    t0 = time.perf_counter()
    npass = 0
    for name, fn in tests:
        try:
            fn()
        except AssertionError as e:
            print("  FAIL %s -> %s" % (name, e))
        except Exception as e:                              # noqa: BLE001
            print("  FAIL %s -> %s: %s" % (name, type(e).__name__, e))
        else:
            npass += 1
            print("  PASS %s" % name)
    elapsed = time.perf_counter() - t0
    total = len(tests)
    print("== 结果：%d/%d PASS，耗时 %.2f s" % (npass, total, elapsed))
    if npass != total:
        print("   [FAIL] 有 %d 项未通过" % (total - npass))
        return 1
    print("   [PASS] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
