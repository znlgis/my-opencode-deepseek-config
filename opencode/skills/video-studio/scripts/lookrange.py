# -*- coding: utf-8 -*-
"""lookrange.py — 定向抽帧：把一个秒区间换算成"哪几段、段内第几秒"。

为什么需要它
------------
QA 联系表（qa/sheet.png）是全片等距抽帧，适合"整体扫一眼"；但真实的问题是局部的：
"12–28 秒这段旁白和画面对不上"、"第 3 章开头字幕闪了一下"。全片联系表里这几秒只
摊到一两张缩略图，看不清；而人肉去算"23.4 秒属于第几段、段内第几秒"又容易错位。

这里只做一件小事：给区间和要几张，按 **timeline 的段边界**分配采样点，输出
(段 id, 绝对秒, 段内秒)。段内秒必须交给渲染脚本去定位——每段的起点、lead/hold、
变速都在 timeline 里，不能在这里另算一套时间轴。

两个硬约定（都是"静默失效"的反面）：
  * 越界（负起点 / 终点超过总长）**抛 ValueError**，绝不把区间钳成空表——
    "没抽到帧"看起来像"这段没问题"，那正是最危险的误判；
  * 起点 = 终点也抛错：没有长度的区间抽不出有意义的帧。

CLI::

    python lookrange.py --timeline work/timeline.json --range 12-28 --want 3
    python lookrange.py --timeline work/timeline.json --range 12-28 --want 3 --json
    python lookrange.py --selftest
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile


def _setup_stdio():
    """输出被重定向时切 UTF-8；真终端保持用户编码（与仓库 stdio_setup 同口径）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _scene_span(scene, index):
    """取一段的 (id, start, end) 并做契约校验；缺字段/非数字一律报错，不猜默认值。"""
    if not isinstance(scene, dict):
        raise ValueError("scenes[%d] 不是对象（timeline 契约要求每段是 dict）" % index)
    for key in ("id", "start", "end"):
        if key not in scene:
            raise ValueError("scenes[%d] 缺字段 %r：时间轴契约要求每段有 id/start/end"
                             % (index, key))
    try:
        start = float(scene["start"])
        end = float(scene["end"])
    except (TypeError, ValueError):
        raise ValueError("scenes[%d] 的 start/end 不是数字：%r / %r"
                         % (index, scene["start"], scene["end"])) from None
    if not math.isfinite(start) or not math.isfinite(end):
        raise ValueError("scenes[%d] 的 start/end 不是有限数：%r / %r"
                         % (index, scene["start"], scene["end"]))
    if end < start:
        raise ValueError("scenes[%d] 的 end(%.3fs) 小于 start(%.3fs)：时间轴倒挂了"
                         % (index, end, start))
    return str(scene["id"]), start, end


def _validated(scenes):
    """校验并给出 ([(index, id, start, end)], 总长)；空表直接报错。"""
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("时间轴为空（scenes 是空表/不是 list）：先跑 --stage layout 生成 timeline.json")
    spans = []
    for i, scene in enumerate(scenes):
        sid, start, end = _scene_span(scene, i)
        spans.append((i, sid, start, end))
    total = max(row[3] for row in spans)
    return spans, total


def timeline_total(scenes):
    """时间轴总长（取所有段 end 的最大值）。"""
    _spans, total = _validated(scenes)
    return total


def _allocate(weights, count):
    """最大余数法分配 count 个点：sum 恒等于 count，余数相同时下标靠前者优先。"""
    total_w = float(sum(weights)) or 1.0
    raw = [w / total_w * count for w in weights]
    base = [int(math.floor(x)) for x in raw]
    left = int(count - sum(base))
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - base[i]), i))
    for i in order[:max(0, left)]:
        base[i] += 1
    return base


def plan_range(scenes, start_s, end_s, want=3):
    """把 [start_s, end_s) 区间换算成 want 个采样点。

    返回 [{id, index, abs, rel}]：index 是段在 scenes 里的下标，abs 是绝对秒，rel 是
    段内秒（abs - 该段 start）；点按 abs 升序。

    分配口径：先按每段与区间的**重叠时长**加权（跨多段时长的段多分），want 不少于
    跨过的段数时保证每段至少 1 个点；段内取等分小区间的中点，避免落在段边界上
    （边界帧属于哪一段本身就有歧义）。

    越界、空区间、空时间轴、段缺字段一律 ValueError——不静默钳成空表。
    """
    spans, total = _validated(scenes)
    if not isinstance(want, int) or isinstance(want, bool) or want < 1:
        raise ValueError("want 必须是 >= 1 的整数，收到 %r" % (want,))
    try:
        start = float(start_s)
        end = float(end_s)
    except (TypeError, ValueError):
        raise ValueError("区间端点必须是秒数，收到 %r / %r" % (start_s, end_s)) from None
    if not math.isfinite(start) or not math.isfinite(end):
        raise ValueError("区间端点不是有限数：%r / %r" % (start_s, end_s))
    if start < 0:
        raise ValueError("起点 %.3fs 越界：时间轴从 0s 开始" % start)
    if start >= total:
        raise ValueError("起点 %.3fs 已到（或超过）时间轴末尾 %.3fs" % (start, total))
    if end > total + 1e-6:
        raise ValueError("终点 %.3fs 超出时间轴总长 %.3fs" % (end, total))
    if end <= start:
        raise ValueError("区间 %.3fs–%.3fs 没有长度：起点必须小于终点" % (start, end))

    touched = []
    for i, sid, s, e in spans:
        lo = max(start, s)
        hi = min(end, e)
        if hi > lo:
            touched.append((i, sid, s, lo, hi))
    if not touched:
        raise ValueError("区间 %.3fs–%.3fs 没有落在任何一段里（段与段之间有空洞？）"
                         % (start, end))
    weights = [hi - lo for (_i, _sid, _s, lo, hi) in touched]
    if want >= len(touched):
        counts = [1 + c for c in _allocate(weights, want - len(touched))]
    else:
        counts = _allocate(weights, want)
    points = []
    for (i, sid, s, lo, hi), n in zip(touched, counts):
        if n <= 0:
            continue
        step = (hi - lo) / n
        for k in range(n):
            abs_t = lo + (k + 0.5) * step
            rel = abs_t - s
            if -1e-6 < rel < 0:
                rel = 0.0
            points.append({"id": sid, "index": i, "abs": round(abs_t, 3), "rel": round(rel, 3)})
    points.sort(key=lambda p: (p["abs"], p["index"]))
    if len(points) != want:
        raise ValueError("内部错误：应生成 %d 个采样点，实际 %d 个（静默少帧比报错更糟）"
                         % (want, len(points)))
    return points


def summarize(points):
    """人读文本：每个点一行（段 id / 绝对秒 / 段内秒）。"""
    items = list(points or [])
    if not items:
        return "（没有采样点）"
    lines = ["定向抽帧：%d 个采样点" % len(items)]
    for n, p in enumerate(items, 1):
        lines.append("  %2d. 段 %-12s 绝对 %8.3fs 段内 %8.3fs"
                     % (n, p.get("id", "?"), float(p.get("abs", 0.0)),
                        float(p.get("rel", 0.0))))
    return "\n".join(lines)


def load_timeline(path):
    """读 timeline.json；顶层不是对象或缺 scenes 时报错（空表也算错）。"""
    try:
        with open(str(path), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError("读不了 timeline：%s（%s）" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("timeline 顶层必须是对象，收到 %s" % type(data).__name__)
    scenes = data.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise ValueError("timeline 里没有可用的 scenes（时间轴为空）：%s" % path)
    return data


def parse_range(text):
    """解析 "12-28" / "12.5-28.25" 形式的秒区间。"""
    raw = str(text or "").strip()
    head, sep, tail = raw.partition("-")
    if not sep or not head.strip() or not tail.strip():
        raise ValueError("--range 要写成 起-止（秒），例如 12-28；收到 %r" % (text,))
    try:
        return float(head), float(tail)
    except ValueError:
        raise ValueError("--range 的两端必须是数字：%r；收到 %r" % (raw, text)) from None


def _selftest():
    """内置回归：采样数 / 跨界 / 越界 / 起点=终点 / 缺字段 / 空时间轴，纯标准库、不联网、<3 秒。"""
    total = [0, 0]

    def check(name, ok, detail=""):
        total[0] += 1
        if not ok:
            total[1] += 1
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name, ("  -> " + str(detail)) if detail else ""))

    scenes = [{"id": "s1", "start": 0.0, "end": 10.0},
              {"id": "s2", "start": 10.0, "end": 20.0},
              {"id": "s3", "start": 20.0, "end": 30.0}]

    points = plan_range(scenes, 0.0, 30.0, want=3)
    check("区间内采样数 = want", len(points) == 3 and [p["id"] for p in points] == ["s1", "s2", "s3"],
          "%r" % ([p["id"] for p in points],))
    check("采样点单调递增且在各自段内",
          all(points[k]["abs"] < points[k + 1]["abs"] for k in range(len(points) - 1))
          and all(0.0 <= p["rel"] <= 10.0 for p in points), "%r" % (points,))

    cross = plan_range(scenes, 5.0, 25.0, want=4)
    ids = {p["id"] for p in cross}
    check("跨界区间覆盖多段", len(cross) == 4 and ids == {"s1", "s2", "s3"}
          and all(5.0 <= p["abs"] <= 25.0 for p in cross),
          "ids=%r points=%r" % (ids, cross))

    for bad_start, bad_end, label in ((0.0, 30.5, "终点超总长"), (-1.0, 5.0, "负起点"),
                                      (29.0, 31.0, "跨出末尾")):
        raised = False
        try:
            plan_range(scenes, bad_start, bad_end, want=2)
        except ValueError:
            raised = True
        check("越界抛 ValueError（%s）" % label, raised, "%r-%r" % (bad_start, bad_end))

    raised = False
    try:
        plan_range(scenes, 12.0, 12.0, want=2)
    except ValueError:
        raised = True
    check("起点=终点抛 ValueError", raised, "12-12 应报错")

    raised = False
    try:
        plan_range([{"id": "x", "start": 0.0}], 0.0, 5.0, want=1)
    except ValueError as exc:
        raised = ("end" in str(exc)) or ("缺字段" in str(exc))
    check("timeline 缺字段报错", raised is True, "缺 end 的段应报错")

    raised = False
    try:
        plan_range([], 0.0, 5.0, want=1)
    except ValueError:
        raised = True
    check("时间轴为空报错", raised, "空 scenes 应报错")

    with tempfile.TemporaryDirectory(prefix="lookrange-selftest-") as tmp:
        good = os.path.join(tmp, "timeline.json")
        with open(good, "w", encoding="utf-8") as fh:
            json.dump({"total": 30.0, "scenes": scenes}, fh)
        check("load_timeline 读得回正常 timeline", len(load_timeline(good)["scenes"]) == 3,
              "scenes=3")
        for name, payload in (("empty.json", {"total": 0.0, "scenes": []}),
                              ("nosecenes.json", {"total": 3.0})):
            p = os.path.join(tmp, name)
            with open(p, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            raised = False
            try:
                load_timeline(p)
            except ValueError:
                raised = True
            check("load_timeline 拒绝空/缺 scenes（%s）" % name, raised, "应报 ValueError")
        bad = os.path.join(tmp, "broken.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("{坏 file")
        raised = False
        try:
            load_timeline(bad)
        except ValueError:
            raised = True
        check("load_timeline 坏 JSON 报错", raised, "坏 JSON 应报 ValueError")

    start, end = parse_range("12-28")
    check("parse_range 解析 12-28", (start, end) == (12.0, 28.0), "%r-%r" % (start, end))
    raised = False
    try:
        parse_range("abc")
    except ValueError:
        raised = True
    check("parse_range 拒绝非法串", raised, "abc 应报 ValueError")

    text = summarize(cross)
    check("summarize 每行含段 id / 绝对秒 / 段内秒",
          text.count("\n") == len(cross) and all(p["id"] in text for p in cross)
          and "绝对" in text and "段内" in text, text)

    print("  %d 条用例：PASS %d / FAIL %d" % (total[0], total[0] - total[1], total[1]))
    return 0 if total[1] == 0 else 1


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(description="定向抽帧：把秒区间换算成（段 id / 绝对秒 / 段内秒）")
    ap.add_argument("--timeline", default="", metavar="PATH", help="work/timeline.json 路径")
    ap.add_argument("--range", dest="span", default="", metavar="S-E", help="秒区间，例如 12-28")
    ap.add_argument("--want", type=int, default=3, help="采样点数（缺省 3）")
    ap.add_argument("--json", action="store_true", help="stdout 只输出 JSON（机读）")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例（纯标准库、不联网、<3 秒）")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.timeline or not a.span:
        ap.error("要么 --selftest，要么同时给 --timeline 与 --range")
    try:
        timeline = load_timeline(a.timeline)
        start, end = parse_range(a.span)
        points = plan_range(timeline["scenes"], start, end, want=a.want)
        total = timeline_total(timeline["scenes"])
    except ValueError as exc:
        print("[lookrange] %s" % exc, file=sys.stderr)
        return 2
    if a.json:
        payload = {"timeline": a.timeline, "range": [start, end], "want": a.want,
                   "total": total, "points": points}
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    else:
        print("timeline: %s（总长 %.3fs）" % (a.timeline, total))
        print(summarize(points))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
