# -*- coding: utf-8 -*-
"""refbreak.py — 参考片逆向：确定性取证 + 启发式推断 -> work/ref/REFERENCE.md 分层拆片包。

为什么要有它
------------
以前拿到一条参考片只能"凭感觉描述"或直接截图当模板。本模块把参考片拆成两层：

  * **实测取证（确定性）**：ffprobe 元数据、ffmpeg scene 切点、每镜起止/时长、
    抽样帧动幅/亮度/饱和/边缘密度/平坦块占比/颜色丰富度/噪声估计、重复帧规律
    （实际画面更新率）、镜内相位相关（整体平移/静图推拉线索）、音频流是否存在。
    这些是**量出来的**，同一输入重复运行逐字节一致。
  * **启发式推断（明确标注）**：根据上述特征给每镜/整片一个"制作方式"猜测
    （code_render 代码逐帧 / screen_capture 录屏 / live_action 实拍 /
    still_motion 静图推拉或平稳运镜 / static_hold 静态停留 / ai_video AI 生成 /
    mixed 混合）与**复刻路线**、**user_assets** 清单。全部标 heuristic/inferred，
    报告里带 `~` 前缀。

边界（诚实口径）：
  * 启发式分类**不是**判定；阈值是经验值，只作"先往哪条路线试"的建议，必须人工确认；
  * 不调用 VLM、不联网、不 OCR（默认）；--ocr 只在 PATH 里有 tesseract 时执行，缺了
    显式记 skipped，不伪造文字内容；
  * "时长/布局相似"不等于"复刻成功"；本模块不承诺复刻质量；
  * 缺帧/解码失败：指标记 None 并标 degraded，不拿 0 冒充"没动/全黑"；
  * 缺 ffmpeg/ffprobe：退出码 2 + 中文安装指引（不抛 traceback）。

产物（默认 work/ref/，写入前做原子替换）：
  REFERENCE.md          分层拆片包：L0 卡片（小 token）→ L1 概览 → L2 时间线 → L3 逐镜
  timeline.json         轻量时间线（shots[].start/end/dur 可直接喂 footage/剪辑表）
  shots.json            完整取证（每镜指标/抽样帧/启发式推断理由/全局节奏）
  shots/shot-XX.md      每镜明细（L3，按需读，控制上下文）
  frames/               抽样帧 PNG（证据，可复核）
  sheet.png             抽样帧联系表（若能生成）

用法：
    python refbreak.py --video ref.mp4 --work work            # -> work/ref/...
    python refbreak.py --video ref.mp4 --out work/ref --json  # 机读摘要
    python refbreak.py --video ref.mp4 --probe               # 只看元数据，不产出
    python refbreak.py --video ref.mp4 --ocr                 # 有 tesseract 时附带 OCR
    python refbreak.py --help

与既有模块的关系：`refindex.py` 是 references 文档索引自检（与参考片无关），本模块是
参考片拆解。`tools/refscan.py` 的三列表模板仍是轻量替代；本模块补"分层包 + 推断 +
复刻路线 + user_assets"，并复用其"ffmpeg 抽帧/指标缺失记 None"的口径。

许可说明：分层拆片包（卡片/概览/时间线/每镜 + 观测与推断分开标 `~` + user_assets）
的格式与方法论思路参考了 rea-video（Apache-2.0）公开文档；本文件为净室重写，
未复制其规则库/代码/文案。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

SCHEMA = 1
GENERATOR = "refbreak"
VERSION = "1.0.0"
DEFAULT_WORK = "work"
REF_DIRNAME = "ref"
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts")
PROBE_TIMEOUT = 180
SCENE_TIMEOUT = 900

# 制作方式标签（英文 id 稳定；中文只用于展示）
KINDS = ("code_render", "screen_capture", "live_action", "still_motion",
         "static_hold", "ai_video", "mixed", "unknown")
KIND_LABELS = {
    "code_render": "代码逐帧渲染",
    "screen_capture": "录屏 / 界面演示",
    "live_action": "实拍",
    "still_motion": "静图推拉 / 平稳运镜",
    "static_hold": "静态停留",
    "ai_video": "AI 生成画面",
    "mixed": "混合制作",
    "unknown": "不确定（证据不足）",
}

# 复刻路线（R 编号为本项目自定；不照搬外部规则库）
ROUTES = {
    "code_render": {
        "id": "R1", "name": "零素材线：代码逐帧复刻", "pipeline": "propose.py + render.py",
        "how": "按参考片的镜头节奏/时长/色调重新提案设计（design.json），再由 render.py 逐帧渲染；"
               "画面用自绘几何/文字/数据，不复制原片品牌素材与字体",
        "steps": [
            "参考 L1/L2 的时长、镜头节奏、亮度/饱和/动幅，写进 brief 与设计约束",
            "python <SKILL_DIR>/scripts/propose.py --brief \"...\" --script film.json --work work",
            "python <SKILL_DIR>/scripts/render.py --script film.json --work work --out out/film.mp4 --stage all",
        ],
    },
    "static_hold": {
        "id": "R2", "name": "信息卡 / 静态停留复刻", "pipeline": "render.py（卡片/文字排版）或 footage.py（静图）",
        "how": "把参考片的静态画面改造成信息卡/金句/数据卡，用排版与节奏复刻停留感；"
               "需要保留原图内容时应由用户提供授权图片",
        "steps": [
            "记录每镜停留时长与文字行数密度作为设计节奏输入",
            "python <SKILL_DIR>/scripts/render.py --script film.json --work work --out out/film.mp4 --stage all",
        ],
    },
    "still_motion": {
        "id": "R3", "name": "静图推拉 / 平移复刻（Ken Burns）", "pipeline": "footage.py（图片源 + 推拉）或 render.py",
        "how": "用用户提供的原图/授权图片按参考片的推拉方向与时长做缓慢缩放/平移；"
               "没有原图时只能用自绘或公有领域图片，不能假装是原片素材",
        "steps": [
            "准备 user_assets 里的原始静图（写明 license_note）",
            "在 footage.json 里把图片作为 source 并给出每镜 at/len，或按 L2 时间线生成剪辑表",
            "python <SKILL_DIR>/scripts/footage.py --footage footage.json --work work --out out/film.mp4 --stage all",
        ],
    },
    "screen_capture": {
        "id": "R4", "name": "录屏 / 界面演示复刻", "pipeline": "webengine.py（自绘页面）或 footage.py（录屏素材）",
        "how": "界面演示可用 webengine.py 自绘网页逐帧渲染；真实软件操作需用户自己录屏并授权；"
               "小心原片里的账号/水印/隐私信息",
        "steps": [
            "需要用户提供录屏素材（UA 清单）或确定要自绘的界面流程",
            "自绘：写 web 页面后 python <SKILL_DIR>/scripts/webengine.py full web/index.html --out out/film.mp4",
            "录屏素材：python <SKILL_DIR>/scripts/footage.py --footage footage.json --work work --out out/film.mp4 --stage all",
        ],
    },
    "live_action": {
        "id": "R5", "name": "实拍素材剪辑复刻", "pipeline": "footage.py（实拍/公有领域素材）",
        "how": "从用户自有素材、公有领域档案或授权素材库找相近画面，按台词/节奏剪辑；"
               "找不到就改走信息卡/代码路线，不能用 AI 生成冒充实拍",
        "steps": [
            "先落实 user_assets 的片源与 license_note（F5 要求非空）",
            "python <SKILL_DIR>/scripts/footage.py --footage footage.json --work work --out out/film.mp4 --stage all",
        ],
    },
    "ai_video": {
        "id": "R6", "name": "AI 生成素材 + 代码合成", "pipeline": "外部 AI 生成（用户自选工具）+ footage.py/compose.py",
        "how": "本技能不默认调用 AI 视频服务；需要用户自行生成素材、登记来源与许可，再按镜头时间线合成；"
               "复刻时保留 AI 生成声明，不能把推断说成已验证",
        "steps": [
            "用你选定的 AI 工具按 L2 镜头描述生成素材，并保留生成记录/许可",
            "把素材落盘后在 footage.json 登记 license_note，再 footage.py/compose.py 合成",
        ],
    },
    "mixed": {
        "id": "R7", "name": "混合路线：按镜头分工", "pipeline": "render.py + footage.py（或 compose.py / hybrid.py）",
        "how": "不同镜头按各自推断的制作方式分别复刻：代码段走 render.py，素材段走 footage.py，"
               "最后按段拼接或叠层合成",
        "steps": [
            "先按 L3 每镜的 ~推断把镜头分成代码段/素材段/静图段",
            "分别出片后用 hybrid.py（按段拼接）或 compose.py（素材打底+叠加）合成",
        ],
    },
    "unknown": {
        "id": "R0", "name": "人工确认路线", "pipeline": "先看抽样帧/frames，再选 render.py 或 footage.py",
        "how": "确定性证据不足以判断制作方式：人工看 frames/ 抽样帧与联系表，确认是实拍/代码/录屏后再选路线",
        "steps": [
            "打开 work/ref/sheet.png 与 frames/ 抽样帧核对",
            "确认后按 references/reference-remake.md 选 render.py 或 footage.py",
        ],
    },
}

LIMITATIONS = [
    "制作方式与复刻路线均为启发式推断（~），不是鉴定结论；阈值需按你的片单复核。",
    "时长/动幅/亮度相似不等于复刻成功；本工具不评估复刻结果质量。",
    "scene 切点对叠化/闪白/快速运动可能漏检或误检；镜内抽样帧只代表抽样时刻。",
    "静图推拉与平稳运镜（摇/移）在像素层面都是整镜刚性运动，工具只能提示、需人工看帧区分。",
    "本地引擎/外部 OCR 未启用或失败时对应项记 skipped，不伪造文字或语义结论。",
]


# ---------------------------------------------------------------- 基础工具
def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _exe_ok(p):
    if not p:
        return False
    s = str(p)
    if os.path.isabs(s) or os.sep in s or (os.altsep and os.altsep in s):
        return os.path.isfile(s)
    return bool(shutil.which(s))


def find_tools():
    """定位 ffmpeg / ffprobe：filmkit 自动定位优先，其次 FILMKIT_* 环境变量，再 PATH。

    返回 {"ffmpeg": str|"", "ffprobe": str|"", "source": str}；缺失时字段为空串，
    调用方据此给出中文安装指引并退出 2（不抛 traceback）。
    """
    ff, fp, src = "", "", ""
    try:
        import filmkit as K                                  # noqa: PLC0415
        c_ff = str(getattr(K, "FFMPEG", "") or "")
        c_fp = ""
        try:
            c_fp = str(K.ffprobe_path() or "")
        except Exception:                                   # noqa: BLE001
            c_fp = ""
        if _exe_ok(c_ff):
            ff, src = c_ff, "filmkit"
        if _exe_ok(c_fp):
            fp = c_fp
        if ff and not fp:
            d = os.path.dirname(os.path.abspath(ff))
            for name in ("ffprobe.exe", "ffprobe"):
                cand = os.path.join(d, name)
                if os.path.isfile(cand):
                    fp = cand
                    break
    except Exception:                                       # noqa: BLE001
        pass
    if not ff:
        env = (os.environ.get("FILMKIT_FFMPEG") or "").strip()
        if env and _exe_ok(env):
            ff, src = env, "env:FILMKIT_FFMPEG"
        elif shutil.which("ffmpeg"):
            ff, src = shutil.which("ffmpeg"), "PATH"
    if not fp:
        envp = (os.environ.get("FILMKIT_FFPROBE") or "").strip()
        if envp and _exe_ok(envp):
            fp = envp
        elif ff:
            d = os.path.dirname(os.path.abspath(ff))
            for name in ("ffprobe.exe", "ffprobe"):
                cand = os.path.join(d, name)
                if os.path.isfile(cand):
                    fp = cand
                    break
        if not fp and shutil.which("ffprobe"):
            fp = shutil.which("ffprobe")
    return {"ffmpeg": ff, "ffprobe": fp, "source": src}


def _missing_tool_msg(missing):
    return ("找不到 %s：参考片拆解需要 ffmpeg 与 ffprobe（不联网）。\n"
            "  · 安装 ffmpeg 并加入 PATH（Windows 可用 winget install ffmpeg）；\n"
            "  · 或设置环境变量 FILMKIT_FFMPEG 指向 ffmpeg 可执行文件（同目录放 ffprobe 即可）；\n"
            "  · 只看看元数据可加 --probe，但仍需要 ffprobe。"
            % "/".join(missing))


def _atomic_write(path, text):
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = "%s.part-%d-%d" % (path, os.getpid(), int(time.time() * 1000) % 100000)
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return path


def _atomic_json(path, obj):
    return _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def _sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _round(v, n=3):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, n)


def _median(xs):
    xs = sorted(float(x) for x in xs if x is not None)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def _mean(xs):
    xs = [float(x) for x in xs if x is not None]
    return (sum(xs) / len(xs)) if xs else None


def _fmt(v, spec="%.2f", dash="-"):
    return dash if v is None else (spec % float(v))


def _aspect_label(w, h):
    try:
        w, h = int(w), int(h)
    except (TypeError, ValueError):
        return "?"
    if w <= 0 or h <= 0:
        return "?"
    r = w / float(h)
    if abs(r - 16.0 / 9.0) < 0.03:
        return "16:9 横屏"
    if abs(r - 9.0 / 16.0) < 0.03:
        return "9:16 竖屏"
    if abs(r - 1.0) < 0.03:
        return "1:1 方形"
    if abs(r - 4.0 / 3.0) < 0.03:
        return "4:3 横屏"
    if abs(r - 3.0 / 4.0) < 0.03:
        return "3:4 竖屏"
    return "%.3f:1" % r


# ---------------------------------------------------------------- ffprobe / 切点
def probe_video(ffprobe, video):
    """ffprobe -> 元数据 dict；失败返回 (None, 原因)。"""
    cmd = [str(ffprobe), "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(video)]
    try:
        raw = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, "ffprobe 超过 %d 秒未返回（网络盘或损坏文件？）" % PROBE_TIMEOUT
    except FileNotFoundError:
        return None, "ffprobe 可执行文件不存在"
    except subprocess.CalledProcessError as exc:
        out = (exc.output or b"").decode("utf-8", "replace").strip()
        return None, "ffprobe 读取失败：%s" % (out[-300:] or ("退出码 %s" % exc.returncode))
    except Exception as exc:                                # noqa: BLE001
        return None, "ffprobe 调用失败：%s: %s" % (type(exc).__name__, exc)
    try:
        d = json.loads(raw.decode("utf-8", "replace"))
    except Exception as exc:                                # noqa: BLE001
        return None, "ffprobe 输出不是合法 JSON：%s" % exc
    streams = d.get("streams") or []
    vs = [s for s in streams if str(s.get("codec_type")) == "video"]
    if not vs:
        return None, "文件里没有视频流（不是视频或只有音频）"
    v = vs[0]
    fmt = d.get("format") or {}
    fr = str(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1")
    fps = 0.0
    try:
        num, den = (fr.split("/") + ["1"])[:2]
        fps = float(num) / float(den or 1)
    except Exception:                                       # noqa: BLE001
        fps = 0.0
    if not math.isfinite(fps) or fps <= 0:
        try:
            fps = float(v.get("r_frame_rate", "0/1").split("/")[0]) or 0.0
        except Exception:                                   # noqa: BLE001
            fps = 0.0
    try:
        dur = float(fmt.get("duration") or v.get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    rotation = 0
    try:
        for sd in (v.get("side_data_list") or []):
            if "rotation" in sd:
                rotation = int(float(sd["rotation"]))
        if not rotation:
            rotation = int(float((v.get("tags") or {}).get("rotate") or 0))
    except Exception:                                       # noqa: BLE001
        rotation = 0
    aud = [s for s in streams if str(s.get("codec_type")) == "audio"]
    a = aud[0] if aud else {}
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    if abs(rotation) % 180 == 90:
        w, h = h, w                                   # 手机竖拍：显示宽高与编码宽高互换
    tags = {}
    for k, val in (fmt.get("tags") or {}).items():
        tags[str(k).lower()] = str(val)[:200]
    for k, val in (v.get("tags") or {}).items():
        tags.setdefault(str(k).lower(), str(val)[:200])
    try:
        bit_rate = int(float(fmt.get("bit_rate") or v.get("bit_rate") or 0))
    except (TypeError, ValueError):
        bit_rate = 0
    info = {
        "duration_s": _round(dur, 3), "fps": _round(fps, 3), "width": w, "height": h,
        "aspect": _aspect_label(w, h), "rotation": rotation,
        "video_codec": str(v.get("codec_name") or ""),
        "pix_fmt": str(v.get("pix_fmt") or ""),
        "bit_rate": bit_rate or None,
        "nb_frames": int(v.get("nb_frames") or 0) or None,
        "container": str(fmt.get("format_name") or ""),
        "audio": {
            "present": bool(aud),
            "codec": str(a.get("codec_name") or "") if a else "",
            "channels": int(a.get("channels") or 0) if a else 0,
            "sample_rate": int(a.get("sample_rate") or 0) if a else 0,
            "streams": len(aud),
        },
        "tags": tags,
    }
    return info, ""


def detect_cuts(ffmpeg, video, threshold=0.35, timeout=SCENE_TIMEOUT):
    """ffmpeg scene 检测 -> (cuts, error)。cuts 升序去重；error 非空表示检测器执行失败。"""
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = 0.35
    threshold = min(0.95, max(0.05, threshold))
    sel = "select=" + "gt(scene\\," + str(threshold) + ")" + ",showinfo"
    cmd = [str(ffmpeg), "-v", "info", "-i", str(video), "-an", "-sn",
           "-vf", sel, "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return [], "scene 检测超时（%ds）；可调大 --scene-timeout 或降低 --max-shots" % timeout
    except FileNotFoundError:
        return [], "ffmpeg 可执行文件不存在"
    except Exception as exc:                                # noqa: BLE001
        return [], "scene 检测失败：%s: %s" % (type(exc).__name__, exc)
    if p.returncode != 0:
        err = (p.stderr or b"").decode("utf-8", "replace").strip()
        return [], "scene 检测 ffmpeg 退出码 %s：%s" % (p.returncode, err[-300:])
    txt = (p.stderr or b"").decode("utf-8", "replace")
    out = []
    for m in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", txt):
        t = float(m.group(1))
        if t > 0.05:
            out.append(round(t, 3))
    ded = []
    for t in sorted(out):
        if not ded or t - ded[-1] > 0.2:
            ded.append(t)
    return ded, ""


# ---------------------------------------------------------------- 帧分析（单次解码流）
def _np():
    try:
        import numpy as _n                                   # noqa: PLC0415
        return _n
    except Exception:                                       # noqa: BLE001
        return None


def frame_metrics(rgb, np):
    """单帧确定性与半定量指标（RGB uint8 HxWx3）。返回等尺度 0-100/比例字段。

    口径（可复现）：
      luma          = mean(gray)/255*100（0-100）
      sat           = mean((max-min)/max)*100（0-100；纯黑像素计 0）
      edge_density  = |∇gray| > 24 的像素占比（0-1；文字/UI 边缘多 -> 高）
      flat_ratio    = 8x8 块内灰度极差 < 6 的块占比（0-1；纯色/UI/代码卡 -> 高）
      color_count   = RGB 各取高 4 bit 量化后的不同颜色数；color_ratio = /4096
      noise_sigma   = Immerkær 噪声估计（3x3 拉普拉斯核，静图/照片/实拍差异）
    """
    if np is None or rgb is None:
        return {}
    r = rgb[:, :, 0].astype(np.float32)
    g = rgb[:, :, 1].astype(np.float32)
    b = rgb[:, :, 2].astype(np.float32)
    gray = 0.299 * r + 0.587 * g + 0.114 * b
    luma = float(gray.mean()) * 100.0 / 255.0
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    denom = np.where(mx > 0, mx, 1.0)
    sat = float(((mx - mn) / denom).mean()) * 100.0
    # 边缘密度（Sobel 近似，中心差分）
    gx = np.zeros_like(gray)
    gy = np.zeros_like(gray)
    if gray.shape[1] > 2:
        gx[:, 1:-1] = (gray[:, 2:] - gray[:, :-2]) * 0.5
    if gray.shape[0] > 2:
        gy[1:-1, :] = (gray[2:, :] - gray[:-2, :]) * 0.5
    mag = np.sqrt(gx * gx + gy * gy)
    edge_density = float((mag > 24.0).mean())
    # 平坦 8x8 块占比
    h8 = (gray.shape[0] // 8) * 8
    w8 = (gray.shape[1] // 8) * 8
    if h8 and w8:
        blocks = gray[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8)
        rng = blocks.max(axis=(1, 3)) - blocks.min(axis=(1, 3))
        flat_ratio = float((rng < 6.0).mean())
    else:
        flat_ratio = 0.0
    # 颜色丰富度（4 bit/通道）
    q = (rgb >> 4).astype(np.int32)
    packed = (q[:, :, 0] << 8) | (q[:, :, 1] << 4) | q[:, :, 2]
    color_count = int(np.unique(packed).size)
    color_ratio = color_count / 4096.0
    # Immerkær 噪声估计
    if gray.shape[0] > 2 and gray.shape[1] > 2:
        lap = (gray[:-2, :-2] - 2 * gray[:-2, 1:-1] + gray[:-2, 2:]
               - 2 * gray[1:-1, :-2] + 4 * gray[1:-1, 1:-1] - 2 * gray[1:-1, 2:]
               + gray[2:, :-2] - 2 * gray[2:, 1:-1] + gray[2:, 2:])
        noise = float(np.abs(lap).mean()) * math.sqrt(math.pi / 2.0) / 6.0
    else:
        noise = 0.0
    return {"luma": round(luma, 2), "sat": round(sat, 2),
            "edge_density": round(edge_density, 4), "flat_ratio": round(flat_ratio, 4),
            "color_count": color_count, "color_ratio": round(color_ratio, 4),
            "noise": round(noise, 2)}


def _gray_of(rgb, np):
    return (0.299 * rgb[:, :, 0].astype(np.float32) + 0.587 * rgb[:, :, 1].astype(np.float32)
            + 0.114 * rgb[:, :, 2].astype(np.float32))


def _gray_small(gray, tw=96, th=54):
    """把灰度图按整数块均值缩到 tw x th（相位相关用，稳定且快）。"""
    h, w = gray.shape
    fy = max(1, h // th)
    fx = max(1, w // tw)
    hh, ww = (h // fy) * fy, (w // fx) * fx
    g = gray[:hh, :ww]
    return g.reshape(hh // fy, fy, ww // fx, fx).mean(axis=(1, 3))


def phase_correlation(gray_a, gray_b):
    """两帧相位相关：返回整镜平移/缩放线索 {coherence, dx, dy, residual, raw_diff}。

    目的不是精确光流：对整镜一致的平移/推拉，相位相关峰值高（coherence 接近 1 或
    明显高于噪声底），平移对齐后的残差(residual)远小于原始帧差(raw_diff)。
    局部独立运动（实拍/人物/粒子）则 coherence 低、残差大。dx/dy 单位=分析灰度图小图
    (96x54) 像素，正 dx 表示后帧相对前帧向右移动。
    """
    np = _np()
    if np is None:
        return None
    a = _gray_small(gray_a).astype(np.float32)
    b = _gray_small(gray_b).astype(np.float32)
    if a.shape != b.shape or a.size == 0:
        return None
    raw = float(np.abs(a - b).mean())
    aa = a - a.mean()
    bb = b - b.mean()
    wy = np.hanning(a.shape[0])[:, None]
    wx = np.hanning(a.shape[1])[None, :]
    win = wy * wx
    fa = np.fft.fft2(aa * win)
    fb = np.fft.fft2(bb * win)
    R = fa * np.conj(fb)
    R = R / (np.abs(R) + 1e-9)
    r = np.fft.ifft2(R).real
    idx = int(np.argmax(r))
    iy, ix = divmod(idx, r.shape[1])
    peak = float(r[iy, ix])
    # 相位相关峰值位置 = 两帧相对位移的相反数（b[x]=a[x-s] -> 峰值在 -s）。
    # 取反后约定：dx/dy 正 = 后帧相对前帧向右/向下移动；对齐时把前帧按 (dx,dy) 平移。
    px = ix - (a.shape[1] if ix > a.shape[1] // 2 else 0)
    py = iy - (a.shape[0] if iy > a.shape[0] // 2 else 0)
    dx, dy = -px, -py
    shifted = np.roll(np.roll(a, dy, axis=0), dx, axis=1)
    my, mx = abs(dy) + 2, abs(dx) + 2
    if my * 2 >= a.shape[0] or mx * 2 >= a.shape[1]:
        residual = raw
    else:
        residual = float(np.abs(shifted[my:-my, mx:-mx] - b[my:-my, mx:-mx]).mean())
    return {"coherence": round(max(0.0, min(1.0, peak)), 4), "dx": int(dx), "dy": int(dy),
            "residual": round(residual, 3), "raw_diff": round(raw, 3)}


def _save_png(rgb, path, np):
    try:
        from PIL import Image                               # noqa: PLC0415
        Image.fromarray(rgb, "RGB").save(path)
        return True
    except Exception:                                       # noqa: BLE001
        return False


def analyze_frames(ffmpeg, video, shots, out_frames_dir, *, analysis_fps=6.0,
                   analysis_w=192, analysis_h=108, samples=3, write_frames=True,
                   timeout=SCENE_TIMEOUT):
    """一次 ffmpeg 解码流完成：逐镜指标 + 抽样帧落盘 + 镜内相位相关线索。

    为什么用单次解码流：每镜每帧各起一次 ffmpeg 在 40 镜×3 帧时要 120 次进程启动；
    一次 fps 滤波解码成小尺寸 rawvideo，按时间归属到镜头，既快又能算帧间运动。
    返回 {"ok", "frames", "error", "shot_metrics": {i: {...}}, "global_motion": {i: {...}},
          "samples_saved": n}；失败时调用方把镜头指标记 None 并标 degraded（不造 0）。
    """
    np = _np()
    result = {"ok": False, "frames": 0, "error": "", "shot_metrics": {},
              "global_motion": {}, "samples_saved": 0, "analysis_fps": float(analysis_fps),
              "analysis_size": [int(analysis_w), int(analysis_h)]}
    if np is None:
        result["error"] = "缺 numpy：无法做帧分析（pip install numpy）"
        return result
    afps = float(analysis_fps)
    if not math.isfinite(afps) or afps <= 0:
        afps = 6.0
    aw, ah = int(analysis_w), int(analysis_h)
    # 抽样计划：每镜按 (k+0.5)/samples 取时刻 -> 最近的解码帧序号
    target_map = {}                     # frame_idx -> [(shot_i, k, file)]
    sample_specs = []
    os.makedirs(out_frames_dir, exist_ok=True) if write_frames else None
    for s in shots:
        st, en, dur = float(s["start"]), float(s["end"]), float(s["dur"])
        for k in range(max(1, int(samples))):
            frac = (k + 0.5) / float(max(1, int(samples)))
            t = st + dur * frac
            t = min(max(t, st + min(0.02, dur * 0.1)), max(st, en - min(0.02, dur * 0.1)))
            idx = int(round(t * afps))
            fname = "s%02d_%d.png" % (int(s["i"]), k + 1)
            target_map.setdefault(idx, []).append((int(s["i"]), k, fname))
            sample_specs.append({"i": int(s["i"]), "k": k, "t": round(t, 3), "idx": idx,
                                 "file": fname})
    cmd = [str(ffmpeg), "-v", "error", "-i", str(video), "-an", "-sn",
           "-vf", "fps=%s,scale=%d:%d,format=rgb24" % (("%.4f" % afps).rstrip("0").rstrip("."), aw, ah),
           "-f", "rawvideo", "pipe:1"]
    frame_size = aw * ah * 3
    per_frame = []                      # 每帧指标（含 motion 相对前一帧）
    small_gray = {}                     # sample file -> 96x54 gray（相位相关）
    prev_gray = None
    saved = 0
    t0 = time.time()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                bufsize=frame_size * 2)
    except FileNotFoundError:
        result["error"] = "ffmpeg 可执行文件不存在"
        return result
    except Exception as exc:                                # noqa: BLE001
        result["error"] = "帧分析启动失败：%s: %s" % (type(exc).__name__, exc)
        return result
    idx = 0
    try:
        while True:
            if time.time() - t0 > timeout:
                proc.kill()
                raise RuntimeError("帧分析超时（%ds）" % timeout)
            buf = proc.stdout.read(frame_size)
            if not buf or len(buf) < frame_size:
                break
            rgb = np.frombuffer(buf, dtype=np.uint8).reshape(ah, aw, 3)
            m = frame_metrics(rgb, np)
            gray = _gray_of(rgb, np)
            if prev_gray is not None:
                diff = np.abs(gray - prev_gray)
                m["motion"] = round(float(diff.mean()) * 100.0 / 255.0, 3)
                m["changed_frac"] = round(float((diff > 8.0).mean()), 4)
                m["motion_raw_diff"] = round(float(diff.mean()), 3)
            else:
                m["motion"] = None
                m["changed_frac"] = None
                m["motion_raw_diff"] = None
            m["t"] = round(idx / afps, 3)
            per_frame.append(m)
            if idx in target_map and write_frames:
                for (_si, _kk, fname) in target_map[idx]:
                    p = os.path.join(out_frames_dir, fname)
                    if _save_png(rgb, p, np):
                        saved += 1
                        small_gray[fname] = _gray_small(gray)
            prev_gray = gray
            idx += 1
        try:
            proc.wait(timeout=30)
        except Exception:                                   # noqa: BLE001
            pass
        if proc.returncode not in (0, None):
            err = (proc.stderr.read() or b"").decode("utf-8", "replace").strip()
            if idx == 0:
                result["error"] = "ffmpeg 解码失败（退出码 %s）：%s" % (proc.returncode, err[-300:])
                return result
            result["warning"] = "ffmpeg 退出码 %s（已解出 %d 帧）：%s" % (
                proc.returncode, idx, err[-200:])
    except Exception as exc:                                # noqa: BLE001
        try:
            proc.kill()
        except Exception:                                   # noqa: BLE001
            pass
        if idx == 0:
            result["error"] = "帧分析失败：%s: %s" % (type(exc).__name__, exc)
            return result
        result["warning"] = "帧分析中断（已处理 %d 帧）：%s" % (idx, exc)
    if idx == 0:
        result["error"] = result["error"] or "ffmpeg 没有解出任何帧"
        return result
    result["frames"] = idx
    result["samples_saved"] = saved
    # 归属：按帧时间 t 落在 [start, end) 归属；最后一镜包含端点
    n_shots = len(shots)
    for si, s in enumerate(shots):
        st, en = float(s["start"]), float(s["end"])
        last = (si == n_shots - 1)
        fr = [m for m in per_frame
              if (st - 1e-6) <= m["t"] and (m["t"] < en - 1e-6 or (last and m["t"] <= en + 1e-6))]
        # 归属修正：太短的镜头可能落在两个解码帧之间 -> 取时间最近的一帧
        if not fr and per_frame:
            nearest = min(per_frame, key=lambda m: abs(m["t"] - (st + en) / 2.0))
            fr = [nearest]
        if not fr:
            continue
        keys = ("luma", "sat", "edge_density", "flat_ratio", "color_ratio", "noise")
        agg = {}
        for k in keys:
            vals = [m.get(k) for m in fr if m.get(k) is not None]
            agg[k] = _round(_mean(vals), 4)
        agg["color_count"] = int(round(_mean([m.get("color_count") for m in fr]) or 0))
        # 运动只统计"前一帧也在本镜内"的帧（避免把切镜跳变算成运动）
        mvals = [m["motion"] for m in fr if m.get("motion") is not None and m["t"] > st + 0.5 / afps]
        cvals = [m["changed_frac"] for m in fr if m.get("changed_frac") is not None
                 and m["t"] > st + 0.5 / afps]
        agg["motion"] = _round(_mean(mvals), 2) if mvals else None
        agg["motion_max"] = _round(max(mvals), 2) if mvals else None
        agg["changed_frac"] = _round(_mean(cvals), 4) if cvals else None
        agg["frames_n"] = len(fr)
        agg["degraded"] = False
        result["shot_metrics"][int(s["i"])] = agg
        # 镜内相位相关：用抽样出的帧（同一镜的按 k 排序）
        fl = [(sp["k"], sp["file"], small_gray.get(sp["file"]))
              for sp in sample_specs if sp["i"] == int(s["i"]) and sp["file"] in small_gray]
        fl.sort()
        pairs = []
        for a_i in range(len(fl) - 1):
            ga, gb = fl[a_i][2], fl[a_i + 1][2]
            if ga is None or gb is None:
                continue
            pc = phase_correlation(ga, gb)
            if pc:
                pc["between"] = [fl[a_i][1], fl[a_i + 1][1]]
                pairs.append(pc)
        if pairs:
            coh = _mean([p["coherence"] for p in pairs])
            resid = _mean([p["residual"] for p in pairs])
            rawd = _mean([p["raw_diff"] for p in pairs])
            dx = _mean([p["dx"] for p in pairs])
            dy = _mean([p["dy"] for p in pairs])
            motion = agg.get("motion")
            rigid = bool(coh is not None and coh >= 0.25 and rawd is not None and rawd >= 0.8
                         and resid is not None and resid < max(1.6, rawd * 0.55))
            still_push = bool(rigid and motion is not None and 0.5 <= motion <= 25.0)
            result["global_motion"][int(s["i"])] = {
                "coherence": _round(coh, 4), "residual": _round(resid, 3),
                "raw_diff": _round(rawd, 3),
                # 换算到分析帧像素（192x108），方向：正=后帧向右/向下
                "mean_dx": _round((dx or 0.0) * (aw / 96.0), 2),
                "mean_dy": _round((dy or 0.0) * (ah / 54.0), 2),
                "unit": "analysis_px", "rigid": rigid, "still_push_suspected": still_push,
                "pairs": len(pairs),
            }
    result["sample_specs"] = sample_specs
    result["ok"] = True
    return result


def cadence_scan(ffmpeg, video, duration, fps, *, windows=3, win_s=4.0, timeout=300):
    """重复帧规律：解码若干小窗口的原生帧率灰度帧，统计"画面真正更新"的频率。

    为什么重要：一个 30fps 容器里如果每秒只有 12 次画面变化，可能是 12fps 动画/代码
    渲染导出上采样、或静态界面录屏（屏幕不动时重复帧多）。实拍通常每帧都变。
    返回 {"ok", "fps", "update_fps", "repeated_frames", "repeated_ratio", "median_run",
          "frames", "analyzed_s", "windows": n, "reason"}。
    """
    out = {"ok": False, "fps": _round(fps, 3), "update_fps": None, "repeated_frames": None,
           "repeated_ratio": None, "median_run": None, "frames": 0, "analyzed_s": 0.0,
           "windows": 0, "reason": ""}
    try:
        dur = float(duration)
        fps = float(fps)
    except (TypeError, ValueError):
        out["reason"] = "缺少有效时长/帧率"
        return out
    if dur <= 0.2 or fps <= 0:
        out["reason"] = "时长/帧率过短，未做重复帧分析"
        return out
    aw, ah = 64, 36
    frame_size = aw * ah
    if dur <= 10.0:
        starts = [min(0.2, max(0.0, dur - win_s))]
    else:
        win_s = min(win_s, max(1.0, dur / 4.0))
        base = dur - win_s - 0.2
        starts = [round(base * f, 3) for f in (0.12, 0.5, 0.88)]
    changed = 0
    total = 0
    analyzed = 0.0
    runs = []
    np = _np()
    for st in starts:
        cmd = [str(ffmpeg), "-v", "error", "-ss", "%.3f" % float(st), "-t", "%.3f" % float(win_s),
               "-i", str(video), "-an", "-sn", "-vf",
               "scale=%d:%d,format=gray" % (aw, ah), "-f", "rawvideo", "pipe:1"]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=min(timeout, 120))
        except Exception as exc:                            # noqa: BLE001
            out["reason"] = "重复帧扫描失败：%s: %s" % (type(exc).__name__, exc)
            return out
        if p.returncode != 0 or not p.stdout:
            out["reason"] = "重复帧扫描 ffmpeg 退出码 %s" % p.returncode
            return out
        n = len(p.stdout) // frame_size
        if np is not None and n >= 2:
            arr = np.frombuffer(p.stdout[:n * frame_size], dtype=np.uint8).reshape(n, ah, aw)
            arr = arr.astype(np.float32)
            diffs = np.abs(arr[1:] - arr[:-1]).mean(axis=(1, 2))
            vals = [float(x) for x in diffs]
        else:                                               # 无 numpy：纯 Python 回退
            vals = []
            for k in range(1, n):
                a = p.stdout[(k - 1) * frame_size:k * frame_size]
                b = p.stdout[k * frame_size:(k + 1) * frame_size]
                vals.append(sum(abs(x - y) for x, y in zip(a, b)) / float(frame_size))
        if not vals:
            continue
        out["windows"] += 1
        med = _median(vals) or 0.0
        # 阈值随噪声自适应：静图压缩/颗粒会产生 0.3-1.0 的帧差；画面切换/运动通常 > 1.5
        thr = max(1.2, min(4.0, med * 0.5 + 0.8))
        run = 1
        for d in vals:
            if d > thr:
                changed += 1
                runs.append(run)
                run = 1
            else:
                run += 1
        runs.append(run)
        total += len(vals)
        analyzed += len(vals) / fps
    if total <= 0:
        out["reason"] = "没有可用于重复帧分析的帧"
        return out
    out.update({"ok": True, "frames": total + out["windows"],
                "analyzed_s": round(analyzed, 3),
                "update_fps": round(changed / analyzed, 2) if analyzed > 0 else None,
                "repeated_ratio": round(1.0 - changed / float(total), 4),
                "median_run": round(_median(runs) or 1.0, 2),
                "mean_run": round((total + out["windows"]) / float(max(1, len(runs))), 2)})
    upd = out["update_fps"] or 0.0
    # 重复帧明显（更新率低于容器帧率 85% 且每次更新间平均重复 >= 1.5 帧）才判真
    out["repeated_frames"] = bool(upd > 0 and upd < fps * 0.85
                                  and (out["median_run"] or 1.0) >= 1.5)
    return out


def ocr_frames(tesseract, frame_paths, *, lang="chi_sim+eng", timeout=20):
    """可选 OCR：仅当 --ocr 且 PATH 有 tesseract 时执行；返回 {available, texts, skipped, reason}。"""
    if not tesseract:
        return {"requested": True, "available": False, "skipped": True,
                "reason": "未找到 tesseract（可选依赖；不装不影响取证）", "texts": []}
    texts = []
    for fp in frame_paths:
        rec = {"file": os.path.basename(fp), "text": "", "ok": False}
        try:
            p = subprocess.run([tesseract, fp, "stdout", "-l", lang],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
            if p.returncode != 0 and "chi_sim" in lang:
                p = subprocess.run([tesseract, fp, "stdout", "-l", "eng"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
            if p.returncode == 0:
                rec["text"] = " ".join((p.stdout or b"").decode("utf-8", "replace").split())[:240]
                rec["ok"] = bool(rec["text"])
        except Exception as exc:                            # noqa: BLE001
            rec["error"] = "%s: %s" % (type(exc).__name__, exc)
        texts.append(rec)
    return {"requested": True, "available": True, "skipped": False,
            "reason": "", "engine": "tesseract", "lang": lang, "texts": texts}


# ---------------------------------------------------------------- 启发式分类（全部标 inferred）
_KIND_ORDER = ("code_render", "screen_capture", "live_action", "still_motion",
               "static_hold", "ai_video")


def _meta_ai_hint(info):
    """元数据里的 AI 生成弱线索（标签/编码器名）。只是加分项，绝不单独定性。"""
    tags = (info or {}).get("tags") or {}
    blob = " ".join(str(v) for v in tags.values()).lower()
    for kw in ("aigc", "sora", "runway", "kling", "pika", "veo", "dreamina", "jimeng",
               "firefly", "wan2", "hailuo", "luma"):
        if kw in blob:
            return "元数据标签含 %r（AI 生成弱线索）" % kw
    return ""


def classify_shot(shot, cadence=None, meta_ai_hint=""):
    """单镜制作方式启发式分类（返回 inferred=True 的推断对象；非鉴定）。

    特征权重全部是经验值，目的是"给一个先验证的方向"；报告必须带 ~ 与置信度，
    并列出 alternatives（接近的第二候选）。
    """
    motion = shot.get("motion")
    luma = shot.get("luma")
    edge = shot.get("edge_density")
    flat = shot.get("flat_ratio")
    cratio = shot.get("color_ratio")
    color_count = shot.get("color_count")
    noise = shot.get("noise")
    dur = shot.get("dur") or 0.0
    gm = shot.get("global_motion") or {}
    still_push = bool(gm.get("still_push_suspected"))
    rigid = bool(gm.get("rigid"))
    repeated = bool((cadence or {}).get("repeated_frames"))
    upd = (cadence or {}).get("update_fps")
    fps = (cadence or {}).get("fps")
    measured = [x for x in (motion, luma, edge, flat, noise, cratio) if x is not None]
    base = {"heuristic": True, "inferred": True}
    if not measured:
        return dict(base, label="unknown", label_zh=KIND_LABELS["unknown"], confidence=0.0,
                    confidence_level="low", reasons=["该镜没有可用帧指标（抽帧/解码降级），不做推断"],
                    alternatives=[], scores={})
    S = {k: 0.0 for k in _KIND_ORDER}
    R = {k: [] for k in _KIND_ORDER}

    def add(kind, pts, why=""):
        S[kind] += float(pts)
        if why:
            R[kind].append(why)

    # 静态停留
    if motion is not None and motion <= 1.0:
        add("static_hold", 3.0 + (0.5 if dur >= 1.0 else 0.0),
            "动幅 %.2f <= 1.0（抽样帧几乎无变化）" % motion)
    # 整镜刚性运动（静图推拉 / 平稳运镜）
    if still_push:
        add("still_motion", 4.0,
            "相位相关 coherence=%.2f、对齐残差 %.2f < 帧差 %.2f（整镜刚性运动，"
            "静图推拉或平稳运镜需看帧区分）" % (gm.get("coherence") or 0.0,
                                             gm.get("residual") or 0.0, gm.get("raw_diff") or 0.0))
    elif rigid:
        add("still_motion", 2.5, "镜内运动近似整镜刚性位移（coherence=%.2f）"
            % (gm.get("coherence") or 0.0))

    # 代码渲染 / 录屏：平滑纯色块 + 锐利文字边缘 + 低噪声 + 重复帧/低更新率
    if flat is not None:
        if flat >= 0.45:
            add("code_render", 1.5, "平坦块占比 %.2f（大面积纯色块）" % flat)
            add("screen_capture", 1.0, "平坦块占比 %.2f（界面/录屏常见）" % flat)
        if flat >= 0.60:
            add("code_render", 0.75)
            add("screen_capture", 0.5)
        if flat >= 0.50:
            add("screen_capture", 0.5)
    if cratio is not None:
        if cratio <= 0.08:
            add("code_render", 1.0, "颜色数 %s / 量化占比 %.3f（配色克制，像生成画面）"
                % (color_count, cratio))
            add("screen_capture", 0.5)
        if cratio <= 0.12:
            add("screen_capture", 0.5)
        if cratio >= 0.15:
            add("live_action", 1.75, "颜色丰富（量化占比 %.2f）" % cratio)
        if cratio >= 0.30:
            add("live_action", 1.0)
    if edge is not None:
        if 0.02 <= edge <= 0.30:
            add("code_render", 0.75, "边缘密度 %.3f（文字/图形锐边）" % edge)
            add("screen_capture", 0.75, "边缘密度 %.3f（文字/界面元素）" % edge)
        if edge >= 0.03:
            add("screen_capture", 0.75)
            add("code_render", 0.25)
        if edge >= 0.06:
            add("screen_capture", 0.75)
        if 0.07 <= edge <= 0.40:
            add("live_action", 1.0, "边缘密度 %.3f（自然纹理）" % edge)
        if edge < 0.05:
            add("ai_video", 1.0, "边缘稀疏（平滑渐变/柔化画面）")
    if noise is not None:
        if noise <= 2.5:
            add("code_render", 1.0, "噪声估计 %.2f（干净，像生成/矢量画面）" % noise)
            add("screen_capture", 0.5)
        if noise <= 3.0:
            add("screen_capture", 0.5)
        if noise >= 4.0:
            add("live_action", 2.5, "噪声估计 %.2f（传感器/实拍纹理）" % noise)
        if noise >= 7.0:
            add("live_action", 1.0)
    if repeated:
        add("code_render", 1.0, "重复帧规律：更新率 %s fps < 容器 %s fps" % (upd, fps))
        add("screen_capture", 1.25, "重复帧规律：更新率 %s fps < 容器 %s fps" % (upd, fps))
    elif cadence and cadence.get("ok"):
        add("live_action", 0.5, "帧间更新充分（无重复帧规律）")
    if motion is None:
        pass
    else:
        if motion <= 3.0:
            add("code_render", 0.5)
            add("screen_capture", 0.75)
        if motion >= 4.0 and not rigid:
            add("live_action", 2.0, "动幅 %.2f 且非整镜刚性运动（局部独立运动）" % motion)
        if motion >= 10.0 and not rigid:
            add("live_action", 0.75)
        if motion >= 2.5 and not rigid:
            add("ai_video", 0.75)
    if flat is not None:
        if flat <= 0.30:
            add("live_action", 1.0, "平坦块占比 %.2f（自然画面少纯色块）" % flat)
        if flat <= 0.25:
            add("ai_video", 0.75)
    if noise is not None and noise >= 2.0 and edge is not None and edge < 0.06 \
            and cratio is not None and cratio >= 0.10 and motion is not None \
            and motion >= 2.5 and not rigid:
        add("ai_video", 2.0, "颗粒+平滑渐变+连续非刚性运动（AI 生成弱特征，需人工看帧）")
    if meta_ai_hint:
        add("ai_video", 1.0, meta_ai_hint)
    if motion is not None and motion <= 1.0 and flat is not None and flat >= 0.4 \
            and not still_push:
        # 整镜几乎不动 + 大面积纯色块：信息卡/代码渲染比"录屏"更常见（录屏常带光标/滚动）
        add("code_render", 1.5, "整镜近乎静止且纯色块为主（更像信息卡/代码渲染，而非动态录屏）")
        add("screen_capture", 0.0)

    ranked = sorted([(k, round(S[k], 3)) for k in _KIND_ORDER], key=lambda x: (-x[1], x[0]))
    top_k, top_v = ranked[0]
    second_k, second_v = ranked[1]
    if top_v <= 0.5:
        return dict(base, label="unknown", label_zh=KIND_LABELS["unknown"], confidence=0.15,
                    confidence_level="low", reasons=["特征不足以偏向任何制作方式"],
                    alternatives=[{"label": k, "label_zh": KIND_LABELS[k], "score": v}
                                  for k, v in ranked if v > 0][:3], scores=dict(ranked))
    # AI 只能弱提示：没有明显优势时不把它当结论
    if top_k == "ai_video" and top_v - second_v < 2.5 and second_v > 0:
        top_k, second_k = second_k, "ai_video"
        top_v, second_v = ranked[1][1], ranked[0][1]
        ranked = sorted([(k, S[k]) for k in _KIND_ORDER], key=lambda x: (-x[1], x[0]))
    margin = top_v - second_v
    if top_k == "ai_video":
        level, conf = "low", 0.30
    elif top_v >= 5.0 and margin >= 2.0:
        level, conf = "high", 0.75
    elif top_v >= 3.5 and margin >= 1.0:
        level, conf = "medium", 0.55
    else:
        level, conf = "low", 0.32
    reasons = list(R[top_k])[:6] or ["无明显单项证据，按综合得分取最高"]
    alts = [{"label": k, "label_zh": KIND_LABELS[k], "score": v}
            for k, v in ranked if k != top_k and v > 0][:3]
    return dict(base, label=top_k, label_zh=KIND_LABELS[top_k], confidence=conf,
                confidence_level=level, reasons=reasons, alternatives=alts,
                scores={k: v for k, v in ranked if v > 0})


def classify_global(shots, cadence, info):
    """整片制作方式推断：按镜头时长加权投票 + 全局节奏/元数据线索；输出 ~ 推断对象。"""
    votes = {k: 0.0 for k in _KIND_ORDER}
    conf_w = {"high": 1.0, "medium": 0.75, "low": 0.4}
    for s in shots:
        inf = s.get("inference") or {}
        k = inf.get("label") or "unknown"
        if k not in votes:
            continue
        w = float(s.get("dur") or 0.0) * conf_w.get(inf.get("confidence_level"), 0.4)
        votes[k] += w
    tot = sum(votes.values())
    dist = {k: round(v / tot, 4) for k, v in sorted(votes.items(), key=lambda x: -x[1]) if v > 0} \
        if tot > 0 else {}
    meta_ai = _meta_ai_hint(info)
    reasons = []
    if not dist:
        primary, parts, level, conf = "unknown", [], "low", 0.1
        reasons.append("没有可用的镜头推断（帧分析/抽帧不可用）")
    else:
        ranked = sorted(votes.items(), key=lambda x: -x[1])
        top_k, top_v = ranked[0]
        second_k, second_v = ranked[1] if len(ranked) > 1 else (None, 0.0)
        top_share = top_v / tot
        second_share = second_v / tot
        if top_k == "ai_video" and len(ranked) > 1 and top_share < 0.55 and                 meta_ai == "":
            # AI 无强证据时让位给次高，自己进 alternatives
            reasons.append("AI 生成只有弱特征（置信度上限 low），不单独作结论")
            top_k, second_k = second_k, "ai_video"
            top_share, second_share = second_share, top_share
        if second_share >= 0.30 and top_share < 0.60:
            primary, parts = "mixed", [k for k, v in ranked[:3] if v / tot >= 0.15]
        else:
            primary, parts = top_k, [top_k]
        # 全局置信度不能超过镜头证据本身：高占比但镜头都只是 medium/low 时，
        # 全局最多 medium——避免"所有镜头都拿不准"却输出 high 的虚高置信度。
        top_shots = [s for s in shots if (s.get("inference") or {}).get("label") == top_k]
        avg_conf = _mean([(s.get("inference") or {}).get("confidence") for s in top_shots]) or 0.0
        if top_share >= 0.65:
            level, conf = "medium", 0.55
            if top_share >= 0.8 and avg_conf >= 0.68 and len(top_shots) >= 2:
                level, conf = "high", 0.72
        elif top_share >= 0.45:
            level, conf = "low", 0.38
        else:
            level, conf = "low", 0.25
        if primary == "mixed":
            level, conf = ("medium", 0.45) if top_share >= 0.4 else ("low", 0.32)
        reasons.append("按时长加权：%s 占 %.0f%%（次高 %s %.0f%%）"
                       % (KIND_LABELS[top_k], top_share * 100.0,
                          KIND_LABELS.get(second_k, "-") if second_k else "-",
                          second_share * 100.0))
        if len(parts) > 1:
            reasons.append("多类镜头占比接近（%s）-> 判为混合制作，按镜头分工复刻"
                           % " / ".join("%s %.0f%%" % (KIND_LABELS[k], dist.get(k, 0) * 100.0)
                                        for k in parts))
    if cadence and cadence.get("ok") and cadence.get("repeated_frames"):
        reasons.append("全局重复帧规律：更新率 %s fps（容器 %s fps，中位连续重复 %s 帧）"
                       % (cadence.get("update_fps"), cadence.get("fps"),
                          cadence.get("median_run")))
    elif cadence and cadence.get("ok"):
        reasons.append("全局帧间更新充分（%s fps，无重复帧规律）" % cadence.get("update_fps"))
    if meta_ai:
        reasons.append(meta_ai)
    alts = [{"label": k, "label_zh": KIND_LABELS[k], "share": round(v / tot, 4)}
            for k, v in sorted(votes.items(), key=lambda x: -x[1]) if v > 0 and k != primary][:3] \
        if tot > 0 else []
    return {"heuristic": True, "inferred": True, "primary": primary,
            "primary_zh": KIND_LABELS[primary], "parts": parts,
            "confidence": conf, "confidence_level": level,
            "distribution": dist, "alternatives": alts, "reasons": reasons,
            "note": "制作方式为启发式推断（~），不是鉴定结论；请结合 frames/ 抽样帧人工复核"}


def build_routes(inference):
    """按全局推断生成复刻路线（全部 inferred=True）；主路线在前，多类镜头给混合路线。"""
    primary = (inference or {}).get("primary") or "unknown"
    dist = (inference or {}).get("distribution") or {}
    kinds = []
    if primary == "mixed":
        parts = [k for k in ((inference or {}).get("parts") or []) if k in ROUTES]
        kinds = parts or ["unknown"]
    else:
        kinds = [primary if primary in ROUTES else "unknown"]
        for k, share in sorted(dist.items(), key=lambda x: -x[1]):
            if k in ROUTES and k not in kinds and share >= 0.15:
                kinds.append(k)
    out = []
    if primary == "mixed" or len(kinds) > 1:
        r = dict(ROUTES["mixed"], fit="primary" if primary == "mixed" else "secondary",
                 inferred=True)
        out.append(r)
    for k in kinds:
        r = dict(ROUTES[k], fit="primary" if (primary != "mixed" and k == kinds[0]) else "secondary",
                 inferred=True, kind=k)
        out.append(r)
    if not out:
        out.append(dict(ROUTES["unknown"], fit="primary", inferred=True, kind="unknown"))
    return out


def build_user_assets(inference, info=None):
    """需要用户自己提供的真实素材/授权清单（~ 推断）；明确哪些阻塞复刻。"""
    primary = (inference or {}).get("primary") or "unknown"
    dist = (inference or {}).get("distribution") or {}
    kinds = set()
    if primary == "mixed":
        kinds.update((inference or {}).get("parts") or [])
    else:
        kinds.add(primary)
    for k, share in dist.items():
        if share >= 0.15:
            kinds.add(k)
    assets = []

    def add(need, why, blocking, hint):
        assets.append({"id": "UA-%02d" % (len(assets) + 1), "need": need, "why": why,
                       "blocking": bool(blocking), "source_hint": hint, "inferred": True})

    if "live_action" in kinds:
        add("实拍/授权片源（与参考镜头内容相近）",
            "~推断含实拍镜头：这类画面不能靠代码生成，也不能用 AI 生成冒充实拍",
            True, "用户自有素材 / 公有领域档案 / 授权素材库；每条须写 license_note")
    if "still_motion" in kinds or "static_hold" in kinds:
        add("原始静图 / 图片素材（含授权）",
            "~推断含静图推拉或静态停留镜头：需要原图才能复刻画面内容",
            "still_motion" in kinds, "用户拍摄/设计的原图；注明作者与许可（CC0/CC-BY/自有）")
    if "screen_capture" in kinds:
        add("需录屏的软件/网页与录制权限",
            "~推断含录屏/界面演示镜头：真实操作需要用户录制并确认可公开",
            True, "用户自行录屏；注意账号、水印、隐私信息脱敏")
    if "ai_video" in kinds:
        add("AI 生成素材及其工具/模型来源记录",
            "~推断含 AI 生成画面：本技能默认不调用 AI 视频服务，需用户自行生成并登记来源",
            False, "任选你信任的生成工具；保留生成记录/许可，成片中明确 AI 生成声明")
    if "code_render" in kinds:
        add("品牌 logo / 指定字体 / 配色规范（如有）",
            "~推断为代码渲染画面：若要贴近原片品牌感，需要你提供有授权的品牌资产；"
            "没有就用自绘中性设计，不拷原片素材",
            False, "品牌方可提供的 logo/字体文件与使用规范；不要使用授权不明的字体")
    if (info or {}).get("audio", {}).get("present", True):
        add("配乐/音效的授权或偏好",
            "参考片有音轨；复刻时 BGM/音效需授权或改为 musicgen/sfxkit 程序化生成",
            False, "授权曲库/用户自有音乐（写 license_note），或说明改用程序化配乐")
    if not assets:
        add("（可选）配色/字体参考与音乐偏好",
            "未发现必须由用户提供的画面素材；按复刻路线可直接起步", False, "任意参考说明")
    return assets


# ---------------------------------------------------------------- 证据装配
def build_shot_bounds(cuts, duration, max_shots=40):
    """切点 + 时长 -> 镜头边界；短于 80ms 的碎镜并入前一镜；超 max_shots 截断并计数。"""
    dur = float(duration or 0.0)
    if not (dur > 0):
        raise ValueError("视频时长为 %.3fs（ffprobe 没给出有效时长）：无法拆镜头" % dur)
    cs = sorted({round(float(c), 3) for c in (cuts or [])
                 if 0.08 < float(c) < dur - 0.08})
    bounds = [0.0] + cs + [dur]
    merged = []
    for i in range(len(bounds) - 1):
        st, en = bounds[i], bounds[i + 1]
        if en - st < 0.08:
            if merged:
                merged[-1][1] = en
            continue
        merged.append([st, en])
    total = len(merged)
    truncated_to = 0
    if max_shots and total > int(max_shots):
        truncated_to = total - int(max_shots)
        merged = merged[:int(max_shots)]
    shots = []
    for i, (st, en) in enumerate(merged):
        shots.append({"i": i + 1, "id": "s%02d" % (i + 1),
                      "start": round(st, 3), "end": round(en, 3),
                      "dur": round(en - st, 3)})
    return shots, total, truncated_to


def _weighted_mean(shots, key):
    vals = [(float(s.get(key)), float(s.get("dur") or 0.0)) for s in shots
            if s.get(key) is not None]
    if not vals:
        return None
    tw = sum(w for _v, w in vals)
    if tw <= 0:
        return _round(_mean([v for v, _w in vals]))
    return _round(sum(v * w for v, w in vals) / tw, 4)


def summarize_shots(shots, duration, cuts, cadence):
    """整片实测摘要（全由镜级实测聚合；缺失值不计入均值）。"""
    durs = [float(s["dur"]) for s in shots]
    summary = {
        "duration_s": _round(duration),
        "shot_count": len(shots),
        "cut_count": len(cuts or []),
        "shot_len_s": {"min": _round(min(durs)) if durs else None,
                       "median": _round(_median(durs)),
                       "max": _round(max(durs)) if durs else None,
                       "mean": _round(_mean(durs))},
        "cut_rate_per_min": _round(len(cuts or []) / (duration / 60.0), 2) if duration else None,
        "motion_mean": _weighted_mean(shots, "motion"),
        "motion_max": _round(max([s["motion"] for s in shots if s.get("motion") is not None]))
        if any(s.get("motion") is not None for s in shots) else None,
        "luma_mean": _weighted_mean(shots, "luma"),
        "sat_mean": _weighted_mean(shots, "sat"),
        "edge_density_mean": _weighted_mean(shots, "edge_density"),
        "flat_ratio_mean": _weighted_mean(shots, "flat_ratio"),
        "noise_mean": _weighted_mean(shots, "noise"),
        "color_ratio_mean": _weighted_mean(shots, "color_ratio"),
    }
    if len(shots) >= 2:
        half = max(1, len(shots) // 2)
        head = _mean([s["dur"] for s in shots[:half]]) or 0.0
        tail = _mean([s["dur"] for s in shots[half:]]) or 0.0
        if head > tail * 1.05:
            trend = "前慢后快（越剪越快）"
        elif tail > head * 1.05:
            trend = "前快后慢（镜头变长）"
        else:
            trend = "节奏基本平"
        summary["pacing_trend"] = trend
        summary["head_mean_s"] = _round(head)
        summary["tail_mean_s"] = _round(tail)
    else:
        summary["pacing_trend"] = "镜头不足 2 个，无法比较节奏"
    if cadence:
        summary["cadence"] = {k: cadence.get(k) for k in
                              ("ok", "fps", "update_fps", "repeated_frames",
                               "repeated_ratio", "median_run", "frames", "analyzed_s",
                               "reason")}
    else:
        summary["cadence"] = None
    return summary


def assemble_evidence(info, cuts, frame_res, cadence, *, settings, source_meta,
                      cut_error="", ocr=None, meta_ai_hint=""):
    """把实测结果装配成完整证据对象（可序列化、确定性；无时间戳/绝对路径）。"""
    duration = float(info.get("duration_s") or 0.0)
    cuts = list(cuts or [])
    shots_skel, total_shots, truncated_to = build_shot_bounds(
        cuts, duration, settings.get("max_shots", 40))
    frame_res = frame_res or {"ok": False, "error": "未执行帧分析", "shot_metrics": {},
                              "global_motion": {}, "sample_specs": []}
    sm = frame_res.get("shot_metrics") or {}
    gm = frame_res.get("global_motion") or {}
    # 每镜抽样帧文件名（来自 analyze 计划；帧分析失败时为空）
    sample_files = {}
    for sp in (frame_res.get("sample_specs") or []):
        sample_files.setdefault(int(sp["i"]), []).append(sp["file"])
    frames_ok = 0
    for s in shots_skel:
        m = sm.get(int(s["i"])) or {}
        feats = ("motion", "luma", "sat", "edge_density", "flat_ratio", "color_ratio",
                 "noise", "changed_frac")
        for k in feats:
            s[k] = m.get(k)
        s["motion_max"] = m.get("motion_max")
        s["color_count"] = m.get("color_count")
        s["global_motion"] = gm.get(int(s["i"]))
        s["still_push_suspected"] = bool((gm.get(int(s["i"])) or {}).get("still_push_suspected"))
        s["sample_files"] = sorted(sample_files.get(int(s["i"])) or [])
        s["frames_ok"] = len(s["sample_files"])
        s["degraded"] = not bool(m)
        if not m:
            s["degraded_reason"] = frame_res.get("error") or "该镜没有可用帧指标"
        else:
            frames_ok += 1
        s["inference"] = classify_shot(s, cadence=cadence, meta_ai_hint=meta_ai_hint)
    inference = classify_global(shots_skel, cadence, info)
    routes = build_routes(inference)
    user_assets = build_user_assets(inference, info)
    summary = summarize_shots(shots_skel, duration, cuts, cadence)
    gaps = []
    degraded = [s["i"] for s in shots_skel if s.get("degraded")]
    if degraded:
        gaps.append("抽帧/帧分析降级镜头：%s（指标记 None，未计入均值，推断可能为 unknown）"
                    % ", ".join("#%02d" % i for i in degraded[:20]))
    if cut_error:
        gaps.append("切点检测失败：%s（本包按单镜头评估，切点结果不可用）" % cut_error)
    if frame_res.get("warning"):
        gaps.append("帧分析告警：%s" % frame_res.get("warning"))
    if truncated_to:
        gaps.append("只拆前 %d 个镜头（共 %d 个；另有 %d 个未拆，--max-shots 可调大）"
                    % (len(shots_skel), total_shots, truncated_to))
    if (frame_res.get("frames") or 0) == 0:
        gaps.append("没有解出任何视频帧：本包只能给出时长/切点级证据，推断置信度为 low")
    evidence = {
        "schema": SCHEMA, "generator": GENERATOR, "version": VERSION,
        "source": dict(source_meta, **{k: info.get(k) for k in
                                      ("duration_s", "fps", "width", "height", "aspect",
                                       "rotation", "video_codec", "pix_fmt", "bit_rate",
                                       "nb_frames", "container", "audio", "tags")}),
        "settings": dict(settings),
        "evidence": {
            "cuts": cuts, "cut_count": len(cuts), "cut_error": cut_error or "",
            "total_shots": total_shots, "truncated_shots": truncated_to,
            "analysis_frames": int(frame_res.get("frames") or 0),
            "metrics_available": bool(frame_res.get("ok")),
            "frame_error": frame_res.get("error") or "",
            "cadence": cadence,
            "ocr": ocr,
        },
        "summary": summary,
        "inference": inference,
        "routes": routes,
        "user_assets": user_assets,
        "shots": shots_skel,
        "evidence_gaps": gaps,
        "limitations": list(LIMITATIONS),
    }
    return evidence


# ---------------------------------------------------------------- Markdown 渲染（分层）
def _token_est(text):
    """粗估 token：CJK 约 1 字/token，其它字符约 4 字符/token（与 llmroute 同口径）。"""
    cjk = 0
    other = 0
    for ch in str(text or ""):
        if "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf":
            cjk += 1
        elif not ch.isspace():
            other += 1
    return cjk + int(math.ceil(other / 4.0))


def _shot_row(s):
    inf = s.get("inference") or {}
    gm = s.get("global_motion") or {}
    flags = []
    if s.get("degraded"):
        flags.append("⚠降级")
    if gm.get("still_push_suspected"):
        flags.append("~整镜位移/推拉")
    elif gm.get("rigid"):
        flags.append("~刚性运动")
    if (s.get("motion") is not None) and s["motion"] <= 1.0 and not gm.get("rigid"):
        flags.append("~静止")
    tag = (" · " + "、".join(flags)) if flags else ""
    return "| %02d | %.2f–%.2f | %.2f | %s | %s | %s | %s | ~%s (%s)%s |" % (
        s["i"], s["start"], s["end"], s["dur"], _fmt(s.get("motion"), "%.2f"),
        _fmt(s.get("luma"), "%.1f"), _fmt(s.get("sat"), "%.1f"),
        "%s / %s / %s" % (_fmt(s.get("flat_ratio"), "%.2f"),
                          _fmt(s.get("edge_density"), "%.3f"), _fmt(s.get("noise"), "%.2f")),
        inf.get("label_zh") or "?", inf.get("confidence_level") or "low", tag)


def _l0_card(ev, n_shot_files):
    inf = ev["inference"]
    src = ev["source"]
    sm = ev["summary"]
    routes = ev.get("routes") or []
    assets = ev.get("user_assets") or []
    must = [a for a in assets if a.get("blocking")]
    lines = []
    lines.append("## L0 卡片（先读这一段；约 __TOKENS__ token）")
    lines.append("")
    lines.append("- 来源：`%s` · %.1fs · %sx%s（%s）· %s fps · %d 镜 / %d 切点%s"
                 % (src.get("name") or "?", float(src.get("duration_s") or 0.0),
                    src.get("width"), src.get("height"), src.get("aspect") or "?",
                    _fmt(src.get("fps"), "%g"), sm.get("shot_count") or 0,
                    sm.get("cut_count") or 0,
                    "（只拆前 %d 镜）" % (sm.get("shot_count") or 0)
                    if ev["evidence"].get("truncated_shots") else ""))
    lines.append("- 制作方式（~推断，%s 置信度）：%s `%s`"
                 % (inf.get("confidence_level"), inf.get("primary_zh"), inf.get("primary")))
    why = (inf.get("reasons") or ["-"])[0]
    lines.append("  - 依据（~）：%s" % why)
    if routes:
        r0 = routes[0]
        lines.append("- 复刻路线（~）：`%s` %s（%s）" % (r0.get("id"), r0.get("name"),
                                                      r0.get("pipeline")))
    if assets:
        lines.append("- 需要你提供（~）：%s%s"
                     % ("；".join("%s %s" % (a["id"], a["need"]) for a in assets[:3]),
                        "（其中阻塞项 %d 个）" % len(must) if must else ""))
    gaps = ev.get("evidence_gaps") or []
    lines.append("- 证据缺口：%s" % ("；".join(gaps[:2]) if gaps else "无（抽帧与切点均可用）"))
    lines.append("- 继续读：L1 概览 -> L2 时间线 -> L3 逐镜（`shots/shot-XX.md`，共 %d 篇，按需读）"
                 % n_shot_files)
    lines.append("- 机器可读：`timeline.json`（轻量镜头时间线）、`shots.json`（完整取证）；"
                 "抽样帧在 `frames/`")
    lines.append("")
    lines.append("> `~` = 启发式推断/建议，不是实测；实测数字以 L1/L2 为准。")
    body = "\n".join(lines)
    return body.replace("__TOKENS__", str(_token_est(body)))


def render_reference_md(ev, *, sheet_name="", shot_files=None):
    """REFERENCE.md：L0 卡片 / L1 概览 / L2 时间线 / L3 逐镜索引（确定性，无时间戳）。"""
    src = ev["source"]
    inf = ev["inference"]
    sm = ev["summary"]
    evd = ev["evidence"]
    settings = ev["settings"]
    shot_files = shot_files or {}
    L = []
    L.append("# REFERENCE.md — 参考片拆解包：%s" % (src.get("name") or "?"))
    L.append("")
    L.append("> 生成：refbreak.py v%s（确定性取证 + 启发式推断，不联网）。"
             "阅读顺序 L0 -> L1 -> L2 -> L3（按需）。`~` 表示**推断/建议**，不是实测。"
             % ev.get("version"))
    L.append("")
    L.append(_l0_card(ev, len(shot_files)))
    L.append("")
    L.append("## L1 概览")
    L.append("")
    L.append("### 1.1 实测取证（确定性；可复跑核对）")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("| --- | --- |")
    L.append("| 时长 | %.2fs |" % float(src.get("duration_s") or 0.0))
    L.append("| 分辨率 / 宽高比 | %sx%s（%s）%s |"
             % (src.get("width"), src.get("height"), src.get("aspect") or "?",
                "，旋转 %s°" % src.get("rotation") if src.get("rotation") else ""))
    L.append("| 帧率 / 编码 / 像素格式 | %s fps / %s / %s |"
             % (_fmt(src.get("fps"), "%g"), src.get("video_codec") or "?",
                src.get("pix_fmt") or "?"))
    L.append("| 容器 / 码率 | %s / %s |"
             % (src.get("container") or "?",
                ("%d kbps" % round((src.get("bit_rate") or 0) / 1000.0))
                if src.get("bit_rate") else "-"))
    aud = src.get("audio") or {}
    L.append("| 音频 | %s |" % (
        "%s %sch @%s Hz" % (aud.get("codec") or "?", aud.get("channels") or "?",
                            aud.get("sample_rate") or "?")
        if aud.get("present") else "无音频流"))
    L.append("| 镜头 / 切点 | %d 镜 / %d 切点%s |"
             % (sm.get("shot_count") or 0, sm.get("cut_count") or 0,
                "（切点检测失败：%s）" % evd.get("cut_error")
                if evd.get("cut_error") else ""))
    sl = sm.get("shot_len_s") or {}
    L.append("| 镜头长度 | 最短 %ss / 中位 %ss / 最长 %ss / 均值 %ss |"
             % (_fmt(sl.get("min")), _fmt(sl.get("median")), _fmt(sl.get("max")),
                _fmt(sl.get("mean"))))
    L.append("| 切点密度 / 节奏趋势 | %s 刀/分 / %s |"
             % (_fmt(sm.get("cut_rate_per_min"), "%.2f"), sm.get("pacing_trend") or "-"))
    L.append("| 平均动幅（0-100） | %s（最大 %s） |"
             % (_fmt(sm.get("motion_mean"), "%.2f"), _fmt(sm.get("motion_max"), "%.2f")))
    L.append("| 平均亮度 / 饱和（0-100） | %s / %s |"
             % (_fmt(sm.get("luma_mean"), "%.1f"), _fmt(sm.get("sat_mean"), "%.1f")))
    L.append("| 平坦块占比 / 边缘密度 / 噪声 | %s / %s / %s |"
             % (_fmt(sm.get("flat_ratio_mean"), "%.3f"),
                _fmt(sm.get("edge_density_mean"), "%.4f"),
                _fmt(sm.get("noise_mean"), "%.2f")))
    cad = sm.get("cadence") or {}
    if cad.get("ok"):
        L.append("| 画面更新率 / 重复帧 | %s fps（容器 %s fps）/ %s（中位连续重复 %s 帧） |"
                 % (_fmt(cad.get("update_fps"), "%.2f"), _fmt(cad.get("fps"), "%g"),
                    "有重复帧规律" if cad.get("repeated_frames") else "无明显重复帧",
                    _fmt(cad.get("median_run"), "%.1f")))
    else:
        L.append("| 画面更新率 / 重复帧 | 未测（%s） |" % (cad.get("reason") or "cadence 扫描不可用"))
    L.append("| 帧分析 | %d 帧可用；设置：scene_threshold=%s / analysis_fps=%s / samples=%s / max_shots=%s |"
             % (int(evd.get("analysis_frames") or 0), settings.get("scene_threshold"),
                settings.get("analysis_fps"), settings.get("samples"), settings.get("max_shots")))
    if sheet_name:
        L.append("| 联系表 | `%s` |" % sheet_name)
    L.append("")
    if evd.get("ocr") and evd["ocr"].get("requested"):
        ocr = evd["ocr"]
        if ocr.get("skipped"):
            L.append("> OCR：请求了但**未执行**（%s）——不伪造文字内容。" % ocr.get("reason"))
        else:
            L.append("> OCR（实测，可能误识别；不等同于语义理解）：")
            for t in (ocr.get("texts") or [])[:40]:
                if t.get("ok"):
                    L.append("> - `%s`：%s" % (t.get("file"), t.get("text")))
        L.append("")
    L.append("### 1.2 制作方式推断（启发式 `~`，不是鉴定结论）")
    L.append("")
    L.append("**~ 主推断：%s `%s`（置信度 %s）**"
             % (inf.get("primary_zh"), inf.get("primary"), inf.get("confidence_level")))
    L.append("")
    for r in (inf.get("reasons") or []):
        L.append("- ~ %s" % r)
    if inf.get("alternatives"):
        L.append("- ~ 备选：%s"
                 % "、".join("%s（占比 %.0f%%）" % (a["label_zh"], float(a.get("share") or 0) * 100.0)
                             for a in inf["alternatives"]))
    L.append("")
    L.append("| ~候选制作方式 | 时长加权占比 | 说明 |")
    L.append("| --- | --- | --- |")
    for k, share in (inf.get("distribution") or {}).items():
        L.append("| ~%s（%s） | %.0f%% | %s |"
                 % (KIND_LABELS.get(k, k), k, float(share) * 100.0,
                    ROUTES.get(k, {}).get("name") or "-"))
    L.append("")
    L.append("### 1.3 复刻路线建议（`~`）")
    L.append("")
    L.append("| 路线 | 适配 | 管线 | 做法（~建议） |")
    L.append("| --- | --- | --- | --- |")
    for r in (ev.get("routes") or []):
        L.append("| ~%s %s | %s | %s | %s |"
                 % (r.get("id"), r.get("name"), r.get("fit"), r.get("pipeline"), r.get("how")))
    L.append("")
    for r in (ev.get("routes") or [])[:2]:
        L.append("**~%s %s 的起步命令（按需改参数）：**" % (r.get("id"), r.get("name")))
        L.append("")
        L.append("```bash")
        for st in (r.get("steps") or []):
            L.append(st)
        L.append("```")
        L.append("")
    L.append("### 1.4 user_assets 清单（`~`：需要你提供的真实素材/授权）")
    L.append("")
    L.append("| id | 需要提供 | 为什么 | 阻塞复刻? | 来源建议 |")
    L.append("| --- | --- | --- | --- | --- |")
    for a in (ev.get("user_assets") or []):
        L.append("| ~%s | %s | %s | %s | %s |"
                 % (a.get("id"), a.get("need"), a.get("why"),
                    "是" if a.get("blocking") else "否", a.get("source_hint")))
    L.append("")
    L.append("### 1.5 观测与推断的口径")
    L.append("")
    L.append("- **实测（无 `~`）**：L1.1 与 L2 的时长/动幅/亮度/饱和/平坦块/边缘/噪声/更新率、"
             "切点、相位相关 coherence/残差——由 ffprobe/ffmpeg+固定公式算出，同一输入逐字节一致。")
    L.append("- **推断（带 `~`）**：1.2 制作方式、1.3 复刻路线、1.4 user_assets、L2 的 `~类型` 与 `~备注`"
             "——由启发式阈值/规则给出，只作方向建议，需人工看 `frames/` 复核。")
    L.append("- **未执行（skipped）**：OCR/VLM 未启用或失败时明说未执行，不生成替代结论。")
    L.append("")
    L.append("### 1.6 证据缺口")
    L.append("")
    if ev.get("evidence_gaps"):
        for g in ev["evidence_gaps"]:
            L.append("- %s" % g)
    else:
        L.append("- 无（切点、抽样帧与帧分析均可用）")
    L.append("")
    L.append("### 1.7 局限（交付时请一并转述）")
    L.append("")
    for x in (ev.get("limitations") or []):
        L.append("- %s" % x)
    L.append("")
    L.append("## L2 镜头时间线（每镜一行；~ 列为推断）")
    L.append("")
    L.append("| # | 起–止 (s) | 时长s | 动幅 | 亮度 | 饱和 | 平坦/边缘/噪声 | 推断制作方式(~) |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for s in (ev.get("shots") or []):
        L.append(_shot_row(s))
    L.append("")
    L.append("> 备注：`动幅` 为 0-100 的缩略灰度帧间平均绝对差（抽样时刻间）；`亮度/饱和` 为 0-100；"
             "`平坦/边缘/噪声` 为 8x8 纯色块占比 / Sobel 边缘像素占比 / Immerkær 噪声估计。"
             "缺失值显示 `-`（抽帧降级，不冒充 0）。")
    L.append("")
    L.append("## L3 逐镜明细（按需读；每镜一个文件，含证据/推断理由/抽样帧）")
    L.append("")
    for s in (ev.get("shots") or []):
        f = shot_files.get(int(s["i"]))
        inf_s = s.get("inference") or {}
        L.append("- [%s](%s) — %.2f–%.2fs · ~%s（%s）%s"
                 % ("shot-%02d" % s["i"], f or ("shots/shot-%02d.md" % s["i"]),
                    s["start"], s["end"], inf_s.get("label_zh"),
                    inf_s.get("confidence_level"),
                    " · ⚠降级" if s.get("degraded") else ""))
    L.append("")
    L.append("---")
    L.append("*本包由 `<SKILL_DIR>/scripts/refbreak.py` 生成；方法见 "
             "`references/reference-remake.md`。*")
    L.append("")
    return "\n".join(L)


def render_shot_md(shot, source, settings=None):
    """L3 单镜明细：实测指标 + 抽样帧 + 推断理由（~）+ 人工核对提示。"""
    inf = shot.get("inference") or {}
    gm = shot.get("global_motion")
    L = []
    L.append("# shot-%02d（%s）— %.2f–%.2fs（%.2fs）" % (shot["i"], shot.get("id"),
                                                       shot["start"], shot["end"], shot["dur"]))
    L.append("")
    L.append("> 来源：`%s`；`~` 行为启发式推断，不是实测。" % (source.get("name") or "?"))
    L.append("")
    L.append("## 实测指标")
    L.append("")
    L.append("| 指标 | 值 | 说明 |")
    L.append("| --- | --- | --- |")
    L.append("| 起–止 / 时长 | %.2f–%.2fs / %.2fs | scene 切点 + ffprobe 时长 |"
             % (shot["start"], shot["end"], shot["dur"]))
    L.append("| 动幅 (0-100) | %s | 抽样帧间缩略灰度平均绝对差；缺失=不可测 |"
             % _fmt(shot.get("motion"), "%.2f"))
    L.append("| 动幅峰值 | %s | 帧分析中该镜最大相邻帧差 |" % _fmt(shot.get("motion_max"), "%.2f"))
    L.append("| 亮度 / 饱和 (0-100) | %s / %s | 抽样帧均值 |"
             % (_fmt(shot.get("luma"), "%.1f"), _fmt(shot.get("sat"), "%.1f")))
    L.append("| 平坦块占比 | %s | 8x8 灰度极差 < 6 的块占比 |"
             % _fmt(shot.get("flat_ratio"), "%.3f"))
    L.append("| 边缘密度 | %s | \\|∇gray\\| > 24 的像素占比 |"
             % _fmt(shot.get("edge_density"), "%.4f"))
    L.append("| 颜色丰富度 | %s 色（量化占比 %s） | RGB 高 4bit 量化后的不同颜色数 |"
             % (shot.get("color_count") if shot.get("color_count") is not None else "-",
                _fmt(shot.get("color_ratio"), "%.3f")))
    L.append("| 噪声估计 | %s | Immerkær 3x3 拉普拉斯核（0-255 尺度） |"
             % _fmt(shot.get("noise"), "%.2f"))
    L.append("| 像素变化占比 | %s | 相邻帧 \\|Δ\\| > 8 的像素比例 |"
             % _fmt(shot.get("changed_frac"), "%.3f"))
    if gm:
        L.append("| 镜内相位相关 | coherence=%s，残差=%s，原始帧差=%s，均值位移=(dx=%s, dy=%s) | "
                 "coherence 高且残差远小于帧差 -> 整镜刚性运动（静图推拉/平稳运镜） |"
                 % (_fmt(gm.get("coherence"), "%.3f"), _fmt(gm.get("residual"), "%.2f"),
                    _fmt(gm.get("raw_diff"), "%.2f"), _fmt(gm.get("mean_dx"), "%.2f"),
                    _fmt(gm.get("mean_dy"), "%.2f")))
        L.append("| 整镜刚性运动 / 静图推拉疑似 | %s / %s | 启发式：coherence>=0.25 且 "
                 "残差 < max(1.6, 0.55×帧差) |"
                 % ("是" if gm.get("rigid") else "否",
                    "是" if gm.get("still_push_suspected") else "否"))
    else:
        L.append("| 镜内相位相关 | - | 抽样帧不足或帧分析降级，未计算 |")
    L.append("")
    if shot.get("sample_files"):
        L.append("## 抽样帧（证据）")
        L.append("")
        for fn in shot["sample_files"]:
            L.append("- [`frames/%s`](../frames/%s)" % (fn, fn))
        L.append("")
    else:
        L.append("## 抽样帧")
        L.append("")
        L.append("- 无（该镜抽帧/帧分析降级，见证据缺口）")
        L.append("")
    L.append("## ~ 制作方式推断（启发式）")
    L.append("")
    L.append("- ~ 结论：**%s**（`%s`，置信度 %s / %s）"
             % (inf.get("label_zh"), inf.get("label"), inf.get("confidence_level"),
                inf.get("confidence")))
    for r in (inf.get("reasons") or []):
        L.append("- ~ 依据：%s" % r)
    if inf.get("alternatives"):
        L.append("- ~ 备选：%s"
                 % "、".join("%s（得分 %s）" % (a["label_zh"], a["score"])
                             for a in inf["alternatives"]))
    if shot.get("degraded"):
        L.append("- ⚠ 该镜指标降级（%s）：推断可能为 unknown，不要当实测结论。"
                 % (shot.get("degraded_reason") or "抽帧失败"))
    L.append("")
    L.append("## 人工核对提示")
    L.append("")
    L.append("- 看 `frames/` 抽样帧：是实拍纹理/人物运动，还是纯色块+文字，还是界面操作？")
    L.append("- 若与推断不符：以人看到的为准，在 `work/ref/REFERENCE.md` L1 记录修正后的制作方式。")
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------- 输出与编排
def write_sheet(shot_files, out_png, cols=4, thumb_w=420, max_items=40):
    """抽样帧联系表（每镜取第 1 张抽样帧）；无可用帧返回 ""。"""
    try:
        from PIL import Image                               # noqa: PLC0415
    except Exception:                                       # noqa: BLE001
        return ""
    picks = []
    for s in (shot_files or [])[:max_items]:
        files = s.get("files") or []
        if files and os.path.isfile(files[0]):
            picks.append(files[0])
    if not picks:
        return ""
    try:
        ims = []
        for p in picks:
            im = Image.open(p).convert("RGB")
            w = int(thumb_w)
            h = max(1, int(round(im.height * w / float(im.width))))
            ims.append(im.resize((w, h), Image.BILINEAR))
        cell_w, cell_h = ims[0].size
        rows = (len(ims) + cols - 1) // cols
        pad = 8
        sheet = Image.new("RGB", (cols * cell_w + (cols + 1) * pad,
                                  rows * cell_h + (rows + 1) * pad), (24, 24, 24))
        for k, im in enumerate(ims):
            r, c = divmod(k, cols)
            sheet.paste(im, (pad + c * (cell_w + pad), pad + r * (cell_h + pad)))
        d = os.path.dirname(os.path.abspath(out_png))
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = out_png + ".part.png"
        sheet.save(tmp, "PNG")
        os.replace(tmp, out_png)
        return out_png
    except Exception:                                       # noqa: BLE001
        return ""


def timeline_payload(ev):
    """timeline.json：轻量镜头时间线（供 footage/剪辑表/设计读取；不含推断理由长文）。"""
    src = ev["source"]
    inf = ev["inference"]
    return {
        "schema": SCHEMA, "generator": GENERATOR, "version": ev.get("version"),
        "source": {k: src.get(k) for k in ("name", "bytes", "sha256", "duration_s",
                                           "fps", "width", "height", "aspect")},
        "cuts": ev["evidence"].get("cuts") or [],
        "settings": ev.get("settings") or {},
        "shots": [{
            "i": s["i"], "id": s["id"], "start": s["start"], "end": s["end"],
            "dur": s["dur"], "motion": s.get("motion"), "luma": s.get("luma"),
            "sat": s.get("sat"), "edge_density": s.get("edge_density"),
            "flat_ratio": s.get("flat_ratio"), "noise": s.get("noise"),
            "still_push_suspected": bool(s.get("still_push_suspected")),
            "degraded": bool(s.get("degraded")),
            "kind_inferred": (s.get("inference") or {}).get("label"),
            "confidence_level": (s.get("inference") or {}).get("confidence_level"),
        } for s in (ev.get("shots") or [])],
        "inference": {"heuristic": True, "inferred": True,
                      "primary": inf.get("primary"), "primary_zh": inf.get("primary_zh"),
                      "parts": inf.get("parts"), "confidence": inf.get("confidence"),
                      "confidence_level": inf.get("confidence_level"),
                      "distribution": inf.get("distribution")},
        "routes": [{"id": r.get("id"), "name": r.get("name"), "pipeline": r.get("pipeline"),
                    "fit": r.get("fit"), "inferred": True}
                   for r in (ev.get("routes") or [])],
        "user_assets": [{"id": a.get("id"), "need": a.get("need"),
                         "blocking": a.get("blocking"), "inferred": True}
                        for a in (ev.get("user_assets") or [])],
        "evidence_gaps": ev.get("evidence_gaps") or [],
        "ref": "REFERENCE.md", "shotsDetail": "shots.json",
    }


def write_outputs(ev, outdir):
    """写 REFERENCE.md / timeline.json / shots.json / shots/shot-XX.md；返回文件清单。"""
    outdir = os.path.abspath(outdir)
    shots_dir = os.path.join(outdir, "shots")
    os.makedirs(shots_dir, exist_ok=True)
    written = []
    shot_files = {}
    for s in (ev.get("shots") or []):
        fname = "shot-%02d.md" % int(s["i"])
        shot_files[int(s["i"])] = "shots/" + fname
        _atomic_write(os.path.join(shots_dir, fname), render_shot_md(s, ev["source"], ev.get("settings")))
        written.append(os.path.join(shots_dir, fname))
    # 清理上一轮遗留、这次不再使用的逐镜文件（只动本模块命名模式）
    keep = {"shot-%02d.md" % int(i) for i in shot_files}
    try:
        for n in os.listdir(shots_dir):
            if re.match(r"^shot-\d+\.md$", n) and n not in keep:
                try:
                    os.remove(os.path.join(shots_dir, n))
                except OSError:
                    pass
    except OSError:
        pass
    sheet_name = "sheet.png" if os.path.isfile(os.path.join(outdir, "sheet.png")) else ""
    ref_path = os.path.join(outdir, "REFERENCE.md")
    _atomic_write(ref_path, render_reference_md(ev, sheet_name=sheet_name, shot_files=shot_files))
    tl_path = os.path.join(outdir, "timeline.json")
    _atomic_json(tl_path, timeline_payload(ev))
    sh_path = os.path.join(outdir, "shots.json")
    _atomic_json(sh_path, ev)
    written = [ref_path, tl_path, sh_path] + written
    return {"outdir": outdir, "ref": ref_path, "timeline": tl_path, "shots": sh_path,
            "shot_files": shot_files, "written": written}


def build_evidence(video, outdir, *, scene_threshold=0.35, analysis_fps=6.0, samples=3,
                   max_shots=40, ocr=False, tools=None, timeout=SCENE_TIMEOUT):
    """完整取证流水线（供 CLI 与自测复用）：返回 (ev, err, err_msg)。

    err 取值：""(成功) / "input_missing" / "ffmpeg_missing" / "ffprobe_missing" /
    "probe_failed" / "bad_duration" / "no_evidence"。
    """
    video = os.path.abspath(str(video))
    if not os.path.isfile(video):
        return None, "input_missing", "参考片不存在：%s" % video
    tools = tools or find_tools()
    missing = [n for n in ("ffmpeg", "ffprobe") if not tools.get(n)]
    if missing:
        return None, ("ffmpeg_missing" if "ffmpeg" in missing else "ffprobe_missing"), \
            _missing_tool_msg(missing)
    ffmpeg, ffprobe = tools["ffmpeg"], tools["ffprobe"]
    info, perr = probe_video(ffprobe, video)
    if info is None:
        return None, "probe_failed", perr or "ffprobe 无法解析视频"
    duration = float(info.get("duration_s") or 0.0)
    if not (duration > 0.2):
        return None, "bad_duration", "视频时长 %.3fs（过短或 ffprobe 未给出有效时长），无法拆片" % duration
    os.makedirs(outdir, exist_ok=True)
    cuts, cut_err = detect_cuts(ffmpeg, video, threshold=scene_threshold, timeout=timeout)
    try:
        skel, _total, _trunc = build_shot_bounds(cuts, duration, int(max_shots))
    except ValueError as exc:
        return None, "bad_duration", str(exc)
    frames_dir = os.path.join(outdir, "frames")
    frame_res = analyze_frames(ffmpeg, video, skel, frames_dir,
                               analysis_fps=analysis_fps, samples=samples,
                               write_frames=True, timeout=timeout)
    if not frame_res.get("ok") and cut_err and not cuts:
        # 切点与帧分析都失败 -> 没有任何可用证据，不产出"看起来成功"的空报告
        return None, "no_evidence", "帧分析与切点检测都失败：%s / %s" % (
            frame_res.get("error"), cut_err)
    fps = float(info.get("fps") or 30.0)
    cadence = cadence_scan(ffmpeg, video, duration, fps)
    ocr_res = None
    if ocr:
        tesseract = shutil.which("tesseract")
        firsts = []
        for sp in (frame_res.get("sample_specs") or []):
            fp = os.path.join(frames_dir, sp["file"])
            if os.path.isfile(fp) and sp["k"] == 0 and len(firsts) < 24:
                firsts.append(fp)
        ocr_res = ocr_frames(tesseract, firsts)
    try:
        size = os.path.getsize(video)
        sha = _sha256_file(video)
    except OSError as exc:
        return None, "probe_failed", "读不了参考片：%s" % exc
    source_meta = {"name": os.path.basename(video), "bytes": int(size), "sha256": sha}
    settings = {"scene_threshold": round(float(scene_threshold), 3),
                "analysis_fps": float(analysis_fps), "samples": int(samples),
                "max_shots": int(max_shots), "ocr": bool(ocr)}
    meta_ai = _meta_ai_hint(info)
    ev = assemble_evidence(info, cuts, frame_res, cadence, settings=settings,
                           source_meta=source_meta, cut_error=cut_err, ocr=ocr_res,
                           meta_ai_hint=meta_ai)
    # 联系表：每镜第一张抽样帧
    for s in ev.get("shots") or []:
        s["_frame_paths"] = [os.path.join(frames_dir, f) for f in (s.get("sample_files") or [])]
    sheet = write_sheet([{"i": s["i"], "files": s.get("_frame_paths") or []}
                         for s in (ev.get("shots") or [])],
                        os.path.join(outdir, "sheet.png"))
    for s in ev.get("shots") or []:
        s.pop("_frame_paths", None)
    ev["evidence"]["sheet"] = os.path.basename(sheet) if sheet else ""
    return ev, "", ""


# ---------------------------------------------------------------- CLI
def _summary(ev, paths):
    inf = ev["inference"]
    return {"ok": True, "outdir": paths["outdir"], "ref": paths["ref"],
            "timeline": paths["timeline"], "shots": paths["shots"],
            "source": {"name": ev["source"]["name"], "sha256": ev["source"]["sha256"],
                       "duration_s": ev["source"]["duration_s"]},
            "shot_count": ev["summary"]["shot_count"],
            "cuts": ev["summary"]["cut_count"],
            "inference": {"primary": inf["primary"], "primary_zh": inf["primary_zh"],
                          "confidence_level": inf["confidence_level"],
                          "heuristic": True, "inferred": True},
            "routes": [{"id": r["id"], "name": r["name"], "fit": r["fit"]}
                       for r in ev["routes"]],
            "user_assets": [{"id": a["id"], "need": a["need"], "blocking": a["blocking"]}
                            for a in ev["user_assets"]],
            "degraded_shots": [s["i"] for s in ev["shots"] if s.get("degraded")],
            "evidence_gaps": ev.get("evidence_gaps") or []}


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="参考片逆向：确定性取证 + 启发式推断 -> work/ref/REFERENCE.md 分层拆片包")
    ap.add_argument("--video", required=True, help="参考片路径（本地文件，不联网）")
    ap.add_argument("--work", default=DEFAULT_WORK,
                    help="工作目录；--out 未给时产物写到 <work>/ref（默认 work/ref）")
    ap.add_argument("--out", default="", help="输出目录（默认 <work>/ref）")
    ap.add_argument("--probe", action="store_true", help="只看元数据（需要 ffprobe），不产出任何文件")
    ap.add_argument("--json", action="store_true", help="stdout 只输出机读 JSON")
    ap.add_argument("--scene-threshold", type=float, default=0.35,
                    help="scene 切点阈值 0.05–0.95（越小越敏感；默认 0.35）")
    ap.add_argument("--analysis-fps", type=float, default=6.0,
                    help="帧分析采样帧率（默认 6；越高越准但越慢）")
    ap.add_argument("--samples", type=int, default=3, help="每镜抽样帧数 1–5（默认 3）")
    ap.add_argument("--max-shots", type=int, default=40, help="最多拆多少个镜头（默认 40）")
    ap.add_argument("--ocr", action="store_true",
                    help="可选 OCR：仅在 PATH 有 tesseract 时执行；缺了记 skipped")
    ap.add_argument("--scene-timeout", type=int, default=SCENE_TIMEOUT,
                    help="scene 检测/帧分析超时秒数（默认 %d）" % SCENE_TIMEOUT)
    a = ap.parse_args(argv)

    video = os.path.abspath(a.video)
    if not os.path.isfile(video):
        msg = "参考片不存在：%s" % video
        if a.json:
            print(json.dumps({"ok": False, "error": "input_missing", "message": msg},
                             ensure_ascii=False))
        print("[缺失] %s" % msg, file=sys.stderr)
        return 2
    if a.probe:
        tools = find_tools()
        if not tools.get("ffprobe"):
            msg = _missing_tool_msg(["ffprobe"])
            if a.json:
                print(json.dumps({"ok": False, "error": "ffprobe_missing", "message": msg},
                                 ensure_ascii=False))
            print("[缺失] %s" % msg, file=sys.stderr)
            return 2
        info, err = probe_video(tools["ffprobe"], video)
        if info is None:
            if a.json:
                print(json.dumps({"ok": False, "error": "probe_failed", "message": err},
                                 ensure_ascii=False))
            print("[失败] %s" % err, file=sys.stderr)
            return 2
        payload = {"ok": True, "probe": info, "source": {"name": os.path.basename(video)}}
        if a.json:
            print(json.dumps(payload, ensure_ascii=False, indent=1))
        else:
            print("参考片: %s" % os.path.basename(video))
            print("  %.2fs · %sx%s（%s）· %s fps · %s/%s · 音频: %s"
                  % (float(info.get("duration_s") or 0), info.get("width"), info.get("height"),
                     info.get("aspect"), _fmt(info.get("fps"), "%g"),
                     info.get("video_codec"), info.get("pix_fmt"),
                     info["audio"]["codec"] if info["audio"]["present"] else "无"))
        return 0

    outdir = os.path.abspath(a.out or os.path.join(a.work, REF_DIRNAME))
    samples = max(1, min(5, int(a.samples)))
    afps = max(1.0, min(15.0, float(a.analysis_fps)))
    max_shots = max(1, int(a.max_shots))
    ev, err, err_msg = build_evidence(
        video, outdir, scene_threshold=a.scene_threshold, analysis_fps=afps,
        samples=samples, max_shots=max_shots, ocr=bool(a.ocr), timeout=int(a.scene_timeout))
    if ev is None:
        if a.json:
            print(json.dumps({"ok": False, "error": err, "message": err_msg},
                             ensure_ascii=False))
        print("[失败] %s" % err_msg, file=sys.stderr if a.json else sys.stdout)
        return 2
    paths = write_outputs(ev, outdir)
    summ = _summary(ev, paths)
    if a.json:
        print(json.dumps(summ, ensure_ascii=False, indent=1))
        for gap in (ev.get("evidence_gaps") or []):
            print("[WARN] %s" % gap, file=sys.stderr)
        return 0
    print("参考片: %s (%.2fs, %sx%s, %s fps)"
          % (ev["source"]["name"], float(ev["source"]["duration_s"] or 0),
             ev["source"].get("width"), ev["source"].get("height"),
             _fmt(ev["source"].get("fps"), "%g")))
    print("镜头: %d 个（切点 %d 个）-> %s"
          % (ev["summary"]["shot_count"], ev["summary"]["cut_count"], paths["ref"]))
    inf = ev["inference"]
    print("制作方式（~推断，%s 置信度）: %s [%s]"
          % (inf["confidence_level"], inf["primary_zh"], inf["primary"]))
    for r in (inf.get("reasons") or [])[:3]:
        print("  ~ %s" % r)
    print("复刻路线（~）: %s" % "；".join("%s %s" % (r["id"], r["name"]) for r in ev["routes"][:2]))
    print("需要你提供（~）: %s"
          % "；".join("%s %s%s" % (x["id"], x["need"], "（阻塞）" if x["blocking"] else "")
                     for x in ev["user_assets"][:4]))
    for gap in (ev.get("evidence_gaps") or []):
        print("[WARN] %s" % gap)
    print("产物: %s | %s | %s | shots/*.md"
          % (paths["ref"], paths["timeline"], paths["shots"]))
    print("下一步: 先读 REFERENCE.md 的 L0 卡片；按 L1 选路线，L2/L3 按需读（~ 为推断，先看帧复核）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
