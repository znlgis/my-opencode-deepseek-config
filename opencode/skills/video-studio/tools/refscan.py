#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""refscan.py — 参考片逆向：把别人的片子拆成「手法 / 怎么做的 / 要不要抄」。

为什么需要它：想让新片子像某个参考片，最容易走的两条歪路是
  ① 凭记忆描述风格（记错，也描述不出量化差异）；
  ② 直接截图当模板（抄的是画面，学不到节奏与镜头长度）。
这个工具只做**可量化**的部分：切点在哪、每个镜头多长、动得多凶、亮暗与饱和多少，
然后生成一张三列空白表逼你把「手法 | 参考片实现 | 取舍」写清楚。取舍一栏是重点——
抄不动的（拍摄成本、版权素材、真人表演）必须明说放弃，而不是假装设计成那样。

产物（默认 work/refscan/）：
  sheet.png     切点帧联系表（按镜号排序）
  shots.json    每个镜头 {i, start, dur, motion, luma, sat, sample_t}
  REVERSE.md    三列表骨架 + 实测指标表（"手法"/"取舍"两列留给人或 Agent 填）

不联网、不改参考片、不依赖 numpy：亮度/饱和用 PIL ImageStat，动幅度用缩略灰度的
帧间平均绝对差（换算成 0-100 的"动得多凶"，跨片比较够用）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

TOOLS = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.normpath(os.path.join(TOOLS, "..", "scripts"))
sys.path.insert(0, SCRIPTS)

from PIL import Image, ImageStat   # noqa: E402


def _ffmpeg():
    import filmkit as K
    return K.FFMPEG


def probe(video):
    """ffprobe -> {duration, fps, w, h}；读不出返回 None。"""
    import filmkit as K
    cmd = [K.ffprobe_path(), "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(video)]
    try:
        # 为什么要 timeout：同文件的 scene_cuts/grab 都有超时，只有 probe 没有——ffprobe 在
        # 网络盘 / 坏文件 / 管道被挂住时可能永不返回，整条 refscan 会卡死且没有任何提示。
        # 180 秒与 grab 的抽帧超时同口径（同一条 ffmpeg 链路的单步上限）。
        raw = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=180)
        d = json.loads(raw.decode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        # 单独给清晰错误：超时不是"文件不是视频"，混在下面的 None 里会让调用方
        # 打印"ffprobe 读不出视频流（文件坏了？）"，把网络盘/卡死误诊成坏文件。
        print("[失败] ffprobe 超过 180 秒没有返回（网络盘或损坏文件？）：%s"
              % video, file=sys.stderr)
        return None
    except Exception:
        return None
    vs = [s for s in (d.get("streams") or []) if s.get("codec_type") == "video"]
    if not vs:
        return None
    v = vs[0]
    fr = str(v.get("avg_frame_rate") or v.get("r_frame_rate") or "30/1")
    try:
        num, den = fr.split("/")
        fps = float(num) / float(den or 1)
    except Exception:
        fps = 30.0
    fmt = d.get("format") or {}
    try:
        dur = float(fmt.get("duration") or v.get("duration") or 0.0)
    except Exception:
        dur = 0.0
    return dict(duration=round(dur, 3), fps=round(fps, 3),
                w=int(v.get("width") or 0), h=int(v.get("height") or 0))


def scene_cuts(video, threshold=0.35):
    """ffmpeg scene 检测 -> [秒]（去重、升序）。检测不到返回 []。"""
    sel = "select=" + "gt(scene\\," + str(threshold) + ")" + ",showinfo"
    cmd = [_ffmpeg(), "-v", "info", "-i", str(video), "-an", "-sn",
           "-vf", sel, "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=900)
    except Exception:
        return []
    txt = (p.stderr or b"").decode("utf-8", "replace")
    out = []
    for m in re.finditer(r"pts_time:([0-9]+\.[0-9]+)", txt):
        t = float(m.group(1))
        if t > 0.05:
            out.append(round(t, 3))
    ded = []
    for t in sorted(out):
        if not ded or t - ded[-1] > 0.2:
            ded.append(t)
    return ded


def grab(video, t, out_png, width=480):
    """某秒抽一帧。失败返回 None（调用方按"缺证据帧"处理，不崩）。"""
    cmd = [_ffmpeg(), "-y", "-v", "error", "-ss", "%.4f" % float(t),
           "-i", str(video), "-frames:v", "1",
           "-vf", "scale=%d:-2" % int(width), out_png]
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=180, check=True)
    except Exception:
        return None
    return out_png if os.path.exists(out_png) else None


def _gray(png, size=(96, 54)):
    im = Image.open(png).convert("L").resize(size, Image.BILINEAR)
    return list(im.getdata())


def motion_score(png_a, png_b):
    """两帧平均绝对差 -> 0-100（缩到 96x54 再比，长片也不慢）。"""
    try:
        a = _gray(png_a)
        b = _gray(png_b)
    except Exception:
        return 0.0
    if not a or len(a) != len(b):
        return 0.0
    diff = sum(abs(x - y) for x, y in zip(a, b)) / float(len(a))
    return round(min(100.0, diff * 100.0 / 25.5), 1)


def look(png):
    """亮度与饱和度 0-100（可量化地说"暗调/高饱和"）。"""
    try:
        im = Image.open(png)
    except Exception:
        return dict(luma=0.0, sat=0.0)
    g = ImageStat.Stat(im.convert("L"))
    h = ImageStat.Stat(im.convert("HSV"))
    return dict(luma=round(float(g.mean[0]) * 100.0 / 255.0, 1),
                sat=round(float(h.mean[1]) * 100.0 / 255.0, 1))


def build_shots(video, cuts, duration, outdir, samples=3, width=480):
    duration = float(duration or 0.0)
    if not (duration > 0.0):
        # duration=0 时 bounds=[0,0]，旧实现一圈都不跑 → shots=[] → main 写 ok:true。
        # 没有时长就没有任何镜头可拆，必须失败而不是“0 个镜头的成功报告”。
        raise RuntimeError("视频时长为 %.3fs（ffprobe 没给出有效时长）：无法拆镜头" % duration)
    bounds = [0.0] + [c for c in cuts if 0.0 < c < duration] + [duration]
    shots = []
    for i in range(len(bounds) - 1):
        st, en = bounds[i], bounds[i + 1]
        if en - st < 0.08:
            continue
        n = max(2, int(samples))
        times = [st + (en - st) * (k + 0.5) / n for k in range(n)]
        pngs = []
        for k, t in enumerate(times):
            p = os.path.join(outdir, "f%03d_%d.png" % (i + 1, k))
            got = grab(video, t, p, width=width)
            if got:
                pngs.append(got)
        frames_ok, frames_total = len(pngs), len(times)
        degraded = frames_ok < frames_total
        if frames_ok >= 1:
            mob = 0.0
            for k in range(len(pngs) - 1):
                mob = max(mob, motion_score(pngs[k], pngs[k + 1]))
            # 只有一帧可用时 motion 没有帧对可算：记 None（没测到），不是 0.0（测出没动）。
            mob = mob if frames_ok >= 2 else None
            lk = look(pngs[len(pngs) // 2])
            shots.append(dict(i=i + 1, start=round(st, 3), end=round(en, 3),
                              dur=round(en - st, 3), motion=mob,
                              luma=lk["luma"], sat=lk["sat"],
                              frames=pngs, frames_ok=frames_ok, frames_total=frames_total,
                              degraded=degraded,
                              sample_t=[round(t, 3) for t in times]))
        else:
            # 这一镜抽帧全失败：指标必须留 None（不是 0.0 假指标），并标 degraded；
            # main / 人读报告会把缺失镜头单独点名，不得混进均值或冒充“画面全黑/静止”。
            shots.append(dict(i=i + 1, start=round(st, 3), end=round(en, 3),
                              dur=round(en - st, 3), motion=None, luma=None, sat=None,
                              frames=[], frames_ok=0, frames_total=frames_total,
                              degraded=True,
                              sample_t=[round(t, 3) for t in times]))
    # 抽帧全部失败时不能返回“每镜 motion/luma/sat=0、frames=[]”的假指标：那是检测器没跑成，
    # 不是视频真的全黑/静止。调用方（main）据此失败退出，不把缺失证据伪装成测量结果。
    if not shots:
        raise RuntimeError("没有可拆的镜头（时长 %.3fs / 切点 %d 个）：未产出任何指标"
                           % (duration, len(cuts)))
    if not any(s.get("frames") for s in shots):
        raise RuntimeError("ffmpeg 抽帧全部失败：检测器不可用或输出目录不可写，本次没有可用的镜头指标")
    return shots


def truncate(shots, cuts, max_shots):
    """按 --max-shots 截断 -> (shots, cuts, 丢掉的镜头数)。

    cuts 必须跟着截：shots.json 里「N 个切点 / M 个镜头」对不上时，读的人会以为
    工具漏检测了切点，而不是「我自己让它只拆前几个」。纯函数，便于自检。
    """
    if not max_shots or len(shots) <= max_shots:
        return shots, cuts, 0
    kept = shots[:max_shots]
    dropped = len(shots) - max_shots
    # n 个镜头之间有 n-1 个切点
    return kept, cuts[:max(0, len(kept) - 1)], dropped

def write_sheet(shots, outdir, cols=4, thumb_w=420):
    import filmkit as K
    picks = []
    for s in shots:
        if s["frames"]:
            picks.append(s["frames"][len(s["frames"]) // 2])
    if not picks:
        return None
    out = os.path.join(outdir, "sheet.png")
    try:
        return K.contact_sheet(picks, out, cols=cols, thumb_w=thumb_w)
    except Exception:
        return None


def _fmt_shot_row(s):
    """一行一个镜头；degraded 的镜头指标写 '-'，不拿 0 冒充实测值。"""
    def _f(v, fmt="%.1f"):
        return "-" if v is None else (fmt % v)
    tag = " ⚠抽帧缺失(%d/%d)" % (s.get("frames_ok", len(s.get("frames") or [])),
                                  s.get("frames_total", 0)) if s.get("degraded") else ""
    return "| %02d | %.2f | %s | %s | %s |  |  | %s |" % (
        s["i"], s["dur"], _f(s.get("motion")), _f(s.get("luma")),
        _f(s.get("sat")), tag)


def reverse_markdown(shots, info, sheet, video):
    """三列表骨架：手法 / 参考片实现 / 取舍（后两列留空给人填）。"""
    out = []
    out.append("# 参考片逆向：" + os.path.basename(str(video)))
    out.append("")
    out.append("> 这不是影评。每行必须落成可执行的一句：手法是什么、参考片怎么做的、")
    out.append("> 我们抄不抄（抄不动就写放弃理由）。空着的行等于没拆。")
    out.append("")
    out.append("## 实测指标（机器测的，别凭感觉改）")
    out.append("")
    out.append("| 项 | 值 |")
    out.append("| --- | --- |")
    out.append("| 时长 | %.2fs |" % float(info.get("duration") or 0))
    out.append("| 分辨率 / 帧率 | %dx%d / %.2ffps |" % (int(info.get("w") or 0),
                                                     int(info.get("h") or 0),
                                                     float(info.get("fps") or 0)))
    out.append("| 镜头数 | %d |" % len(shots))
    if shots:
        durs = sorted(s["dur"] for s in shots)
        out.append("| 镜头长度 | 最短 %.2fs / 中位 %.2fs / 最长 %.2fs / 均值 %.2fs |" % (
            durs[0], durs[len(durs) // 2], durs[-1], sum(durs) / float(len(durs))))
        # 均值只对“真的量到了”的镜头求；缺失镜头另列，不把 None 当 0 也不把它算进分母。
        ok_m = [s for s in shots if s.get("motion") is not None]
        if ok_m:
            out.append("| 平均动幅度 | %.1f / 100（%d/%d 镜可用） |"
                       % (sum(s["motion"] for s in ok_m) / float(len(ok_m)),
                          len(ok_m), len(shots)))
        ok_l = [s for s in shots if s.get("luma") is not None]
        if ok_l:
            out.append("| 平均亮度 / 饱和 | %.1f / %.1f（%d/%d 镜可用） |"
                       % (sum(s["luma"] for s in ok_l) / float(len(ok_l)),
                          sum(s["sat"] for s in ok_l) / float(len(ok_l)),
                          len(ok_l), len(shots)))
        bad = [s["i"] for s in shots if s.get("degraded")]
        if bad:
            out.append("| 抽帧降级镜头 | %s（这些镜头的缺失指标写 '-'，未计入均值） |"
                       % ", ".join("#%02d" % i for i in bad))
    if sheet:
        out.append("| 联系表 | %s |" % os.path.basename(sheet))
    if shots:
        half = max(1, len(shots) // 2)
        head = sum(s["dur"] for s in shots[:half]) / float(half)
        tail_list = shots[half:] or shots[:1]
        tail = sum(s["dur"] for s in tail_list) / float(len(tail_list))
        trend = "越剪越快" if head > tail * 1.05 else ("前慢后更慢" if tail > head * 1.05
                                                        else "节奏基本平")
        out.append("| 节奏趋势 | 前段均 %.2fs / 后段均 %.2fs -> %s |" % (head, tail, trend))
    out.append("")
    out.append("## 逐镜拆解（手法 / 参考片实现 / 取舍）")
    out.append("")
    out.append("| # | 时长s | 动幅 | 亮度 | 饱和 | 手法 | 参考片怎么做的 | 我们要不要抄 |")
    out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for s in shots:
        out.append(_fmt_shot_row(s))
    out.append("")
    out.append("## 结构性发现（整片的，不是逐镜的）")
    out.append("")
    out.append("- 转场：本项目默认硬切；参考片若有叠化/推拉/滑动，写明出现在哪几个镜号。")
    out.append("- 可迁移 vs 不可迁移：拍摄、表演、版权素材属于不可迁移，别设计成那样。")
    out.append("- 音画关系：有没有卡点（鼓点切镜头）、留白（打断后静音）、声画对位。")
    out.append("")
    return "\n".join(out)



def _selftest():
    """纯内存+临时目录自检：部分抽帧失败要显式降级；duration<=0 / 全失败必须失败。"""
    import tempfile
    from PIL import Image
    tmp = tempfile.mkdtemp(prefix="refscan_st_")
    results = []

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:
            ok, detail = False, "%s: %s" % (type(e).__name__, e)
        results.append((name, bool(ok), detail))
        print("  [%s] %s  %s" % ("PASS" if ok else "FAIL", name, detail))

    def make_png(path, v):
        Image.new("RGB", (64, 36), (v, v, v)).save(path)

    def c_partial():
        orig_grab = globals()["grab"]
        try:
            def fake_grab(video, t, out_png, width=480):
                if t < 1.0:
                    return None
                make_png(out_png, 120)
                return out_png
            globals()["grab"] = fake_grab
            shots = build_shots("x.mp4", [1.0], 2.0, tmp, samples=3)
        finally:
            globals()["grab"] = orig_grab
        s1, s2 = shots[0], shots[1]
        ok = (s1["degraded"] is True and s1["frames_ok"] == 0 and s1["frames_total"] == 3
              and s1["motion"] is None and s1["luma"] is None and s1["sat"] is None
              and s2["degraded"] is False and s2["frames_ok"] == 3
              and s2["motion"] is not None)
        md = reverse_markdown(shots, {"duration": 2.0, "w": 64, "h": 36, "fps": 30.0},
                              None, "x.mp4")
        ok = bool(ok and "抽帧降级镜头" in md and "⚠抽帧缺失" in md)
        return ok, "s1=%r" % ({k: s1[k] for k in ("degraded", "frames_ok", "frames_total", "motion", "luma")},)

    def c_zero_duration():
        try:
            build_shots("x.mp4", [], 0.0, tmp)
        except RuntimeError as e:
            return "duration" in str(e) or "时长" in str(e), str(e)
        return False, "duration=0 没有抛错（仍会输出 ok:true 空报告）"

    def c_all_fail():
        orig_grab = globals()["grab"]
        try:
            globals()["grab"] = lambda video, t, out_png, width=480: None
            try:
                build_shots("x.mp4", [], 2.0, tmp, samples=3)
            except RuntimeError as e:
                return "全部失败" in str(e) or "抽帧" in str(e), str(e)
            return False, "全部抽帧失败没有抛错"
        finally:
            globals()["grab"] = orig_grab

    def c_single_frame():
        orig_grab = globals()["grab"]
        try:
            calls = {"n": 0}
            def fake_grab(video, t, out_png, width=480):
                calls["n"] += 1
                if calls["n"] > 1:
                    return None
                make_png(out_png, 80)
                return out_png
            globals()["grab"] = fake_grab
            shots = build_shots("x.mp4", [], 2.0, tmp, samples=3)
        finally:
            globals()["grab"] = orig_grab
        s = shots[0]
        return (s["degraded"] is True and s["frames_ok"] == 1 and s["motion"] is None
                and s["luma"] is not None), "shot=%r" % ({k: s[k] for k in ("frames_ok", "frames_total", "motion", "luma", "degraded")},)

    try:
        check("部分镜头抽帧全失败：指标为 None 且标 degraded", c_partial)
        check("duration=0 必须抛错（不能输出空 ok 报告）", c_zero_duration)
        check("全部抽帧失败必须抛错", c_all_fail)
        check("单帧可用：motion=None 不算 0", c_single_frame)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    npass = sum(1 for _n, ok, _d in results if ok)
    print("refscan --selftest: PASS %d / FAIL %d" % (npass, len(results) - npass))
    return 0 if npass == len(results) else 1


def main(argv=None):
    if argv is not None and "--selftest" in list(argv):
        return _selftest()
    if argv is None and "--selftest" in sys.argv[1:]:
        return _selftest()
    ap = argparse.ArgumentParser(description="参考片逆向：切点/镜头长度/动幅度 + 三列拆解模板")
    ap.add_argument("--video", required=True, help="参考片路径（本地文件，不联网）")
    ap.add_argument("--out", default="", help="输出目录（默认 work/refscan）")
    ap.add_argument("--threshold", type=float, default=0.35,
                    help="scene 检测阈值 0-1（越小越敏感）")
    ap.add_argument("--max-shots", type=int, default=40, help="最多拆多少个镜头")
    ap.add_argument("--samples", type=int, default=3, help="每镜头抽样帧数（>=2）")
    ap.add_argument("--width", type=int, default=480, help="抽帧宽度")
    ap.add_argument("--json", action="store_true", help="机器可读摘要")
    a = ap.parse_args(argv)

    video = os.path.abspath(a.video)
    if not os.path.exists(video):
        print("[缺失] 参考片不存在：%s" % video)
        return 2
    info = probe(video)
    if not info:
        print("[失败] ffprobe 读不出视频流（文件坏了？或不是视频）")
        return 2
    outdir = os.path.abspath(a.out or os.path.join("work", "refscan"))
    os.makedirs(outdir, exist_ok=True)
    cuts = scene_cuts(video, threshold=a.threshold)
    try:
        shots = build_shots(video, cuts, float(info["duration"]), outdir,
                            samples=a.samples, width=a.width)
    except RuntimeError as _e:
        print("[失败] %s" % _e, file=sys.stderr if a.json else sys.stdout)
        if a.json:
            print(json.dumps(dict(ok=False, error=str(_e), outdir=outdir), ensure_ascii=False))
        return 2
    shots, cuts, truncated = truncate(shots, cuts, a.max_shots)
    if not shots:
        # --max-shots 截成 0 个（负数/0 以外的脏值）也是“没有镜头可报告”：不写空报告冒充成功。
        msg = "截断后没有剩余镜头（--max-shots=%r）：未生成报告" % (a.max_shots,)
        print("[失败] %s" % msg, file=sys.stderr if a.json else sys.stdout)
        if a.json:
            print(json.dumps(dict(ok=False, error=msg, outdir=outdir), ensure_ascii=False))
        return 2
    degraded = [s["i"] for s in shots if s.get("degraded")]
    sheet = write_sheet(shots, outdir)
    mdp = os.path.join(outdir, "REVERSE.md")
    with open(mdp, "w", encoding="utf-8") as fh:
        fh.write(reverse_markdown(shots, info, sheet, video))
    jp = os.path.join(outdir, "shots.json")
    with open(jp, "w", encoding="utf-8") as fh:
        json.dump(dict(video=video, info=info, cuts=cuts, sheet=sheet,
                       truncated_shots=truncated,
                       degraded=bool(degraded), degraded_shots=degraded,
                       shots=[{k: v for k, v in s.items() if k != "frames"}
                              for s in shots]), fh, ensure_ascii=False, indent=1)
    if a.json:
        print(json.dumps(dict(ok=True, shots=len(shots), outdir=outdir,
                              md=mdp, sheet=sheet, info=info,
                              degraded=bool(degraded), degraded_shots=degraded),
                         ensure_ascii=False))
        if degraded:
            print("[WARN] %d 个镜头抽帧不完整（%s）：缺失指标记 '-' 并已标 degraded"
                  % (len(degraded), ",".join("#%02d" % i for i in degraded)), file=sys.stderr)
        return 0
    print("参考片: %s (%.2fs, %dx%d)" % (os.path.basename(video),
                                       float(info["duration"]),
                                       int(info["w"]), int(info["h"])))
    print("切点: %d 个 -> 镜头 %d 个" % (len(cuts), len(shots)))
    if truncated:
        print("[note] 只拆前 %d 个镜头（另有 %d 个未拆；--max-shots 可调大）"
              % (len(shots), truncated))
    if shots:
        durs = sorted(s["dur"] for s in shots)
        print("镜头长度: 短 %.2fs / 中位 %.2fs / 长 %.2fs"
              % (durs[0], durs[len(durs) // 2], durs[-1]))
        ok_m = [s for s in shots if s.get("motion") is not None]
        if ok_m:
            print("平均动幅: %.1f / 100（%d/%d 镜可用）"
                  % (sum(s["motion"] for s in ok_m) / len(ok_m), len(ok_m), len(shots)))
        if degraded:
            print("[WARN] %d 个镜头抽帧不完整（%s）：缺失指标记 '-' 并在 shots.json 标 degraded；"
                  "这些镜头没有动幅/亮度/饱和结论" % (len(degraded),
                                                    ",".join("#%02d" % i for i in degraded)))
    print("拆解模板:", mdp)
    print("联系表  :", sheet or "（无）")
    if not cuts:
        print("[note] 没检测到切点（一镜到底或阈值偏高）：已按镜头边界抽样")
    return 0


if __name__ == "__main__":
    sys.exit(main())
