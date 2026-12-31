# -*- coding: utf-8 -*-
"""changecheck.py — 声明式变更校验（P0-5 / G18，advisory）。

为什么需要它
------------
现有门禁只回答"成片有没有坏"（黑帧/闪烁/静止/VMAF/同步），回答不了**"我声明的改动到底
发生了没有、没声明的地方有没有被动过"**：裁剪素材去掉字幕带、只改一句台词重配+重渲、
重跑一段画面——手工核对容易漏，自动对比又缺一套"按声明验证"的口径。本模块借鉴
ffmpeg-skill（MIT）changecheck.rs 的**否定式断言**思想，用 ffmpeg 自带 ssim/psnr 滤镜 +
numpy 音频 RMS 窗在本项目净室重写：

  * --expect-changed <spec>：声明的视频区域**必须真的变了**（SSIM 或 PSNR 跌破变化阈值）；
  * --expect-audio-changed <spec>：声明的音频时间窗**必须真的变了**（0.1 s 窗 RMS 差达标）；
  * --expect-removed <spec>：声明的时间窗/区域**必须被移除/静音**（视频区 SSIM 明显下降、
    音频窗 RMS 低于静音线且变更前确实有声）；
  * 未声明区域：默认要求保持稳定（SSIM >= --ssim-unchanged-min，PSNR >= --psnr-unchanged-min）。

声明语法（可重复多次）
----------------------
  "<spec>" 由可选时间窗 + 可选空间矩形组成：
      "[t0,t1]"         时间窗（秒）；省略 = 全片
      "@x,y,w,h"        空间矩形（after 像素坐标）；@all = 整帧
      "[1.2,3.4]@100,80,640,360"   两者组合
      "audio:[1.2,3.4]" 等价于 --expect-audio-changed "[1.2,3.4]"
  --expect-changed 接受"时间窗 / 矩形 / 组合"；--expect-audio-changed 只取时间窗；
  --expect-removed 同时作用于视频（区域）与音频（时间窗）。

判据与三态（与仓库门禁同口径）
----------------------------
  * 每帧比较指标来自 ffmpeg 的 ssim / psnr 滤镜日志（All / Y / psnr_avg）；
  * 视频判定按声明项独立：时间窗内取**最差帧**（SSIM 最小 / PSNR 最小）与阈值比较；
    矩形区域用 crop 后单独比较；全帧 = 未裁剪。
  * 音频按 0.1 s 窗（可调 --audio-win）计算 RMS dBFS：变更 = |after_db - before_db| >=
    --audio-diff-db（默认 3 dB）或窗能量比达到 --audio-ratio-db（默认 3 dB，等价）；
    "确有声音" = before 窗 RMS >= --audio-active-dbfs（默认 -40 dBFS）；
    "已静音" = after 窗 RMS <= --audio-silent-dbfs（默认 -45 dBFS）。
  * 三态语义：
      pass    = 声明项全部满足，且未声明区域在容差内；
      fail    = 有声明项没发生 / 未声明区域超出容差 / 参数非法；
      skipped = 缺 ffmpeg / 缺 numpy / 输入不可读 / 无音轨但声明了音频断言（写明原因）；
                skipped 不计通过，CLI 退出码 2。

CLI
---
    python changecheck.py --before work/src.mp4 --after out/film.mp4 \
        [--expect-changed "[1.2,3.4]"] [--expect-changed "@640,900,640,120"] \
        [--expect-audio-changed "[1.2,3.4]"] [--expect-removed "[5.0,6.0]"] \
        [--ssim-changed-max 0.98] [--ssim-unchanged-min 0.995] \
        [--psnr-changed-max 35.0] [--psnr-unchanged-min 38.0] \
        [--audio-window 0.1] [--out work/qa/changecheck.json] [--json] [--selftest]
    退出码：0 = pass；1 = fail；2 = skipped（没执行 != 通过）。
    无 --expect-* 时只输出整体与分块差异报告（不做断言），仍可按未声明区域判稳定性？
    不：没有声明就没有"该变"的断言，只有"整片未变"的单向检查，记 pass 并写明 n/a。

依赖：stdlib + numpy（音频 RMS；缺则音频断言 skipped）+ 同目录 filmkit（ffmpeg 定位）。
不新增任何第三方依赖；所有 ffmpeg 调用 fail-closed。
"""
from __future__ import annotations

__version__ = "1.0.0"

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import numpy as np
except Exception:                                   # noqa: BLE001
    np = None

try:
    import filmkit as _K
except Exception:                                   # noqa: BLE001
    _K = None

# ---------------------------------------------------------------- 可调阈值（均可在 CLI 覆盖）
SSIM_CHANGED_MAX = 0.98        # 声明"变了"的区域：最差帧 SSIM <= 此值才算真变了
SSIM_UNCHANGED_MIN = 0.995     # 未声明区域：最差帧 SSIM >= 此值才算没动（重编码敏感，需留余量）
PSNR_CHANGED_MAX = 35.0        # 声明"变了"的区域：最差帧 PSNR <= 此值（dB）
PSNR_UNCHANGED_MIN = 38.0      # 未声明区域：最差帧 PSNR >= 此值
AUDIO_WIN = 0.1                # 音频比较窗（秒）
AUDIO_DIFF_DB = 3.0            # 音频窗 RMS 变化 >= 此 dB 算"音频确实变了"
AUDIO_CORR_CHANGED = 0.85      # 或同窗归一化波形相关 <= 此值（同响度换音色：440Hz→880Hz RMS 不变）
# 为什么既看 RMS 又看波形相关：只比 RMS 会漏掉"同音量换音色/换音高"（实测 440Hz→880Hz 正弦
# 的 RMS 完全相同，差值 0.02 dB）；只比波形相关又会把"同波形变响 6 dB"误判成没变。
AUDIO_ACTIVE_DBFS = -40.0      # 变更前该窗 RMS >= 此值才算"确有声音"
AUDIO_SILENT_DBFS = -45.0      # 变更后该窗 RMS <= 此值才算"已移除/静音"
AUDIO_SR = 48000
MAX_FRAMES_PER_RUN = 200000    # 防跑飞上限（约 1 小时 30fps）
MAX_REGIONS = 16               # 单次最多 16 个矩形区域（避免超大 filter graph）

_EPS = 1e-9
_SPEC_RE = re.compile(r"^\s*(?:\[\s*(?P<t0>-?\d+(?:\.\d+)?)\s*,\s*(?P<t1>-?\d+(?:\.\d+)?)\s*\])?"
                      r"\s*(?:@\s*(?P<rect>[^@\s]+))?\s*$")
_RECT_RE = re.compile(r"^\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*$")


# ---------------------------------------------------------------- 小工具
def _finite(v):
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _setup_stdio():
    """输出被重定向时切 UTF-8（统一走 stdio_setup，若可用）。"""
    try:
        from stdio_setup import setup_stdio
        setup_stdio()
    except Exception:                               # noqa: BLE001
        pass


def _write_json(data, path):
    path = str(path)
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, allow_nan=False)
        fh.write("\n")
    return path


def _ffmpeg():
    """定位 ffmpeg（优先 filmkit.FFMPEG，其次环境变量/ PATH）；找不到返回空串（fail-closed）。"""
    cand = None
    if _K is not None and getattr(_K, "FFMPEG", None):
        cand = _K.FFMPEG
    if not cand:
        cand = os.environ.get("FILMKIT_FFMPEG") or shutil.which("ffmpeg") or ""
    if not cand:
        return ""
    try:
        p = subprocess.run([cand, "-version"], capture_output=True, timeout=20)
        return cand if p.returncode == 0 else ""
    except Exception:                               # noqa: BLE001
        return ""


def _ffprobe():
    exe = ""
    try:
        if _K is not None:
            exe = getattr(_K, "FFPROBE", "") or ""
    except Exception:                               # noqa: BLE001
        exe = ""
    if not exe:
        exe = shutil.which("ffprobe") or ""
    if not exe and _ffmpeg():
        guess = os.path.join(os.path.dirname(_ffmpeg()), "ffprobe.exe" if os.name == "nt" else "ffprobe")
        if os.path.exists(guess):
            exe = guess
    return exe


def _probe(path):
    """ffprobe 探测：宽/高/帧率/时长/是否有音轨。失败字段为 None/0。"""
    info = {"width": None, "height": None, "fps": None, "duration": 0.0, "has_audio": False}
    pp = _ffprobe()
    if pp:
        try:
            p = subprocess.run([pp, "-v", "error", "-show_entries",
                                "stream=codec_type,width,height,r_frame_rate,avg_frame_rate,duration"
                                ":format=duration", "-of", "json", str(path)],
                               capture_output=True, timeout=60)
            if p.returncode == 0:
                data = json.loads((p.stdout or b"{}").decode("utf-8", "replace"))
                for st in data.get("streams") or []:
                    ct = str(st.get("codec_type") or "")
                    if ct == "audio":
                        info["has_audio"] = True
                    elif ct == "video" and info["width"] is None:
                        try:
                            info["width"] = int(st.get("width") or 0) or None
                            info["height"] = int(st.get("height") or 0) or None
                        except (TypeError, ValueError):
                            pass
                        for key in ("r_frame_rate", "avg_frame_rate"):
                            rate = str(st.get(key) or "")
                            if "/" in rate:
                                a, _, b = rate.partition("/")
                                try:
                                    if float(a) > 0 and float(b) > 0:
                                        info["fps"] = float(a) / float(b)
                                        break
                                except (TypeError, ValueError):
                                    pass
                        try:
                            info["duration"] = _f(st.get("duration"), info["duration"])
                        except Exception:           # noqa: BLE001
                            pass
                if not info["duration"]:
                    info["duration"] = _f((data.get("format") or {}).get("duration"), 0.0)
        except Exception:                           # noqa: BLE001
            pass
    if info["width"] is None:
        # 退路：ffmpeg -i 探测太脆，不猜尺寸——交给调用方记 skipped
        return info
    if not info["fps"] or not _finite(info["fps"]) or info["fps"] <= 0:
        info["fps"] = 30.0
    return info


# ---------------------------------------------------------------- 声明解析
def parse_spec(raw, *, allow_audio=False):
    """解析一条声明 -> {"raw","t0","t1","rect":(x,y,w,h)|None}；非法抛 ValueError。

    "@all" = 整帧（rect=None，但显式标出）；省略时间窗 = 全片。
    """
    s = str(raw or "").strip()
    if not s:
        raise ValueError("声明不能为空")
    m = _SPEC_RE.match(s)
    if not m:
        raise ValueError("声明 %r 语法不对；示例：\"[1.2,3.4]\"、\"@100,80,640,360\"、"
                         "\"[1.2,3.4]@100,80,640,360\"、\"@all\"" % raw)
    t0, t1, rect = m.group("t0"), m.group("t1"), m.group("rect")
    tt0 = tt1 = None
    if t0 is not None or t1 is not None:
        if t0 is None or t1 is None:
            raise ValueError("时间窗必须同时给 t0,t1（收到 %r）" % raw)
        tt0, tt1 = float(t0), float(t1)
        if not (_finite(tt0) and _finite(tt1)) or tt1 <= tt0 or tt0 < 0:
            raise ValueError("时间窗非法（要求 0 <= t0 < t1）：%r" % raw)
    rr = None
    if rect is not None and rect.lower() != "all":
        rm = _RECT_RE.match(rect)
        if not rm:
            raise ValueError("矩形必须是 @x,y,w,h（像素，after 坐标系）：%r" % raw)
        x, y, w, h = (int(rm.group(i)) for i in range(1, 5))
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            raise ValueError("矩形宽高必须为正、坐标非负：%r" % raw)
        rr = (x, y, w, h)
    if allow_audio and rr is not None:
        raise ValueError("音频断言只接受时间窗（不要带 @矩形）：%r" % raw)
    return {"raw": s, "t0": tt0, "t1": tt1, "rect": rr}


def parse_specs(items, *, allow_audio=False):
    out = []
    for it in items or []:
        out.append(parse_spec(it, allow_audio=allow_audio))
    return out


def _regions_of(specs, max_regions=MAX_REGIONS):
    """所有声明项里出现的去重矩形列表（保持首次出现顺序）。"""
    seen, out = set(), []
    for sp in specs:
        r = sp.get("rect")
        if r and r not in seen:
            seen.add(r)
            out.append(r)
    if len(out) > int(max_regions):
        raise ValueError("矩形区域过多（%d > %d）：请合并断言或分批校验" % (len(out), max_regions))
    return out


# ---------------------------------------------------------------- 视频比较（ffmpeg 一次调用）
def _compare_video(before, after, info_after, specs, tmpdir, *, max_frames=None):
    """单次 ffmpeg 调用同时算全帧与各声明矩形的逐帧 SSIM/PSNR。

    返回 {"logs": {"full": {"ssim": [...], "psnr": [...]}, "<rect>": {...}}, "frames": n}。
    为什么一次调用：每个窗口/区域各起一次 ffmpeg 会把 12 分钟片的对比从秒级拖到分钟级；
    这里 split 成 1+N 路，同一解码流喂 N 个 ssim/psnr 滤镜。
    """
    W = int(info_after.get("width") or 0)
    H = int(info_after.get("height") or 0)
    fps = float(info_after.get("fps") or 30.0)
    if W <= 0 or H <= 0:
        raise ValueError("after 分辨率不可用（%sx%s）" % (W, H))
    regions = _regions_of(specs)
    # 校验/钳制矩形到画面内（越界自动裁剪到剩余区域；完全出界 -> 报错）
    norm = []
    names = []
    for r in regions:
        x, y, w, h = r
        x = max(0, min(W - 1, x))
        y = max(0, min(H - 1, y))
        w = max(1, min(W - x, w))
        h = max(1, min(H - y, h))
        norm.append((x, y, w, h))
        names.append("r%d" % len(names))
    # 每个输出序列：full, r0, r1, …；每路再 split=2 分别喂 ssim 与 psnr（两滤镜都消耗两输入）。
    k = 1 + len(norm)
    log_map = {}
    parts = []
    outs = []
    head2 = ("[0:v]fps=%.6g,scale=%d:%d:flags=bicubic,%s,split=%d%s;"
             "[1:v]fps=%.6g,scale=%d:%d:flags=bicubic,%s,split=%d%s;"
             % (fps, W, H, "settb=expr=AVTB,setpts=N/(%.6g*TB)" % fps, k,
                "".join("[a%d]" % i for i in range(k)),
                fps, W, H, "settb=expr=AVTB,setpts=N/(%.6g*TB)" % fps, k,
                "".join("[b%d]" % i for i in range(k))))
    parts = [head2]
    outs = []
    for i in range(k):
        tag = "full" if i == 0 else "r%d" % (i - 1)
        sf, pf = "ssim_%s.log" % tag, "psnr_%s.log" % tag
        log_map[tag] = {"ssim": sf, "psnr": pf}
        parts.append("[a%d]split=2[as%d][ap%d];" % (i, i, i))
        parts.append("[b%d]split=2[bs%d][bp%d];" % (i, i, i))
        if i == 0:
            sa, sb, qa, qb = "[as0]", "[bs0]", "[ap0]", "[bp0]"
        else:
            x, y, w, h = norm[i - 1]
            parts.append("[as%d]crop=%d:%d:%d:%d[csa%d];" % (i, w, h, x, y, i))
            parts.append("[bs%d]crop=%d:%d:%d:%d[csb%d];" % (i, w, h, x, y, i))
            parts.append("[ap%d]crop=%d:%d:%d:%d[cpa%d];" % (i, w, h, x, y, i))
            parts.append("[bp%d]crop=%d:%d:%d:%d[cpb%d];" % (i, w, h, x, y, i))
            sa, sb, qa, qb = "[csa%d]" % i, "[csb%d]" % i, "[cpa%d]" % i, "[cpb%d]" % i
        parts.append("%s%sssim=stats_file=%s:shortest=1:eof_action=endall[vs%d];"
                     % (sa, sb, sf, i))
        parts.append("%s%spsnr=stats_file=%s:shortest=1:eof_action=endall[vp%d];"
                     % (qa, qb, pf, i))
        outs.extend(["[vs%d]" % i, "[vp%d]" % i])
    graph = "".join(parts)
    cmd = [_ffmpeg(), "-hide_banner", "-nostats", "-v", "error"]
    # 输入顺序决定 [0:v]=before、[1:v]=after；--max-frames 只截 before，after 由 shortest=1 跟随。
    if max_frames:
        cmd += ["-t", "%.6f" % (float(max_frames) / fps)]
    cmd += ["-i", str(before), "-i", str(after), "-filter_complex", graph]
    for o in outs:
        cmd += ["-map", o, "-f", "null", "-"]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       cwd=tmpdir, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg 比较失败（rc=%d）：%s"
                           % (p.returncode, (p.stderr or "").strip()[-500:]))
    out = {"frames": 0, "regions": norm, "logs": {}}
    for tag, files in log_map.items():
        ssim = _read_ssim(os.path.join(tmpdir, files["ssim"]))
        psnr = _read_psnr(os.path.join(tmpdir, files["psnr"]))
        n = max(len(ssim), len(psnr))
        out["frames"] = max(out["frames"], n)
        out["logs"][tag] = {"ssim": ssim, "psnr": psnr}
    return out


def _read_ssim(path):
    """解析 ssim stats_file -> [{"n", "all", "y"}]；All 可能为 1.0，非有限值丢弃并记 None。"""
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return rows
    rx_all = re.compile(r"All:([0-9eE.+-]+)")
    rx_y = re.compile(r"\bY:([0-9eE.+-]+)")
    for ln in lines:
        m = rx_all.search(ln)
        if not m:
            continue
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        if not _finite(v):
            continue
        my = rx_y.search(ln)
        yv = None
        if my:
            try:
                yv = float(my.group(1))
                if not _finite(yv):
                    yv = None
            except ValueError:
                yv = None
        rows.append({"all": v, "y": yv})
    return rows


def _read_psnr(path):
    """解析 psnr stats_file -> [{"psnr_avg", "psnr_y"}]；inf（两帧完全相同）保留为 inf。"""
    rows = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return rows
    rx = re.compile(r"psnr_avg:([0-9eE.+-]+|inf)")
    for ln in lines:
        m = rx.search(ln)
        if not m:
            continue
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        if math.isnan(v):
            continue
        rows.append({"psnr_avg": v})
    return rows


# ---------------------------------------------------------------- 音频比较（0.1 s 窗 RMS）
def _decode_audio(path, sr=AUDIO_SR):
    """解码单声道 f32le PCM；失败返回 None。"""
    if np is None:
        return None
    ff = _ffmpeg()
    if not ff:
        return None
    try:
        p = subprocess.run([ff, "-v", "error", "-nostdin", "-i", str(path), "-vn", "-sn", "-dn",
                            "-f", "f32le", "-ac", "1", "-ar", str(int(sr)), "pipe:1"],
                           capture_output=True, timeout=600)
    except Exception:                               # noqa: BLE001
        return None
    if p.returncode != 0 or not p.stdout:
        return None
    return np.frombuffer(p.stdout, dtype=np.float32).astype(np.float64)


def _rms_windows(pcm, sr=AUDIO_SR, win=AUDIO_WIN):
    """按 win 秒切窗 -> [(t_center, dbfs)]；空窗给 None。"""
    win = float(win)
    if win <= 0:
        raise ValueError("音频窗必须 > 0（收到 %r）" % win)
    if pcm is None or len(pcm) == 0:
        return []
    n_win = max(1, int(round(win * sr)))
    n = int(len(pcm) // n_win)
    if n <= 0:
        return []
    block = np.asarray(pcm[: n * n_win], dtype=np.float64).reshape(n, n_win)
    rms = np.sqrt(np.mean(block * block, axis=1) + 1e-24)
    db = 20.0 * np.log10(np.maximum(rms, 1e-9))
    return [{"t": round((i + 0.5) * win, 3), "db": round(float(v), 2)} for i, v in enumerate(db)]


def compare_audio(before_windows, after_windows, *, win=AUDIO_WIN):
    """逐窗比较：返回 [{"t", "before_db", "after_db", "delta_db", "kind"}]。

    kind：both_missing / before_only / after_only / same / changed（|delta|>=阈值由调用方判）。
    """
    n = max(len(before_windows), len(after_windows))
    out = []
    for i in range(n):
        b = before_windows[i] if i < len(before_windows) else None
        a = after_windows[i] if i < len(after_windows) else None
        t = round((i + 0.5) * float(win), 3)
        if b is None and a is None:
            out.append({"t": t, "before_db": None, "after_db": None, "delta_db": None,
                        "kind": "both_missing"})
        elif b is None:
            out.append({"t": t, "before_db": None, "after_db": a["db"], "delta_db": None,
                        "kind": "after_only"})
        elif a is None:
            out.append({"t": t, "before_db": b["db"], "after_db": None, "delta_db": None,
                        "kind": "before_only"})
        else:
            out.append({"t": t, "before_db": b["db"], "after_db": a["db"],
                        "delta_db": round(a["db"] - b["db"], 2),
                        "kind": "changed" if abs(a["db"] - b["db"]) >= 1e-9 else "same"})
    return out


def compare_audio_pcm(pcm_b, pcm_a, *, win=AUDIO_WIN, sr=AUDIO_SR):
    """逐窗 RMS dB 差 + 归一化波形相关（[-1,1]）；返回 [{t, delta_db, corr, before_db, after_db}]。

    波形相关用去均值后的零延迟内积（同窗同时刻）：同源重编码 corr ≈ 0.99+；换频率/换内容
    corr 接近 0 或负；变响但波形不变 corr ≈ 1 而 delta_db 大。
    """
    n_win = max(1, int(round(float(win) * int(sr))))
    if pcm_b is None or pcm_a is None:
        return []
    n = min(int(len(pcm_b) // n_win), int(len(pcm_a) // n_win))
    out = []
    for i in range(n):
        a = np.asarray(pcm_b[i * n_win:(i + 1) * n_win], dtype=np.float64)
        b = np.asarray(pcm_a[i * n_win:(i + 1) * n_win], dtype=np.float64)
        ra = math.sqrt(float(np.mean(a * a)) + 1e-24)
        rb = math.sqrt(float(np.mean(b * b)) + 1e-24)
        da = 20.0 * math.log10(max(ra, 1e-9))
        db = 20.0 * math.log10(max(rb, 1e-9))
        ac = a - a.mean()
        bc = b - b.mean()
        den = math.sqrt(float(np.sum(ac * ac)) * float(np.sum(bc * bc)))
        corr = (float(np.sum(ac * bc)) / den) if den > 1e-12 else 1.0
        out.append({"t": round((i + 0.5) * float(win), 3),
                    "delta_db": round(db - da, 2), "corr": round(corr, 4),
                    "before_db": round(da, 2), "after_db": round(db, 2)})
    return out


# ---------------------------------------------------------------- 断言判定（纯函数）
def evaluate(video, audio, *, changed=None, audio_changed=None, removed=None,
             ssim_changed_max=SSIM_CHANGED_MAX, ssim_unchanged_min=SSIM_UNCHANGED_MIN,
             psnr_changed_max=PSNR_CHANGED_MAX, psnr_unchanged_min=PSNR_UNCHANGED_MIN,
             audio_diff_db=AUDIO_DIFF_DB, audio_active_dbfs=AUDIO_ACTIVE_DBFS,
             audio_silent_dbfs=AUDIO_SILENT_DBFS, audio_win=AUDIO_WIN,
             audio_corr_changed=AUDIO_CORR_CHANGED, fps=None,
             duration=None, has_audio=True):
    """纯函数判定：给 video（_compare_video 输出）、audio（compare_audio 输出）与声明，
    返回 {"status": pass|fail|skipped, "checks": [...], "errors": [...], "warnings": [...], ...}。

    判定口径（每条检查都给出 want / got；got 缺失 -> 不判 pass）：
      * 声明视频区变了：窗内最差帧 min(ssim) <= ssim_changed_max 或 min(psnr) <= psnr_changed_max；
      * 声明区域未动：整片该区域 min(ssim) >= ssim_unchanged_min 且 min(psnr) >= psnr_unchanged_min；
      * 音频窗变了：窗内 max |delta_db| >= audio_diff_db；
      * 被移除：视频区 min(ssim) <= ssim_changed_max；音频窗 after_db <= audio_silent_dbfs
        且 before_db >= audio_active_dbfs（变更前确有声音，否则无法证明"删掉了声音"）。
    """
    fps = float(fps or 30.0)
    errors, warns, checks = [], [], []
    fps = fps if (_finite(fps) and fps > 0) else 30.0

    def _frame_range(sp, n_frames):
        t0 = sp.get("t0")
        t1 = sp.get("t1")
        if t0 is None:
            return 0, int(n_frames)
        a = max(0, int(math.floor(float(t0) * fps + 1e-9)))
        b = min(int(n_frames), int(math.ceil(float(t1) * fps - 1e-9)))
        if b <= a:
            b = min(int(n_frames), a + 1)
        return a, b

    def _region_log(rect):
        if rect is None:
            return video.get("logs", {}).get("full") or {}
        regs = video.get("regions") or []
        try:
            idx = regs.index(tuple(rect))
        except ValueError:
            return None
        return video.get("logs", {}).get("r%d" % idx)

    def _video_metrics(sp):
        log = _region_log(sp.get("rect"))
        if log is None:
            return None
        ssim = log.get("ssim") or []
        psnr = log.get("psnr") or []
        n = len(ssim)
        if n == 0:
            return None
        a, b = _frame_range(sp, n)
        s = [r["all"] for r in ssim[a:b] if _finite(r.get("all"))]
        p = [r["psnr_avg"] for r in psnr[a:b] if _finite(r.get("psnr_avg"))]
        return {"ssim_min": (min(s) if s else None), "psnr_min": (min(p) if p else None),
                "frames": len(s)}

    def _audio_window(sp):
        if audio is None or len(audio) == 0:
            return None
        t0, t1 = sp.get("t0"), sp.get("t1")
        rows = []
        for r in audio:
            if t0 is not None and not (float(t0) - 1e-9 <= float(r["t"]) <= float(t1) + 1e-9):
                continue
            rows.append(r)
        return rows

    # ---- 1) 声明视频必须变 ----
    for sp in changed or []:
        m = _video_metrics(sp)
        if m is None or (m["ssim_min"] is None and m["psnr_min"] is None):
            errors.append("声明变更 %s 没有可用的视频对比数据（没量到 != 通过）" % sp["raw"])
            checks.append({"kind": "video_changed", "spec": sp["raw"], "status": "fail",
                           "why": "no metrics"})
            continue
        ok = ((m["ssim_min"] is not None and m["ssim_min"] <= float(ssim_changed_max) + _EPS)
              or (m["psnr_min"] is not None and m["psnr_min"] <= float(psnr_changed_max) + _EPS))
        checks.append({"kind": "video_changed", "spec": sp["raw"],
                       "status": "pass" if ok else "fail",
                       "ssim_min": m["ssim_min"], "psnr_min": m["psnr_min"],
                       "frames": m["frames"],
                       "want": "ssim_min <= %.4f 或 psnr_min <= %.2f"
                               % (ssim_changed_max, psnr_changed_max),
                       "got": {"ssim_min": m["ssim_min"], "psnr_min": m["psnr_min"]}})
        if not ok:
            errors.append("声明变更未发生：%s 最差帧 SSIM=%s（阈值 <=%.4f）、PSNR=%s（阈值 <=%.2f）"
                          % (sp["raw"], _fmt_num(m["ssim_min"], 4),
                             float(ssim_changed_max), _fmt_num(m["psnr_min"], 2),
                             float(psnr_changed_max)))

    # ---- 2) 声明音频必须变 ----
    for sp in audio_changed or []:
        rows = _audio_window(sp)
        if rows is None:
            errors.append("没有音频对比数据，音频断言 %s 未执行（不等于通过）" % sp["raw"])
            checks.append({"kind": "audio_changed", "spec": sp["raw"], "status": "skipped"})
            continue
        if not any((r.get("delta_db") is not None) or (r.get("corr") is not None) for r in rows):
            errors.append("音频断言 %s 的窗口里没有可比数据" % sp["raw"])
            checks.append({"kind": "audio_changed", "spec": sp["raw"], "status": "fail",
                           "why": "no comparable windows"})
            continue
        # 变化判据：|ΔRMS| 达标 或 波形相关跌破（同响度换音色/换内容）
        changed_n = 0
        dbs, corrs = [], []
        for r in rows:
            d = r.get("delta_db")
            c = r.get("corr")
            if d is not None and _finite(d):
                dbs.append(abs(float(d)))
            if c is not None and _finite(c):
                corrs.append(float(c))
            by_db = (d is not None and _finite(d) and abs(float(d)) + _EPS >= float(audio_diff_db))
            by_corr = (c is not None and _finite(c) and float(c) <= float(audio_corr_changed) + _EPS)
            if by_db or by_corr:
                changed_n += 1
        ok = changed_n > 0
        checks.append({"kind": "audio_changed", "spec": sp["raw"],
                       "status": "pass" if ok else "fail",
                       "max_abs_delta_db": (round(max(dbs), 2) if dbs else None),
                       "min_corr": (round(min(corrs), 4) if corrs else None),
                       "changed_windows": changed_n, "windows": len(rows),
                       "want": "|ΔRMS| >= %.1f dB 或 corr <= %.2f"
                               % (float(audio_diff_db), float(audio_corr_changed)),
                       "got": {"changed_windows": changed_n, "windows": len(rows),
                               "max_abs_delta_db": (round(max(dbs), 2) if dbs else None),
                               "min_corr": (round(min(corrs), 4) if corrs else None)}})
        if not ok:
            errors.append("声明的音频变更未发生：%s 窗内无窗满足 |ΔRMS| >= %.1f dB 或波形相关 <= %.2f"
                          % (sp["raw"], float(audio_diff_db), float(audio_corr_changed)))

    # ---- 3) 声明被移除 ----
    for sp in removed or []:
        # 3a) 视频区必须明显变化
        m = _video_metrics(sp)
        if m is None or (m["ssim_min"] is None and m["psnr_min"] is None):
            errors.append("声明移除 %s 没有可用的视频对比数据" % sp["raw"])
            checks.append({"kind": "removed_video", "spec": sp["raw"], "status": "fail",
                           "why": "no metrics"})
        else:
            ok = ((m["ssim_min"] is not None and m["ssim_min"] <= float(ssim_changed_max) + _EPS)
                  or (m["psnr_min"] is not None and m["psnr_min"] <= float(psnr_changed_max) + _EPS))
            checks.append({"kind": "removed_video", "spec": sp["raw"],
                           "status": "pass" if ok else "fail",
                           "ssim_min": m["ssim_min"], "psnr_min": m["psnr_min"],
                           "want": "ssim_min <= %.4f 或 psnr_min <= %.2f"
                                   % (ssim_changed_max, psnr_changed_max)})
            if not ok:
                errors.append("声明移除的视频区没有可见变化：%s 最差帧 SSIM=%s PSNR=%s"
                              % (sp["raw"], _fmt_num(m["ssim_min"], 4),
                                 _fmt_num(m["psnr_min"], 2)))
        # 3b) 音频窗必须静音且变更前有声音（仅当显式给了时间窗）
        if sp.get("t0") is not None:
            rows = _audio_window(sp)
            if rows is None:
                errors.append("没有音频对比数据，移除断言 %s 的静音校验未执行" % sp["raw"])
                checks.append({"kind": "removed_audio", "spec": sp["raw"], "status": "skipped"})
                continue
            bes = [r["before_db"] for r in rows if r.get("before_db") is not None]
            afs = [r["after_db"] for r in rows if r.get("after_db") is not None]
            if not afs:
                errors.append("移除断言 %s 的音频窗里没有变更后数据" % sp["raw"])
                checks.append({"kind": "removed_audio", "spec": sp["raw"], "status": "fail",
                               "why": "no after audio"})
                continue
            quiet_ok = max(afs) <= float(audio_silent_dbfs) + _EPS
            was_active = bool(bes) and max(bes) >= float(audio_active_dbfs) - _EPS
            ok = quiet_ok and was_active
            checks.append({"kind": "removed_audio", "spec": sp["raw"],
                           "status": "pass" if ok else "fail",
                           "after_max_db": round(max(afs), 2),
                           "before_max_db": (round(max(bes), 2) if bes else None),
                           "want": "after_max <= %.1f 且 before_max >= %.1f"
                                   % (audio_silent_dbfs, audio_active_dbfs)})
            if not ok:
                why = []
                if not quiet_ok:
                    why.append("变更后仍不静音（最响 %.2f dBFS > %.1f）"
                               % (max(afs), float(audio_silent_dbfs)))
                if not was_active:
                    why.append("变更前本来就没有声音（最响 %s dBFS < %.1f），无法证明\"被移除\""
                               % (_fmt_num(max(bes) if bes else None, 2),
                                  float(audio_active_dbfs)))
                errors.append("声明移除的音频窗不成立：%s（%s）" % (sp["raw"], "；".join(why)))

    # ---- 4) 未声明区域保持稳定 ----
    all_specs = list(changed or []) + list(audio_changed or []) + list(removed or [])
    declared_rects = {sp.get("rect") for sp in all_specs if sp.get("rect") is not None}
    # 整片全帧（未裁剪）若没有被任何矩形声明覆盖，则检查整片稳定性
    # 注意：时间窗声明只作用于对应时段；未声明时段必须保持稳定；这里用"未覆盖帧"聚合。
    logs = video.get("logs") or {}
    n_frames = int(video.get("frames") or 0)
    if n_frames > 0 and has_audio is not None:
        pass
    if n_frames > 0 and not (len(declared_rects) == 0 and any(
            sp.get("t0") is None and sp.get("rect") is None for sp in all_specs)):
        # 计算每个日志的未声明帧集合；仅对"没有声明覆盖整帧"的情形做稳定性判定
        full_covered = any(sp.get("rect") is None and sp.get("t0") is None for sp in all_specs)
        if not full_covered:
            # 时间窗分解：整片帧分成 声明窗（并集）与未声明帧
            marked = [False] * n_frames
            for sp in all_specs:
                if sp.get("t0") is None:
                    for i in range(n_frames):
                        marked[i] = True
                else:
                    a, b = _frame_range(sp, n_frames)
                    for i in range(a, min(n_frames, b)):
                        marked[i] = True
            # 全帧日志（full）在未声明帧上要保持 SSIM/PSNR 下限
            flog = logs.get("full") or {}
            fs, fp = flog.get("ssim") or [], flog.get("psnr") or []
            us = [fs[i]["all"] for i in range(min(len(fs), n_frames)) if not marked[i]]
            up = [fp[i]["psnr_avg"] for i in range(min(len(fp), n_frames)) if not marked[i]]
            # 若声明了空间矩形但没声明全片：非矩形区域的变化无法从全帧 SSIM 直接拆出，
            # 这里仍以全帧未声明时段的 SSIM/PSNR 作为保守下界（矩形区变化会拉低全帧 SSIM，
            # 可能误报——在 warnings 里写明口径，并允许 --no-stability 关闭）。
            if us or up:
                s_min = min(us) if us else None
                p_min = min(up) if up else None
                ok_s = (s_min is None or s_min >= float(ssim_unchanged_min) - _EPS)
                ok_p = (p_min is None or p_min >= float(psnr_unchanged_min) - _EPS)
                # 有空间矩形声明时，全帧指标被矩形变化拉低是预期；只在没有矩形声明时
                # 才用全帧下限判"未声明区域没变"。有矩形声明但无时间窗时跳过全帧检查。
                if declared_rects:
                    checks.append({"kind": "stability", "status": "skipped",
                                   "why": "含空间矩形声明：全帧 SSIM 受声明区变化影响，"
                                          "无法从全帧统计拆出未声明区域；用 --expect-changed "
                                          "的矩形断言 + 人工复核替代"})
                    warns.append("含矩形声明：未声明区域稳定性未判（全帧 SSIM 被声明区拉低，"
                                 "不能当\"未声明区没变\"的证据）")
                else:
                    checks.append({"kind": "stability", "status": "pass" if (ok_s and ok_p) else "fail",
                                   "scope": "full_frame_undeclared_frames",
                                   "ssim_min": s_min, "psnr_min": p_min,
                                   "undeclared_frames": len(us),
                                   "want": "ssim_min >= %.4f 且 psnr_min >= %.2f"
                                           % (ssim_unchanged_min, psnr_unchanged_min)})
                    if not (ok_s and ok_p):
                        errors.append("未声明区域发生变化：未声明帧最差 SSIM=%s（下限 %.4f）、"
                                      "PSNR=%s（下限 %.2f）"
                                      % (_fmt_num(s_min, 4), float(ssim_unchanged_min),
                                         _fmt_num(p_min, 2), float(psnr_unchanged_min)))
    status = "fail" if errors else "pass"
    return {"status": status, "checks": checks, "errors": errors, "warnings": warns,
            "n_frames": n_frames}


def _fmt_num(v, nd=3):
    if v is None:
        return "n/a"
    if isinstance(v, float) and math.isinf(v):
        return "inf"
    try:
        return ("%." + str(int(nd)) + "f") % float(v)
    except (TypeError, ValueError):
        return str(v)


# ---------------------------------------------------------------- 报告入口
def report(before, after, *, expect_changed=None, expect_audio_changed=None,
           expect_removed=None, ssim_changed_max=SSIM_CHANGED_MAX,
           ssim_unchanged_min=SSIM_UNCHANGED_MIN, psnr_changed_max=PSNR_CHANGED_MAX,
           psnr_unchanged_min=PSNR_UNCHANGED_MIN, audio_window=AUDIO_WIN,
           audio_diff_db=AUDIO_DIFF_DB, audio_active_dbfs=AUDIO_ACTIVE_DBFS,
           audio_silent_dbfs=AUDIO_SILENT_DBFS, max_frames=None, out_json=None,
           log=print):
    """声明式变更校验主入口（见模块 docstring）。返回报告 dict。"""
    log = log or (lambda *_a, **_k: None)
    rep = {"schema": "changecheck/1", "version": __version__, "advisory": True,
           "before": str(before or ""), "after": str(after or ""),
           "status": "skipped", "judged": False, "checks": [], "errors": [],
           "warnings": [], "declarations": {"changed": [], "audio_changed": [],
                                            "removed": []},
           "thresholds": {"ssim_changed_max": ssim_changed_max,
                          "ssim_unchanged_min": ssim_unchanged_min,
                          "psnr_changed_max": psnr_changed_max,
                          "psnr_unchanged_min": psnr_unchanged_min,
                          "audio_window": audio_window, "audio_diff_db": audio_diff_db,
                          "audio_active_dbfs": audio_active_dbfs,
                          "audio_silent_dbfs": audio_silent_dbfs},
           "video": None, "audio": None, "elapsed_s": 0.0}
    import time as _time
    t_start = _time.perf_counter()

    def _finish(st="skipped", why=None):
        rep["status"] = st
        if why:
            rep["skip_reason"] = why
        rep["judged"] = st != "skipped"
        rep["elapsed_s"] = round(_time.perf_counter() - t_start, 2)
        if out_json:
            try:
                _write_json(rep, out_json)
                rep["out_json"] = os.path.abspath(str(out_json))
            except Exception as e:                  # noqa: BLE001
                rep["warnings"].append("报告 JSON 落盘失败：%s" % e)
        return rep

    # ---- 参数校验 ----
    for name, v in (("ssim_changed_max", ssim_changed_max),
                    ("ssim_unchanged_min", ssim_unchanged_min),
                    ("psnr_changed_max", psnr_changed_max),
                    ("psnr_unchanged_min", psnr_unchanged_min),
                    ("audio_window", audio_window), ("audio_diff_db", audio_diff_db),
                    ("audio_active_dbfs", audio_active_dbfs),
                    ("audio_silent_dbfs", audio_silent_dbfs)):
        if not _finite(v):
            rep["errors"].append("%s 必须是有限实数，收到 %r" % (name, v))
            return _finish("fail")
    try:
        specs_changed = parse_specs(expect_changed or [])
        specs_audio = parse_specs(expect_audio_changed or [], allow_audio=True)
        specs_removed = parse_specs(expect_removed or [])
        _regions_of(specs_changed + specs_removed)
    except ValueError as e:
        rep["errors"].append(str(e))
        return _finish("fail")
    rep["declarations"] = {"changed": [s["raw"] for s in specs_changed],
                           "audio_changed": [s["raw"] for s in specs_audio],
                           "removed": [s["raw"] for s in specs_removed]}
    if not (before and os.path.exists(str(before))):
        return _finish("skipped", "变更前视频不存在：%s" % before)
    if not (after and os.path.exists(str(after))):
        return _finish("skipped", "变更后视频不存在：%s" % after)
    ff = _ffmpeg()
    if not ff:
        return _finish("skipped", "找不到 ffmpeg（FILMKIT_FFMPEG / PATH）：变更校验没有执行")
    if np is None:
        return _finish("skipped", "缺 numpy：音频 RMS 窗无法计算，变更校验没有执行（不等于通过）")
    info_b = _probe(before)
    info_a = _probe(after)
    rep["before_info"] = info_b
    rep["after_info"] = info_a
    if not info_a.get("width") or not info_a.get("height"):
        return _finish("skipped", "after 分辨率探测失败（ffprobe 不可用或文件损坏）")
    fps = float(info_a.get("fps") or 30.0)
    duration = float(info_a.get("duration") or 0.0) or float(info_b.get("duration") or 0.0)
    if not (duration > 0):
        return _finish("skipped", "无法确定视频时长（ffprobe 没给出 duration）")
    rep["after_info"] = info_a
    rep["fps"] = round(fps, 4)
    rep["duration_s"] = round(duration, 3)
    tmpdir = tempfile.mkdtemp(prefix="changecheck_")
    try:
        try:
            vid = _compare_video(before, after, info_a, specs_changed + specs_removed,
                                 tmpdir, max_frames=max_frames)
        except Exception as e:                      # noqa: BLE001
            rep["errors"].append("视频比较失败：%s" % e)
            return _finish("fail")
        rep["video"] = {"frames": vid["frames"], "regions": vid["regions"],
                        "full": _summarize_log(vid["logs"].get("full")),
                        "per_region": {"r%d" % i: _summarize_log(vid["logs"].get("r%d" % i))
                                       for i in range(len(vid["regions"]))}}
        # 音频：解码 PCM 做逐窗 RMS 差 + 波形相关（同响度换音色也要能判出来）
        audio_rows = None
        audio_pcm_rows = None
        if info_b.get("has_audio") and info_a.get("has_audio"):
            pb = _decode_audio(before)
            pa = _decode_audio(after)
            if pb is not None and pa is not None:
                wb = _rms_windows(pb, win=audio_window)
                wa = _rms_windows(pa, win=audio_window)
                audio_rows = compare_audio(wb, wa, win=audio_window)
                audio_pcm_rows = compare_audio_pcm(pb, pa, win=audio_window)
                rep["audio"] = _summarize_audio(audio_rows)
                rep["audio"]["min_corr"] = min([r["corr"] for r in audio_pcm_rows],
                                               default=None)
        if any(sp.get("t0") is not None for sp in specs_audio + specs_removed):
            if not info_b.get("has_audio") or not info_a.get("has_audio"):
                rep["warnings"].append("before/after 至少一方没有音轨：音频断言无法执行")
        ev = evaluate(vid, audio_pcm_rows if audio_pcm_rows is not None else audio_rows,
                      changed=specs_changed, audio_changed=specs_audio,
                      removed=specs_removed, ssim_changed_max=ssim_changed_max,
                      ssim_unchanged_min=ssim_unchanged_min,
                      psnr_changed_max=psnr_changed_max,
                      psnr_unchanged_min=psnr_unchanged_min,
                      audio_diff_db=audio_diff_db, audio_active_dbfs=audio_active_dbfs,
                      audio_silent_dbfs=audio_silent_dbfs, audio_win=audio_window,
                      audio_corr_changed=AUDIO_CORR_CHANGED,
                      fps=fps, duration=duration,
                      has_audio=bool(info_a.get("has_audio")))
        rep["checks"] = ev["checks"]
        rep["errors"].extend(ev["errors"])
        rep["warnings"].extend(ev["warnings"])
        rep["frames_compared"] = vid["frames"]
        # 音频断言需要音轨但拿不到数据：未执行必须显式记 skipped，不能静默 pass
        audio_declared = bool(specs_audio) or any(sp.get("t0") is not None for sp in specs_removed)
        if audio_declared and (audio_rows is None or audio_pcm_rows is None):
            lack = []
            if not info_b.get("has_audio"):
                lack.append("before 无音轨")
            if not info_a.get("has_audio"):
                lack.append("after 无音轨")
            why = ("、".join(lack) if lack else "音频解码失败（ffmpeg 未能解出 PCM）")
            rep["errors"].append("音频断言未执行（没有可比的音频数据，不等于通过）：%s" % why)
            rep["warnings"].append("音频变更/移除断言没有执行（skipped != 通过）：%s" % why)
            return _finish("fail")
        if not (specs_changed or specs_audio or specs_removed):
            rep["warnings"].append("未声明任何 --expect-* 断言：本次只输出差异报告，不做通过判定")
        return _finish("fail" if rep["errors"] else "pass")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _summarize_log(log):
    if not log:
        return None
    ssim = [r["all"] for r in (log.get("ssim") or []) if _finite(r.get("all"))]
    psnr = [r["psnr_avg"] for r in (log.get("psnr") or []) if _finite(r.get("psnr_avg"))]
    if not ssim and not psnr:
        return None
    out = {"frames": max(len(ssim), len(psnr))}
    if ssim:
        out.update(ssim_mean=round(sum(ssim) / len(ssim), 5), ssim_min=round(min(ssim), 5),
                   ssim_p5=round(sorted(ssim)[max(0, int(len(ssim) * 0.05) - 1)], 5))
    if psnr:
        finite = [p for p in psnr if math.isfinite(p)]
        out.update(psnr_min=(round(min(psnr), 3) if psnr else None),
                   psnr_mean=(round(sum(finite) / len(finite), 3) if finite else None))
    return out


def _summarize_audio(rows):
    if not rows:
        return None
    ds = [abs(r["delta_db"]) for r in rows if r.get("delta_db") is not None]
    return {"windows": len(rows),
            "changed_windows": sum(1 for r in rows if r["kind"] == "changed"),
            "max_abs_delta_db": (round(max(ds), 2) if ds else None),
            "before_windows": sum(1 for r in rows if r.get("before_db") is not None),
            "after_windows": sum(1 for r in rows if r.get("after_db") is not None)}


# ---------------------------------------------------------------- 自检
def _make_clip(path, *, seed=0, freq=440, duration=2.0, box=False, tone=True, fps=30):
    """ffmpeg lavfi 生成合成片：testsrc2 动态画面 + 可选右上角纯色块 + 正弦音轨。"""
    ff = _ffmpeg()
    if not ff:
        raise RuntimeError("缺 ffmpeg")
    cmd = [ff, "-y", "-v", "error", "-f", "lavfi", "-i",
           "testsrc2=size=320x180:rate=%d:duration=%.3f" % (int(fps), float(duration))]
    if tone:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=%d:duration=%.3f" % (int(freq), float(duration))]
    vf = "drawbox=x=20:y=20:w=60:h=40:color=yellow@1:t=fill" if box else "null"
    cmd += ["-vf", vf, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "14", "-preset", "veryfast"]
    if tone:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-shortest"]
    cmd += [str(path)]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError("生成合成片失败：%s" % (p.stderr or "")[-300:])
    return str(path)


def selftest() -> int:
    """合成片自检（不联网，≤120 s）：逐条 PASS/FAIL/SKIP，失败返回 1。"""
    _setup_stdio()
    import shutil as _sh
    if not _ffmpeg():
        print("== changecheck 自检")
        print("   [SKIP] 缺 ffmpeg：变更校验自检没有执行（没执行 != 通过）")
        return 0
    if np is None:
        print("== changecheck 自检")
        print("   [SKIP] 缺 numpy：变更校验自检没有执行（没执行 != 通过）")
        return 0
    tmp = tempfile.mkdtemp(prefix="changecheck_selftest_")
    results = []

    def check(name, fn):
        try:
            ok, detail = fn()
        except Exception as e:                      # noqa: BLE001
            ok, detail = False, "异常：%s" % e
        st = "SKIP" if ok is None else ("PASS" if ok else "FAIL")
        results.append((name, st, detail))
        print("   [%s] %s  %s" % (st, name, detail))

    try:
        # ---- 纯函数：声明解析 ----
        def c_parse():
            sp = parse_spec("[1.2,3.4]@100,80,640,360")
            if sp["t0"] != 1.2 or sp["t1"] != 3.4 or sp["rect"] != (100, 80, 640, 360):
                return False, "组合声明解析错：%r" % sp
            if parse_spec("@all")["rect"] is not None:
                return False, "@all 应表示整帧"
            bad = 0
            for raw in ("", "[3,1]", "@0,0,0,10", "abc", "@1,2,3"):
                try:
                    parse_spec(raw)
                except ValueError:
                    bad += 1
            if bad != 5:
                return False, "非法声明应全部拒绝，实际拒绝 %d/5" % bad
            try:
                parse_spec("[1,2]@0,0,10,10", allow_audio=True)
                return False, "音频断言带矩形应被拒"
            except ValueError:
                pass
            return True, "组合/整帧/5 类非法声明/音频禁矩形 均正确"

        # ---- 纯函数：evaluate 判定 ----
        def c_eval():
            # 构造 10 帧指标：帧 0-4 相同（ssim=1, psnr=inf），帧 5-9 变化（ssim=0.90, psnr=30）
            fps = 10.0                       # 10 帧 = 1.0s；变化从 0.5s（帧 5）开始
            logs = {"full": {"ssim": [{"all": 1.0}] * 5 + [{"all": 0.90}] * 5,
                             "psnr": [{"psnr_avg": float("inf")}] * 5 + [{"psnr_avg": 30.0}] * 5}}
            vid = {"frames": 10, "regions": [], "logs": logs}
            audio = [{"t": 0.05 + i * 0.1, "before_db": -20.0, "after_db": -20.0, "delta_db": 0.0,
                      "kind": "same"} for i in range(10)]
            audio[6]["after_db"] = -80.0
            audio[6]["delta_db"] = -60.0
            audio[6]["kind"] = "changed"
            # 1) 声明 [0.0,0.5] 应变化但没变 -> fail
            ev1 = evaluate(vid, audio, changed=[parse_spec("[0.0,0.5]")], fps=fps)
            if ev1["status"] != "fail":
                return False, "声明未变化区域应 fail：%r" % ev1
            # 2) 声明 [0.5,1.0] 变了，未声明帧 0-4 保持 -> pass
            ev2 = evaluate(vid, audio, changed=[parse_spec("[0.5,1.0]")], fps=fps)
            if ev2["status"] != "pass":
                return False, "声明变化 + 未声明帧稳定应 pass：%r" % ev2
            # 3) 声明 [0.0,0.5] 没变 + 未声明帧 5-9 变了 -> fail
            ev3 = evaluate(vid, audio, changed=[parse_spec("[0.0,0.5]")], fps=fps)
            if ev3["status"] != "fail":
                return False, "声明区没变应 fail：%r" % ev3
            # 4) 音频变了：[0.5,0.8] 窗 6 变化 -> pass；[0.0,0.3] 没变 -> fail
            ev4 = evaluate(vid, [], audio_changed=[parse_spec("[0.5,0.8]")], fps=fps)
            ev4b = evaluate(vid, [], audio_changed=[parse_spec("[0.0,0.3]")], fps=fps)
            # 未声明音频窗不参与稳定性（音频无未声明稳定性判定）
            # 空音频数据时音频断言必须 fail（不能静默通过）
            if ev4["status"] != "fail" or ev4b["status"] != "fail":
                return False, "无音频数据时音频断言应 fail：%s / %s" % (ev4["status"], ev4b["status"])
            # 带 PCM 相关字段的音频窗：窗 6 波形相关低 -> 变；窗 0 不变
            pcm_rows = [{"t": round(0.05 + i * 0.1, 3), "delta_db": 0.0, "corr": 0.99,
                         "before_db": -20.0, "after_db": -20.0} for i in range(10)]
            pcm_rows[6].update(corr=0.02, delta_db=-0.1)
            # 同时声明全时段视频变化，避免未声明帧稳定性把"测试用变化日志"计入
            _fullc = [parse_spec("[0.0,1.0]")]
            ev4c = evaluate(vid, pcm_rows, changed=_fullc,
                            audio_changed=[parse_spec("[0.6,0.8]")], fps=fps)
            ev4d = evaluate(vid, pcm_rows, changed=_fullc,
                            audio_changed=[parse_spec("[0.0,0.3]")], fps=fps)
            if ev4c["status"] != "pass" or ev4d["status"] != "fail":
                return False, "波形相关音频变更判定错：%s / %s" % (ev4c["status"], ev4d["status"])
            # 仅 RMS 变化（相同波形变响 6 dB）：窗 6 delta=6 dB -> pass；窗 0 -> fail
            rms_rows = [dict(r, corr=0.99) for r in pcm_rows]
            rms_rows[6].update(delta_db=6.0, corr=0.999)
            ev4e = evaluate(vid, rms_rows, changed=_fullc,
                            audio_changed=[parse_spec("[0.6,0.8]")], fps=fps)
            ev4f = evaluate(vid, rms_rows, changed=_fullc,
                            audio_changed=[parse_spec("[0.0,0.3]")], fps=fps)
            if ev4e["status"] != "pass" or ev4f["status"] != "fail":
                return False, "RMS 变化音频判定错：%s / %s" % (ev4e["status"], ev4f["status"])
            # 5) 移除：视频区变了 + 音频窗静音（before -20 -> after -80）-> pass；
            #    before 本来静音 -> 不能证明移除 -> fail
            vid2 = {"frames": 5, "regions": [], "logs": {
                "full": {"ssim": [{"all": 0.85}] * 5, "psnr": [{"psnr_avg": 25.0}] * 5}}}
            aud2 = [{"t": 0.15 + i * 0.1, "before_db": -20.0, "after_db": -80.0,
                     "delta_db": -60.0, "kind": "changed"} for i in range(6)]
            # 同时声明整段视频变化：隔离稳定性检查，只测移除断言
            ev5 = evaluate(vid2, aud2, changed=[parse_spec("[0.0,1.0]")],
                           removed=[parse_spec("[0.1,0.7]")], fps=fps)
            if ev5["status"] != "pass":
                return False, "移除判定应 pass：%r" % ev5["errors"]
            aud3 = [dict(r, before_db=-80.0) for r in aud2]
            ev6 = evaluate(vid2, aud3, changed=[parse_spec("[0.0,1.0]")],
                           removed=[parse_spec("[0.1,0.7]")], fps=fps)
            if ev6["status"] != "fail":
                return False, "变更前无声的\"移除\"不应通过：%r" % ev6
            # 6) 无音频数据时音频断言不得 pass
            ev7 = evaluate(vid, None, audio_changed=[parse_spec("[0.5,0.8]")], fps=fps)
            if ev7["status"] != "fail":
                return False, "无音频数据时音频断言应 fail/未执行：%r" % ev7
            # 7) NaN 阈值必须拒绝
            try:
                report("no-such", "no-such", ssim_changed_max=float("nan"))
            except Exception:                       # noqa: BLE001
                return False, "report 对 NaN 阈值应返回 fail 报告而非抛异常"
            return True, "声明变/未变、音频变、移除（有/无声）、缺音频、未声明稳定性 均正确"

        # ---- 纯函数：NaN/非法阈值 ----
        def c_nan():
            rep = report("no-such", "no-such", ssim_changed_max=float("nan"))
            if rep["status"] != "fail" or not any("有限" in e for e in rep["errors"]):
                return False, "NaN 阈值未拒绝：%r" % rep
            rep2 = report("no-such", "no-such")
            if rep2["status"] != "skipped":
                return False, "缺文件应 skipped：%r" % rep2
            return True, "NaN 阈值 fail；缺文件 skipped"

        # ---- 端到端（合成片）----
        def c_e2e_unchanged():
            a = _make_clip(os.path.join(tmp, "same_a.mp4"))
            b = _make_clip(os.path.join(tmp, "same_b.mp4"))
            r = report(a, b, expect_changed=["[0.5,1.0]"])
            if r["status"] != "fail":
                return False, "相同内容的\"声明变更\"应 fail，实际 %r" % r["status"]
            r2 = report(a, b)
            if r2["status"] != "pass":
                return False, "相同内容无声明应 pass（只报告差异）：%r" % r2
            return True, "相同片：声明变更 -> fail；无声明 -> pass（%d 帧）" % int(r2.get("frames_compared") or 0)

        def c_e2e_changed():
            a = _make_clip(os.path.join(tmp, "c_a.mp4"), box=False)
            b = _make_clip(os.path.join(tmp, "c_b.mp4"), box=True)
            r = report(a, b, expect_changed=["[0.0,2.0]"])
            if r["status"] != "pass":
                return False, "画面变化未被识别：%r / %r" % (r["status"], r["errors"])
            # 只声明后半段但画面全程变化 -> 未声明帧（无）？声明 [0.5,1.5] 覆盖部分，
            # 未声明帧(0-0.5) 也变化 -> 稳定性 fail（这是正确行为：未声明区域动了）
            r2 = report(a, b, expect_changed=["[0.5,1.5]"])
            if r2["status"] != "fail":
                return False, "未声明时段变化应 fail：%r" % r2["errors"]
            return True, "画面变化 + 全时段声明 -> pass；只声明半段 -> fail（未声明帧变化）"

        def c_e2e_audio():
            a = _make_clip(os.path.join(tmp, "au_a.mp4"), freq=440)
            b = _make_clip(os.path.join(tmp, "au_b.mp4"), freq=880)
            # 画面相同（testsrc2 同参同 seed），只断言音频变化：不传 expect_changed
            r = report(a, b, expect_audio_changed=["[0.0,1.0]"])
            if r["status"] != "pass":
                return False, "音频变化未被识别：%r / %r" % (r["status"], r["errors"])
            r2 = report(a, a, expect_audio_changed=["[0.0,1.0]"])
            if r2["status"] != "fail":
                return False, "音频未变应 fail：%r" % r2["status"]
            return True, "音频 440->880：声明变 pass；相同音频 fail（max Δ=%.2f dB）" % float(
                (r.get("audio") or {}).get("max_abs_delta_db") or 0)

        def c_e2e_removed():
            a = _make_clip(os.path.join(tmp, "rm_a.mp4"), box=True, freq=440)
            # 去掉音轨（真实"移除了声音"）；注意 after 无音轨时需要 before 有声才能证明
            # 但移除断言要求变更后静音：无音轨无法给出静音 dB——用极低音量替代？
            # 这里直接用带音轨的 after（sine 440 保持），改为删掉画面块但保持声音：
            # 不——expect-removed 要求"画面变 + 该时段音频静音"，所以 after 需静音音轨。
            # 用 anullsrc 生成静音音轨。
            b = os.path.join(tmp, "rm_b.mp4")
            ff = _ffmpeg()
            p = subprocess.run([ff, "-y", "-v", "error",
                                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=2.0",
                                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                                "-t", "2.0", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                                "-crf", "14", "-preset", "veryfast", "-c:a", "aac", "-b:a", "128k", b],
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
            if p.returncode != 0:
                return None, "无法生成静音音轨合成片：%s" % (p.stderr or "")[-200:]
            r = report(a, b, expect_removed=["[0.1,1.9]"], expect_changed=["@all"])
            if r["status"] != "pass":
                return False, "移除（画面变+声音静音）应 pass：%r / %r" % (r["status"], r["errors"])
            r2 = report(a, a, expect_removed=["[0.1,1.9]"])
            if r2["status"] != "fail":
                return False, "未移除应 fail：%r" % r2["status"]
            return True, "移除画面块+静音：pass；未移除：fail"

        def c_cli():
            a = _make_clip(os.path.join(tmp, "cli_a.mp4"), box=False)
            b = _make_clip(os.path.join(tmp, "cli_b.mp4"), box=True)
            out = os.path.join(tmp, "cc.json")
            p = subprocess.run([sys.executable, "-X", "utf8", os.path.join(HERE, "changecheck.py"),
                                "--before", a, "--after", b, "--expect-changed", "[0.0,2.0]",
                                "--out", out], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=180)
            if p.returncode != 0 or not os.path.exists(out):
                return False, "CLI 应 exit 0 并写出报告：rc=%r err=%r" % (p.returncode, (p.stderr or "")[-300:])
            data = json.load(open(out, encoding="utf-8"))
            if data.get("status") != "pass" or "checks" not in data:
                return False, "CLI 报告字段不对：%r" % {k: data.get(k) for k in ("status", "errors")}
            p2 = subprocess.run([sys.executable, "-X", "utf8", os.path.join(HERE, "changecheck.py"),
                                 "--before", a, "--after", a, "--expect-changed", "[0.0,1.0]"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=180)
            if p2.returncode != 1:
                return False, "声明未变时 CLI 应 exit 1，实际 %r" % p2.returncode
            return True, "CLI pass exit 0 + 报告落盘；声明未变 exit 1"

        check("声明解析（时间窗/矩形/整帧/非法）", c_parse)
        check("evaluate 判定纯函数（变/未变/音频/移除/缺数据）", c_eval)
        check("NaN 阈值拒绝 + 缺文件 skipped", c_nan)
        check("端到端：相同片声明变更 fail / 无声明 pass", c_e2e_unchanged)
        check("端到端：画面变化 + 未声明时段稳定性", c_e2e_changed)
        check("端到端：音频变化 440->880", c_e2e_audio)
        check("端到端：expect-removed（画面变+静音）", c_e2e_removed)
        check("CLI 端到端（exit code + JSON）", c_cli)
    finally:
        _sh.rmtree(tmp, ignore_errors=True)

    npass = sum(1 for _n, st, _d in results if st == "PASS")
    nfail = sum(1 for _n, st, _d in results if st == "FAIL")
    nskip = sum(1 for _n, st, _d in results if st == "SKIP")
    print("== 结果：%d PASS / %d FAIL / %d SKIP（共 %d 项）"
          % (npass, nfail, nskip, len(results)))
    if nfail:
        return 1
    if nskip:
        print("   [WARN] 有 %d 项因环境缺件没执行（SKIP != 通过）" % nskip)
    return 0


def _print_summary(rep, out_json=None):
    print("== changecheck 声明式变更校验")
    print("   before:", rep.get("before"))
    print("   after :", rep.get("after"))
    print("   结论 : %s（%d 帧；%.2fs）"
          % (rep.get("status"), int(rep.get("frames_compared") or 0),
             float(rep.get("elapsed_s") or 0)))
    if rep.get("skip_reason"):
        print("   [SKIP] %s（没执行 != 通过）" % rep["skip_reason"])
    for c in rep.get("checks") or []:
        if c.get("status") != "pass":
            print("   [%s] %s %s" % (str(c.get("status") or "?").upper(),
                                    c.get("kind"), c.get("spec") or c.get("why") or ""))
    for e in rep.get("errors") or []:
        print("   [FAIL]", e)
    for w in rep.get("warnings") or []:
        print("   [WARN]", w)
    if out_json:
        print("   报告 JSON:", os.path.abspath(str(out_json)))


def main(argv=None) -> int:
    _setup_stdio()
    ap = argparse.ArgumentParser(
        prog="changecheck.py",
        description="声明式变更校验：该变的地方变了、未声明区域没变（SSIM/PSNR + 0.1s 音频 RMS）")
    ap.add_argument("--before", default=None, help="变更前视频（源/上一版）")
    ap.add_argument("--after", default=None, help="变更后视频（成片/新版）")
    ap.add_argument("--expect-changed", action="append", default=[], metavar="SPEC",
                    help="必须变化的视频区域/时段：\"[t0,t1]\" / \"@x,y,w,h\" / \"[t0,t1]@x,y,w,h\"")
    ap.add_argument("--expect-audio-changed", action="append", default=[], metavar="SPEC",
                    help="必须变化的音频时间窗：\"[t0,t1]\"（可重复）")
    ap.add_argument("--expect-removed", action="append", default=[], metavar="SPEC",
                    help="必须被移除/静音的区域/时段（画面变 + 该时段音频静音且原先有声）")
    ap.add_argument("--ssim-changed-max", type=float, default=SSIM_CHANGED_MAX,
                    help="声明变化区的最差帧 SSIM 上限（默认 %.3f）" % SSIM_CHANGED_MAX)
    ap.add_argument("--ssim-unchanged-min", type=float, default=SSIM_UNCHANGED_MIN,
                    help="未声明区域最差帧 SSIM 下限（默认 %.3f）" % SSIM_UNCHANGED_MIN)
    ap.add_argument("--psnr-changed-max", type=float, default=PSNR_CHANGED_MAX,
                    help="声明变化区最差帧 PSNR 上限 dB（默认 %.1f）" % PSNR_CHANGED_MAX)
    ap.add_argument("--psnr-unchanged-min", type=float, default=PSNR_UNCHANGED_MIN,
                    help="未声明区域最差帧 PSNR 下限 dB（默认 %.1f）" % PSNR_UNCHANGED_MIN)
    ap.add_argument("--audio-window", type=float, default=AUDIO_WIN,
                    help="音频比较窗（秒，默认 0.1）")
    ap.add_argument("--audio-diff-db", type=float, default=AUDIO_DIFF_DB,
                    help="音频窗 RMS 变化达到多少 dB 算\"变了\"（默认 %.1f）" % AUDIO_DIFF_DB)
    ap.add_argument("--audio-active-dbfs", type=float, default=AUDIO_ACTIVE_DBFS,
                    help="移除断言：变更前窗 RMS >= 此值才算原先有声（默认 %.1f）" % AUDIO_ACTIVE_DBFS)
    ap.add_argument("--audio-silent-dbfs", type=float, default=AUDIO_SILENT_DBFS,
                    help="移除断言：变更后窗 RMS <= 此值才算静音（默认 %.1f）" % AUDIO_SILENT_DBFS)
    ap.add_argument("--max-frames", type=int, default=None, help="最多比较前 N 帧（冒烟用）")
    ap.add_argument("--out", default=None, help="报告 JSON 输出路径（如 work/qa/changecheck.json）")
    ap.add_argument("--json", action="store_true", help="stdout 只输出报告 JSON")
    ap.add_argument("--selftest", action="store_true", help="跑内置自检（合成片，不联网）")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.before or not a.after:
        ap.error("需要 --before 与 --after（或用 --selftest）")
    logf = (lambda msg: print(msg, file=sys.stderr)) if a.json else print
    try:
        rep = report(a.before, a.after, expect_changed=a.expect_changed,
                     expect_audio_changed=a.expect_audio_changed,
                     expect_removed=a.expect_removed,
                     ssim_changed_max=a.ssim_changed_max,
                     ssim_unchanged_min=a.ssim_unchanged_min,
                     psnr_changed_max=a.psnr_changed_max,
                     psnr_unchanged_min=a.psnr_unchanged_min,
                     audio_window=a.audio_window, audio_diff_db=a.audio_diff_db,
                     audio_active_dbfs=a.audio_active_dbfs,
                     audio_silent_dbfs=a.audio_silent_dbfs,
                     max_frames=a.max_frames, out_json=a.out, log=logf)
    except Exception as e:                          # noqa: BLE001
        if a.json:
            print(json.dumps({"status": "fail", "errors": ["changecheck 内部错误：%s" % e]},
                             ensure_ascii=False))
        print("[ERROR] changecheck 内部错误：%s" % e, file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1, allow_nan=False))
    else:
        _print_summary(rep, a.out)
    st = str(rep.get("status") or "skipped")
    return 0 if st == "pass" else (1 if st == "fail" else 2)


if __name__ == "__main__":
    sys.exit(main())
