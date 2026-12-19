"""hybrid.py —— 形态 1（素材段 + 图文段按段拼接）的一键编排。

为什么需要它：intake 选 hybrid 形态 1 时，以前只打印两条手工命令（footage.py --stage all、
render.py --stage all）加一句"再 ffmpeg concat"。手工拼接要自己统一三件事，而这三件事
每一件都会静默出错：

  1. 像素格式：素材段（尤其来自图片的 Ken Burns 段）常是 yuvj420p（full range），
     图文段是 yuv420p（limited）。直接 -c copy 拼，颜色范围会被解释错，画面忽亮忽暗。
  2. 时基：两段容器时基不同时，-c copy 之后 avg_frame_rate 会变成 28925440/964183 这种
     怪值，部分播放器/剪辑软件直接报错。
  3. 音频参数：素材段、图文段、片尾卡的音频码率/声道/采样率各自独立生成，不一致就拼不上。

本脚本把整条链固定成：素材段 → 图文段 → 片尾卡（可选）→ 统一规格 → concat → 交付路径。
每一段的产物都落在 work/ 下，可单独重跑；--stage 支持 all / 单段 / 逗号分隔。

用法：
    python hybrid.py --footage footage.json --script film.json \
        --work work --out out/film.mp4 --stage all

    # 只重出图文段 + 拼接（改了台词）：
    python hybrid.py ... --stage graphic,normalize,concat

    # 片尾卡：给一张 1920x1080 PNG，自动转成 12 秒静音段（--end-card-seconds 可调）
    python hybrid.py ... --end-card work/endcard.png
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

STAGES = ("footage", "graphic", "endcard", "normalize", "concat")

# 默认规格：与 render.py 的默认输出一致（footage.json 没写 video 块时用它）。
_DEFAULT_VIDEO = {"width": 1920, "height": 1080, "fps": 30}


def video_spec_from(a):
    """从 footage.json 的 video 块读成片画幅与帧率 -> (w, h, fps)。

    为什么不能写死 1920x1080@30：hybrid 形态 1 的成片画幅由 footage.json 决定。
    竖屏项目（1080x1920@25）被硬转成 1920x1080@30 会同时坏两件事——画面被横向拉伸
    （旧 scale 没有 force_original_aspect_ratio，1920:1080 是"强制拉伸"而不是"缩放"），
    以及时基被改成 30fps（与素材段/图文段自己的节奏对不上）。
    读不到时退回默认规格并**明说**，不让"没读到"变成"按某个猜的值统一"。
    """
    path = str(getattr(a, "footage", "") or "")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        v = d.get("video") or {}
        w = int(v.get("width") or _DEFAULT_VIDEO["width"])
        h = int(v.get("height") or _DEFAULT_VIDEO["height"])
        fps = float(v.get("fps") or _DEFAULT_VIDEO["fps"])
        if w < 2 or h < 2 or fps <= 0:
            raise ValueError("画幅/帧率非法：%rx%d@%g" % (w, h, fps))
    except (OSError, ValueError, TypeError) as e:
        print("   [spec] 读不出 footage.json 的 video 块（%s），按默认 %dx%d@%g 统一"
              % (e, _DEFAULT_VIDEO["width"], _DEFAULT_VIDEO["height"],
                 _DEFAULT_VIDEO["fps"]))
        w, h, fps = (_DEFAULT_VIDEO["width"], _DEFAULT_VIDEO["height"],
                     _DEFAULT_VIDEO["fps"])
    # 编码器要求偶数宽高：奇数画幅直接报错不如就近取偶，并在下面统一规格时保持一致。
    return (w - w % 2, h - h % 2, fps)


def video_args(width=None, height=None, fps=None):
    """按目标画幅/帧率生成"统一规格"的 ffmpeg 视频参数。

    输入 range **不能写死**：素材段的 yuvj420p 是 full-range，而 render.py 产出的图文段是
    yuv420p limited-range。以前这里写死 `in_range=pc`（把每一段都当 full-range 解释），
    于是 limited 的图文段黑位被抬到约 30：实测同一源 YAVG 23.88 -> 36.51，深色背景整片发灰。
    省略 in_range 走 swscale 的 auto（按输入帧的 color_range 元数据判断），两类源都对；
    只强约束输出 out_range=tv + yuv420p，拼接时才不会偏色。

    scale 改成 decrease + 居中 pad：素材段/图文段/片尾卡的原始比例各不相同，以前直接
    `scale=1920:1080` 是**拉伸**（4:3 变扁、竖屏变宽）。decrease 先等比缩到能放进画布，
    pad 再把多出来的边补成黑——保比例，也和素材线的 contain 口径一致。
    """
    w = int(width or _DEFAULT_VIDEO["width"])
    h = int(height or _DEFAULT_VIDEO["height"])
    f = float(fps or _DEFAULT_VIDEO["fps"])
    vf = ("fps=%g,scale=%d:%d:force_original_aspect_ratio=decrease:out_range=tv,"
          "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p"
          % (f, w, h, w, h))
    return ["-c:v", "libx264", "-preset", "medium", "-crf", "18",
            "-pix_fmt", "yuv420p", "-r", "%g" % f, "-vf", vf]


VIDEO_ARGS = video_args()
AUDIO_ARGS = ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]


def _run(cmd, what):
    print("   [%s] %s" % (what, " ".join(os.path.basename(str(c)) for c in cmd[:2])))
    p = subprocess.run(cmd)
    if p.returncode != 0:
        raise SystemExit("[hybrid] %s 失败（退出码 %d）" % (what, p.returncode))
    return p.returncode


def _need(path, hint):
    if not os.path.exists(path):
        raise SystemExit("[hybrid] 缺 %s —— %s" % (path, hint))


def _seg_dir(a):
    d = os.path.join(a.work, "segments_hybrid")
    os.makedirs(d, exist_ok=True)
    return d


def stage_footage(a):
    print("== [1/5] 素材段（footage.py --stage all）")
    _need(a.footage, "先写 footage.json（契约见 references/footage.md）")
    seg = os.path.join(_seg_dir(a), "footage.mp4")
    _run([sys.executable, os.path.join(HERE, "footage.py"),
          "--footage", a.footage, "--work", os.path.join(a.work, "footage_work"),
          "--out", seg, "--stage", "all"], "footage")
    _need(seg, "footage.py 没有产出素材段")
    return seg


def stage_graphic(a):
    print("== [2/5] 图文段（render.py --stage all）")
    _need(a.script, "先写 film.json")
    seg = os.path.join(_seg_dir(a), "graphic.mp4")
    cmd = [sys.executable, os.path.join(HERE, "render.py"),
           "--script", a.script, "--work", os.path.join(a.work, "graphic_work"),
           "--out", seg, "--stage", "all"]
    # --layout 必须透传：render.py 的画布由 --layout 决定，hybrid 只负责拼接。
    # 竖屏项目在这里丢掉 --layout，图文段会按横屏画布渲出来（1080x1920 的片子中间夹
    # 一段 1920x1080），而每段单独看都是"成功"的——只有拼完才发现画幅来回跳。
    if getattr(a, "layout", ""):
        cmd += ["--layout", a.layout]
    if a.jobs:
        cmd += ["--jobs", str(a.jobs)]
    if a.qa_quick:
        cmd += ["--qa-quick"]
    _run(cmd, "render")
    _need(seg, "render.py 没有产出图文段")
    return seg


def stage_endcard(a):
    print("== [3/5] 片尾卡")
    if not a.end_card:
        print("   没有 --end-card，跳过（两段拼接）")
        return ""
    _need(a.end_card, "片尾卡图片不存在")
    seg = os.path.join(_seg_dir(a), "endcard.mp4")
    dur = float(a.end_card_seconds)
    fade_out = max(0.0, dur - 0.8)
    w, h, fps = video_spec_from(a)
    # 片尾卡同样不能写死 1920x1080@30：它是拼进成片的一段，画幅/帧率必须和目标一致。
    # 比例不同时用 decrease+pad（同 video_args），不给一张 4:3 的图硬拉成 16:9。
    vf = ("fps=%g,scale=%d:%d:force_original_aspect_ratio=decrease,"
          "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p,"
          "fade=t=in:st=0:d=0.6,fade=t=out:st=%.3f:d=0.8" % (fps, w, h, w, h, fade_out))
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
          "-loop", "1", "-framerate", "%g" % fps, "-t", "%.3f" % dur, "-i", a.end_card,
          "-f", "lavfi", "-t", "%.3f" % dur,
          "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
          "-vf", vf,
          "-c:v", "libx264", "-preset", "medium", "-crf", "18",
          "-pix_fmt", "yuv420p", "-r", "%g" % fps,
          "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
          "-shortest", seg], "endcard")
    return seg


def _has_audio(path):
    """这一段有没有音轨。用 ffprobe 直接问，别靠猜文件名。"""
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                            "-show_entries", "stream=index", "-of", "csv=p=0", path],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        return p.returncode == 0 and bool((p.stdout or "").strip())
    except Exception:                                       # noqa: BLE001
        return False


def _duration(path):
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", path], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        return float((p.stdout or "0").strip() or 0.0)
    except Exception:                                       # noqa: BLE001
        return 0.0


def stage_normalize(a, segs):
    print("== [4/5] 统一规格（pix_fmt / 时基 / 音频）")
    w, h, fps = video_spec_from(a)
    vargs = video_args(w, h, fps)
    spec_tag = "%dx%d@%g" % (w, h, fps)
    print("   目标规格 %s（来自 footage.json 的 video 块；读不到才用默认）" % spec_tag)
    out = []
    for p in segs:
        if not p:
            continue
        n = p[:-4] + "_n.mp4" if p.endswith(".mp4") else p + "_n.mp4"
        # 缓存标记里带上本次目标规格：改了 footage.json 的画幅/帧率后，旧的 _n.mp4
        # 只按 mtime 判断会被**静默复用**，拼接出来的成片还是老规格（竖屏改横屏时
        # 半条片子是 1080x1920、半条是 1920x1080，拼完才发现）。
        spec_file = n + ".spec"
        tag_ok = False
        try:
            with open(spec_file, "r", encoding="utf-8") as fh:
                tag_ok = fh.read().strip() == spec_tag
        except OSError:
            tag_ok = False
        if (tag_ok and os.path.exists(n)
                and os.path.getmtime(n) >= os.path.getmtime(p)):
            print("   skip", os.path.basename(n))
            out.append(n)
            continue
        if _has_audio(p):
            _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", p]
                 + vargs + AUDIO_ARGS + [n], "normalize")
        else:
            # 没有音轨的段（例如 --stage frames 的 silent.mp4）如果直接拼，filmkit 会判
            # "第 N 段无音轨" 并降级重编码（多一次有损 + 码率不可控）。这里**补一条等长
            # 静音轨**，让后续 -c copy 拼接能走通。
            print("   [normalize] %s 没有音轨 -> 补等长静音" % os.path.basename(p))
            dur = _duration(p)
            if dur <= 0:
                raise SystemExit("[hybrid] %s 读不出时长，无法补静音轨" % p)
            _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", p,
                  "-f", "lavfi", "-t", "%.3f" % dur,
                  "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
                 + vargs + AUDIO_ARGS + ["-shortest", n], "normalize")
        # 只在真的转码成功后写标记：先写标记再转码，失败会留下"看起来已归一"的坏文件。
        with open(spec_file, "w", encoding="utf-8") as fh:
            fh.write(spec_tag + "\n")
        out.append(n)
    return out


def stage_concat(a, segs):
    print("== [5/5] 拼接 + 交付")
    segs = [s for s in segs if s and os.path.exists(s)]
    if len(segs) < 2:
        raise SystemExit("[hybrid] 至少要有两段才能拼接（现在 %d 段）" % len(segs))
    import filmkit as K
    out_abs = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out_abs) or ".", exist_ok=True)
    K.concat_segments(segs, a.out, workdir=_seg_dir(a))
    st = K.concat_last_state() if hasattr(K, "concat_last_state") else {}
    mode = (st or {}).get("mode") or "?"
    dur = K.media_dur(a.out)
    total = 0.0
    for s in segs:
        total += float(K.media_dur(s) or 0.0)
    print("   成片 %s  %.2fs  拼接方式=%s" % (a.out, float(dur or 0.0), mode))
    if dur and abs(dur - total) > 0.5:
        raise SystemExit("[hybrid] 拼接后时长 %.2fs 与分段之和 %.2fs 不符（差 >0.5s）"
                         % (dur, total))
    return a.out


def _resolve(raw):
    parts = [p.strip() for p in str(raw or "all").split(",") if p.strip()]
    if not parts or "all" in parts:
        return list(STAGES)
    bad = [p for p in parts if p not in STAGES]
    if bad:
        raise SystemExit("[hybrid] 不认识的 stage：%s（合法值：%s / all）"
                         % ("、".join(bad), " / ".join(STAGES)))
    order = {n: i for i, n in enumerate(STAGES)}
    return sorted(dict.fromkeys(parts), key=lambda s: order[s])


def main(argv=None):
    ap = argparse.ArgumentParser(description="hybrid 形态 1：素材段 + 图文段按段拼接（一键）")
    ap.add_argument("--footage", default="footage.json")
    ap.add_argument("--script", default="film.json")
    ap.add_argument("--work", default="work")
    ap.add_argument("--out", default="out/film.mp4")
    ap.add_argument("--stage", default="all",
                    help="all / 单段 / 逗号分隔（footage,graphic,endcard,normalize,concat）")
    ap.add_argument("--end-card", default="", dest="end_card",
                    help="片尾卡 PNG（可选；自动转成静音段）")
    ap.add_argument("--end-card-seconds", type=float, default=12.0,
                    dest="end_card_seconds", help="片尾卡时长（默认 12s）")
    ap.add_argument("--jobs", type=int, default=0, help="透传给 render.py 的 --jobs（0=自动）")
    ap.add_argument("--qa-quick", action="store_true", dest="qa_quick",
                    help="透传给 render.py：迭代期跳过 VMAF/ASR")
    ap.add_argument("--layout", default="", choices=("", "landscape", "portrait"),
                    help="透传给 render.py 的画布方向（竖屏项目必给 portrait；"
                         "素材段 footage.py 不支持 --layout，不向它透传）")
    a = ap.parse_args(argv)
    stages = _resolve(a.stage)
    print("== hybrid 形态 1：%s" % " → ".join(stages))
    hyb = _seg_dir(a)
    paths = {}
    norm = []
    for st in stages:
        if st == "footage":
            paths["footage"] = stage_footage(a)
        elif st == "graphic":
            paths["graphic"] = stage_graphic(a)
        elif st == "endcard":
            paths["endcard"] = stage_endcard(a)
        elif st == "normalize":
            use = [paths.get(k) or os.path.join(hyb, k + ".mp4")
                   for k in ("footage", "graphic", "endcard")]
            use = [p for p in use if p and os.path.exists(p)]
            if not use:
                raise SystemExit("[hybrid] normalize 找不到任何分段（先跑 footage/graphic/endcard）")
            norm = stage_normalize(a, use)
        elif st == "concat":
            segs = norm or [os.path.join(hyb, k + "_n.mp4")
                            for k in ("footage", "graphic", "endcard")]
            segs = [p for p in segs if os.path.exists(p)]
            stage_concat(a, segs)
    print("\n== 完成：%s" % a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
