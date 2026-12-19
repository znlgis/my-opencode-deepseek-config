# -*- coding: utf-8 -*-
"""footagekit.py — 素材剪辑生产线（footage 模式）的取材层。

这条线解决"有现成画面素材时怎么出片"：素材可以是网上下载的视频片段、
电影/纪录片镜头，也可以是一张张图片。它与"零素材代码生成"（PIL 逐帧画）并列，
两条线共用同一套底盘（TTS 实测时长、采样级混音、loudnorm、QA 报告）。

为什么要单独一层（而不是塞进 filmkit）：
  * filmkit 假设"每一帧都由 draw_frame 画出来"，所以它没有"源文件时间码"这个概念；
    素材线的全部复杂度都在"哪个源的第几秒"，这是另一套契约。
  * 素材线独有的坑（烧录字幕/台标水印/分段下载没有音轨/转写定位的编码问题）
    必须集中在一处，否则会散进每个工程的脚本里，每次都重踩。

本模块负责：契约读取 -> 素材体检 -> 画面治理建议 -> 下载/落地 -> 转写 -> 关键词定位。
剪辑（时间轴/EDL/切镜/拼接/混音/字幕）在 footageedit.py；命令行入口在 footage.py。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import filmkit  # noqa: E402  （同目录同级模块：零拷贝，拷走 scripts/ 就能用）

SR = 48000
VIDEO_EXT = (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
AUDIO_EXT = (".m4a", ".mp3", ".aac", ".wav", ".opus", ".flac")


def log(msg):
    """进度一律走 stderr，stdout 留给 --json 的机器可读输出。"""
    print(msg, file=sys.stderr, flush=True)


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


# ============================================================================
# 1. 契约
# ============================================================================

def load_footage(path):
    """读 footage.json（或直接给 dict）。

    这里只拦"结构上的硬错误"（缺字段 / id 重复 / shot 指向不存在的 source）。
    字段级与合规级校验交给 footageqa.py 的 F 门禁——"能跑"和"合格"必须分开，
    否则一个坏配置要么静默跑通、要么在渲染中途炸。
    """
    if isinstance(path, dict):
        d = dict(path)
        base = Path.cwd()
    else:
        p = Path(path)
        if not p.is_file():
            raise SystemExit("找不到 footage.json：%s" % p)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            raise SystemExit("footage.json 不是合法 JSON：%s" % e) from None
        base = p.parent
    if not isinstance(d, dict):
        raise SystemExit("footage.json 顶层必须是对象")
    if not str(d.get("title") or "").strip():
        raise SystemExit("footage.json 缺 title")
    lines = d.get("lines")
    if not isinstance(lines, list) or not lines:
        raise SystemExit("footage.json 的 lines 必须是非空数组")
    seen = set()
    for ln in lines:
        if not isinstance(ln, dict):
            raise SystemExit("lines[] 里有一项不是对象")
        lid = str(ln.get("id") or "").strip()
        if not lid:
            raise SystemExit("lines[] 有一项缺 id")
        if lid in seen:
            raise SystemExit("lines[] 的 id 重复：%s" % lid)
        seen.add(lid)
        if not str(ln.get("text") or "").strip():
            raise SystemExit("lines[%s] 缺 text（朗读文本）" % lid)
    srcs = d.get("sources")
    if not isinstance(srcs, list) or not srcs:
        raise SystemExit("footage.json 的 sources 必须是非空数组（至少一个素材源）")
    ids = set()
    for s in srcs:
        sid = str(s.get("id") or "").strip()
        if not sid:
            raise SystemExit("sources[] 有一项缺 id")
        if sid in ids:
            raise SystemExit("sources[] 的 id 重复：%s" % sid)
        ids.add(sid)
        if not (s.get("path") or s.get("url")):
            raise SystemExit("sources[%s] 必须给 path（本地文件）或 url（远程）" % sid)
        # kind 的 enum 以前只写在 schema 里，运行期没人执行：写 "movie-garbage" 也能过。
        # fail-closed 才能让"契约"名副其实（schema 是给人和编辑器的，执行者是本函数）。
        kind = str(s.get("kind") or "video").strip().lower()
        if kind not in ("video", "audio", "image"):
            raise SystemExit("sources[%s].kind=%r 非法（video / audio / image）"
                             % (sid, s.get("kind")))
    for ln in lines:
        shot = ln.get("shot")
        if not shot:
            continue
        if not isinstance(shot, dict):
            raise SystemExit("lines[%s].shot 必须是对象" % ln.get("id"))
        if str(shot.get("source") or "") not in ids:
            raise SystemExit("lines[%s].shot.source=%r 不在 sources 里"
                             % (ln.get("id"), shot.get("source")))
    sub = d.get("subtitle")
    if isinstance(sub, dict):
        fam = str(sub.get("family") or "").strip().lower()
        # family 的 enum 同理：写错族名 filmkit 会静默退 sans，那正是 schema 注释想防的事。
        if fam and fam not in ("sans", "serif", "kai", "round"):
            raise SystemExit("subtitle.family=%r 非法（sans / serif / kai / round）" % sub.get("family"))
    d["_base"] = str(base)
    return d


def source_map(footage):
    return {str(s["id"]): s for s in footage["sources"]}


# 落地台账缓存：{台账绝对路径: (mtime, data)}。source_path 会被每一镜调用一次，
# 不缓存就是每个镜头读一遍盘；mtime 变了自动重读，不会拿旧台账。
_FETCH_LEDGER_CACHE = {}


def _fetch_ledger_path(footage):
    """落地台账的固定位置：<footage.json 所在目录>/dl/fetch.json。

    为什么不放 --work：fetch / probe / transcribe / cut 是**不同进程**，各自只拿得到
    footage 路径；放 work 里就必须给每个调用点再加一个参数，而漏传就会退回"素材不存在"
    （这正是 fetch.json 只写不读那一次的事故：下载成功，全链仍报缺素材）。
    """
    base = Path(footage.get("_base") or Path.cwd())
    return base / "dl" / "fetch.json"


def _read_fetch_ledger(footage):
    """读落地台账；没有/读坏都返回空 dict（调用方退回"按约定推导落点"）。"""
    p = _fetch_ledger_path(footage)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    hit = _FETCH_LEDGER_CACHE.get(str(p))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    data = data if isinstance(data, dict) else {}
    _FETCH_LEDGER_CACHE[str(p)] = (mtime, data)
    return data


def _write_fetch_ledger(footage, data):
    p = _fetch_ledger_path(footage)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        _FETCH_LEDGER_CACHE[str(p)] = (p.stat().st_mtime, data)
    except OSError:
        pass


def _rel_to_base(base, path):
    """台账里优先存相对 footage.json 的路径：换机器/挪目录后台账仍然有效。"""
    p = Path(path).resolve()
    try:
        return p.relative_to(Path(base).resolve()).as_posix()
    except ValueError:
        return str(p)


def remember_fetch(footage, src, path):
    """把下载产物的**真实**路径写回落地台账（dl/fetch.json）。

    为什么必须写：yt-dlp 的落地名带扩展名（.webm/.mkv），而按 URL 文件名只能推出一个
    无扩展名路径；下载成功、后面全链却报"素材不存在"就是这么来的。台账是契约的一部分：
    fetch 写、probe/transcribe/cut/门禁读。
    """
    sid = str((src or {}).get("id") or "").strip()
    if not sid:
        return ""
    base = Path(footage.get("_base") or Path.cwd())
    p = Path(path)
    data = dict(_read_fetch_ledger(footage))
    data[sid] = {"path": _rel_to_base(base, p),
                 "bytes": int(p.stat().st_size) if p.exists() else 0,
                 "fetched": _now()}
    _write_fetch_ledger(footage, data)
    return str(p)


def source_path(footage, src):
    """素材源的本地路径（那是**真实**落地点，不是按 URL 猜出来的名字）。

    取法（按可信度）：
      1. sources[].path —— 用户指定的本地文件（离线可复现）；
      2. dl/fetch.json 台账 —— fetch 落地的真实路径（yt-dlp 会加扩展名）；
      3. 推导落点 dl/<源id>_<URL文件名> —— 带 source id，同一页面的不同 section
         各有各的文件。
    旧实现按 URL 文件名落成 dl/<文件名>：同一页面两个 section 的 URL 完全一样
    （只有 --download-sections 的时间窗不同），第二个源看到 dst 已存在就"跳过"，
    成片里两段是同一个画面——而日志写的是"已存在（跳过）"，看不出是错的。
    """
    base = Path(footage.get("_base") or Path.cwd())
    if src.get("path"):
        p = Path(str(src["path"]))
        return p if p.is_absolute() else (base / p)
    sid = str(src.get("id") or "").strip() or "src"
    rec = _read_fetch_ledger(footage).get(sid) or {}
    if rec.get("path"):
        q = Path(str(rec["path"]))
        return q if q.is_absolute() else (base / q)
    url = str(src.get("url") or "")
    name = Path(urllib.parse.urlparse(url).path).name or "media"
    dst = base / "dl" / ("%s_%s" % (sid, name))
    legacy = base / "dl" / name
    # 兼容老工程：旧版落地在 dl/<URL文件名>。只有当这个 URL **只被一个源使用**时才认旧名；
    # 多个源共用同一 URL 时认旧名，正是"第二个源静默复用第一个画面"那个坑。
    if not dst.exists() and legacy.exists():
        same_url = [s for s in (footage.get("sources") or [])
                    if str(s.get("url") or "") == url]
        if len(same_url) <= 1:
            return legacy
    return dst


def parse_crop(treatment):
    """treatment.crop -> (w, h, x, y)；没写或写坏返回 None。

    统一解析入口：cut 的几何预检、F2/F3 的可见区判定、matchstyle 的抽样必须用
    **同一把尺子**。三处各写一份解析，迟早有一处把 "w:h:x:y" 记成别的顺序。
    """
    c = str((treatment or {}).get("crop") or "").strip()
    parts = c.split(":")
    if len(parts) != 4:
        return None
    try:
        w, h, x, y = (int(float(p)) for p in parts)
    except ValueError:
        return None
    return w, h, x, y


# 旋转 -> 归一化到显示空间的 transpose 滤镜（实测标定，不是按"看起来像"猜的）：
# 造 320x240 + -display_rotation 90 的素材，分别用 -noautorotate + transpose=1/2 抽帧，
# 与 ffmpeg 自动旋转出的帧逐像素比：90° 只有 transpose=2 完全一致（差 0.00），
# -90°/270° 则是 transpose=1，±180° 用两次 transpose=1。
# ffprobe 返回的是"逆时针为正"的元数据（-display_rotation 270 会被归一成 -90），
# 所以这里按它的实际取值分档，而不是按数学角度想象。
_ROT_TO_TRANSPOSE = {90: "transpose=2", 180: "transpose=1,transpose=1",
                     -90: "transpose=1", 270: "transpose=1", -180: "transpose=1,transpose=1",
                     -270: "transpose=2"}


def _probe_rotation(path):
    """读视频流的旋转元数据（度）；读不出返回 0。

    为什么必须单独问：ffprobe 默认的 -show_entries stream=width,height 不含 side_data。
    手机竖拍素材容器里常是 1920x1080 + rotation 90，**显示**却是 1080x1920。
    素材线的 crop / 字幕带 / 水印框都写在显示空间，宽高颠倒会直接让 crop 越界
    （ffmpeg 报 rc=-22），或者在"没写 crop"时给一个横过来的整帧，结论全反。
    兼容老封装：side_data 没有 rotation 时退回 tags.rotate（老 mp4 只写这个）。
    """
    try:
        p = filmkit._run([filmkit.ffprobe_path(), "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream_side_data=rotation:stream_tags=rotate",
                          "-of", "json", str(path)])
    except Exception:                      # noqa: BLE001 —— 探不到旋转不该让体检失败
        return 0
    if getattr(p, "returncode", 1) != 0:
        return 0
    try:
        raw = json.loads((p.stdout or b"").decode("utf-8", "replace") or "{}")
        st = ((raw.get("streams") or [{}])[0]) or {}
    except (ValueError, TypeError, AttributeError):
        return 0
    for sd in st.get("side_data_list") or []:
        if isinstance(sd, dict) and sd.get("rotation") not in (None, ""):
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                continue
    tags = st.get("tags") or {}
    try:
        if tags.get("rotate") not in (None, ""):
            return int(round(float(tags.get("rotate"))))
    except (TypeError, ValueError):
        pass
    return 0


def rotation_filter(rotation):
    """旋转元数据 -> transpose 滤镜串（"" = 不需要转）。给 cut 和预览共用。

    取模后再查表：ffprobe 的 -270/270、-180/180 是同一件事，表里两个方向都登记了，
    取模只留 {90,180,270}，避免调用方传负数时静默不转。
    """
    try:
        rot = int(rotation or 0) % 360
    except (TypeError, ValueError):
        return ""
    return _ROT_TO_TRANSPOSE.get(rot, "")


def display_size(width, height, rotation):
    """原始宽高 + 旋转 -> 显示宽高（90/270 宽高互换）。"""
    try:
        w, h, r = int(width or 0), int(height or 0), int(rotation or 0)
    except (TypeError, ValueError):
        return 0, 0
    if abs(r) % 180 == 90:
        return h, w
    return w, h


# ============================================================================
# 2. probe：素材体检
# ============================================================================

def probe_file(path):
    """素材体检：时长 / 视频流 / 音频流 / 有无音轨 / 是否图片。

    返回的 has_audio 很关键：视频站的分段下载（--download-sections）常常**只给视频流**，
    等到混音阶段才发现"原声是空的"，那时已经切了几十个镜头。所以在探针阶段就报出来。
    """
    p = Path(path)
    if not p.exists():
        raise SystemExit("素材不存在：%s" % p)
    raw = filmkit.probe(str(p)) or {}
    fmt = raw.get("format") or {}
    dur = float(fmt.get("duration") or 0.0)
    vs, aus = [], []
    for s in raw.get("streams") or []:
        if s.get("codec_type") == "video":
            fps = str(s.get("r_frame_rate") or "0/1")
            try:
                num, den = fps.split("/")
                fps_v = round(float(num) / float(den), 3) if float(den) else 0.0
            except Exception:
                fps_v = 0.0
            vs.append({"codec": s.get("codec_name"), "w": int(s.get("width") or 0),
                       "h": int(s.get("height") or 0), "fps": fps_v})
        elif s.get("codec_type") == "audio":
            aus.append({"codec": s.get("codec_name"), "sr": s.get("sample_rate"),
                        "channels": s.get("channels")})
    is_image = p.suffix.lower() in IMAGE_EXT
    if not vs and not aus:
        # ffprobe 读不出任何流：多半是下载得到错误页 / 0 字节文件 / 编码不认识的容器。
        # 以前这里静默返回 dur=0，后面 check_edl 因为 dur 为假值跳过越界判定，
        # 到 cut 才炸成 "ffmpeg 失败"，看不出根因。物料层的坑就该在物料层报。
        raise SystemExit("素材不可识别（ffprobe 读不出任何音视频流）：%s\n"
                         "  常见原因：下载得到错误页 / 文件被截断 / 0 字节。"
                         "先用 ffprobe 验真再重下" % p)
    # 宽高单独提到顶层：F2/F3 判"没写 crop 时的可见区"要用它（源整帧），
    # 埋在 video[0] 里调用方还得自己兼容各种结构。
    v0 = vs[0] if vs else {}
    width, height = int(v0.get("w") or 0), int(v0.get("h") or 0)
    # 旋转元数据必须记下来：竖拍素材的宽高在容器里是横的，显示是竖的。
    # width/height 保留**原始**（容器里写的），display_width/height 是观众看到的画幅；
    # 素材线所有 crop / 字幕带 / 水印框坐标都写在显示空间 —— 这次修的 F2 就是这个。
    rotation = _probe_rotation(p) if vs else 0
    disp_w, disp_h = display_size(width, height, rotation)
    return {"path": str(p), "dur": round(dur, 3), "video": vs, "audio": aus,
            "width": width, "height": height,
            "rotation": rotation,
            "display_width": disp_w, "display_height": disp_h,
            "has_audio": bool(aus), "is_image": is_image,
            "is_audio_only": bool(aus) and not vs,
            "size": int(fmt.get("size") or 0)}


def probe_all(footage):
    """批量体检 sources，写 work/sources.json。"""
    out = {}
    for sid, src in source_map(footage).items():
        p = source_path(footage, src)
        if not p.exists():
            out[sid] = {"path": str(p), "missing": True}
            log("  [missing] %s -> %s" % (sid, p))
            continue
        info = probe_file(p)
        out[sid] = info
        # 旋转过的源把显示尺寸和角度一起打出来：竖拍素材的容器宽高与实际画幅相反，
        # 只打印 1920x1080 会让人以为材料是横的，接着写错 crop。
        dims = ("%dx%d@%g" % (info["video"][0]["w"], info["video"][0]["h"],
                              info["video"][0]["fps"])) if info["video"] else "audio-only"
        if info.get("rotation"):
            dims += "（旋转 %d° -> 显示 %dx%d）" % (info["rotation"],
                                                  info["display_width"], info["display_height"])
        log("  %-12s %7.1fs  %s  audio=%s  %s" % (
            sid, info["dur"], dims,
            "yes" if info["has_audio"] else "NO",
            p.name))
    return out


# ============================================================================
# 3. 画面治理（treatment）
# ============================================================================

def suggest_treatment(info, video=None):
    """给一份保守的治理建议：底部 12% 当字幕带、右上 20%x8% 当水印区。

    这只是**建议**，不自动生效：写进 footage.json 的 treatment 才算数。
    为什么不自动套：有些片的字幕在画面正中（舞台剧/访谈），
    自动裁底部反而把字幕切成两半——治理参数必须由人看一帧再定。

    只在**真的需要治理**时才给建议（2026-11 实测的教训）：
    56 个源全是 1920x1080、无烧字幕无台标，probe 照样给每个源打两行"裁顶部 86px 水印带、
    底部 130px 字幕带" → 112 行纯噪声，还诱导人把裁切写进 footage.json（真写进去就是白裁）。
    判据是尺寸/比例对不对得上输出画布：尺寸够且比例一致 = 默认无需治理。
    """
    if not info.get("video"):
        return {"crop": None, "reason": "没有视频流，无需治理", "needs_crop": False}
    # 用**显示**宽高建议 crop：crop 在显示空间执行，竖拍素材按容器宽高算出来的
    # 字幕带/水印框会整个错位（1920x1080 的带子贴在 1080x1920 画面上）。
    w = int(info.get("display_width") or info["video"][0]["w"])
    h = int(info.get("display_height") or info["video"][0]["h"])
    if not w or not h:
        return {"crop": None, "reason": "读不到源宽高，无法给治理建议", "needs_crop": False}
    ow = int((video or {}).get("width") or 1920)
    oh = int((video or {}).get("height") or 1080)
    same_ratio = abs(w / float(h) - ow / float(oh)) <= 0.01 * (ow / float(oh))
    big_enough = w >= ow * 0.9 and h >= oh * 0.9
    if same_ratio and big_enough:
        return {"crop": None, "needs_crop": False,
                "reason": "源 %dx%d 与输出 %dx%d 同比例且尺寸够，无需裁切"
                          % (w, h, ow, oh)}
    sub_top = int(h * 0.88)
    cut_bottom = h - sub_top
    cut_top = int(h * 0.08)
    keep_h = h - cut_top - cut_bottom
    keep_h -= keep_h % 2
    if keep_h <= 0 or keep_h % 2:
        keep_h = h
        cut_top = 0
    wm = [int(w * 0.80), 0, w - int(w * 0.80), int(h * 0.08)]
    why = ("源 %dx%d 与输出 %dx%d %s" % (w, h, ow, oh,
                                      "比例不同" if not same_ratio else "尺寸不足"))
    return {"crop": "%d:%d:0:%d" % (w, keep_h, cut_top),
            "needs_crop": True,
            "reason": "%s；若原片带烧录字幕/台标，可裁掉顶部 %dpx 与底部 %dpx，保留 %dx%d"
                      % (why, cut_top, cut_bottom, w, keep_h),
            # 这两个声明值是要**粘进 footage.json** 的：F2/F3 用它们做几何判定，
            # 不依赖"画面看起来像不像有字幕"这种不可靠的图像指标。
            # 注意：这是"如果真有字幕/水印，就在这个区间"，不是断言一定有。
            "burned_subs": {"y0": sub_top, "y1": h},
            "watermark": {"x": wm[0], "y": wm[1], "w": wm[2], "h": wm[3]},
            "assumed_sub_band": [0, sub_top, w, cut_bottom]}


# 图片源的运动预设：静帧直接 -loop 1 铺满整镜 = 一张死图停 3~7 秒，
# 违反"每 3~6 秒要有视觉变化"的审美准则。这里用 zoompan 给静帧加缓推/平移。
# 只对**图片源**生效：视频源有自己的运动，再叠一层是画蛇添足。
MOTION_KINDS = ("in", "out", "pan-left", "pan-right", "pan-up", "pan-down")


def treatment_for(footage, src):
    """单个源最终生效的 treatment = 全片 treatment 深合并 sources[].treatment。

    为什么需要按源覆盖：全片一套 crop 假设所有素材分辨率/宽高比一致。真实素材是混的
    （4:3 档案片 + 竖屏手机 + 2.39 宽银幕），同一套 crop 会把有的裁掉半张脸、有的留一圈黑边。
    浅合并（dict 更新）足够：crop/scale/color/motion 都是平铺标量或字符串，不需要递归。
    """
    base = dict(footage.get("treatment") or {})
    per = (src or {}).get("treatment") or {}
    if not isinstance(per, dict):
        raise SystemExit("sources[].treatment 必须是对象（收到 %r）" % (per,))
    unknown = [k for k in per if k not in ("crop", "scale", "color", "letterbox_color", "motion")]
    if unknown:
        raise SystemExit("sources[].treatment 有未知字段 %s（允许：crop/scale/color/"
                         "letterbox_color/motion）—— 写错的键不能静默失效" % unknown)
    base.update(per)
    return base


def _motion_params(motion):
    """归一化 treatment.motion，返回 (kind, from, to) 或 None（不写 motion）。"""
    if not motion:
        return None
    if isinstance(motion, str):
        motion = {"kind": motion}
    if not isinstance(motion, dict):
        raise SystemExit("treatment.motion 必须是对象或预设名（收到 %r）" % (motion,))
    kind = str(motion.get("kind") or "in").strip().lower()
    if kind in ("zoom-in", "zoomin", "push-in"):
        kind = "in"
    elif kind in ("zoom-out", "zoomout", "pull-out"):
        kind = "out"
    if kind not in MOTION_KINDS:
        raise SystemExit("treatment.motion.kind 只能是 %s（收到 %r）"
                         % ("/".join(MOTION_KINDS), kind))
    is_pan = kind.startswith("pan-")
    # 默认取景：推镜 1.0->1.12；拉镜 1.12->1.0；平移两端同为 1.12（要留位移余量）
    if is_pan:
        d_from = d_to = 1.12
    elif kind == "out":
        d_from, d_to = 1.12, 1.0
    else:
        d_from, d_to = 1.0, 1.12
    try:
        z_from = float(motion["from"]) if motion.get("from") is not None else d_from
        z_to = float(motion["to"]) if motion.get("to") is not None else d_to
    except (TypeError, ValueError):
        raise SystemExit("treatment.motion.from/to 必须是数字（收到 %r / %r）"
                         % (motion.get("from"), motion.get("to"))) from None
    if z_from < 1.0 or z_to < 1.0:
        raise SystemExit("treatment.motion.from/to 必须 >= 1.0（1.0 = 原始取景；"
                         "小于 1 会让画面露出边缘）：收到 %r / %r" % (z_from, z_to))
    if kind in ("pan-left", "pan-right", "pan-up", "pan-down"):
        # 平移必须留出位移余量：zoom=1.0 时 iw-iw/zoom=0，画面**一点都不动**（静默失效，
        # 实测首末帧 0 像素差异）。所以平移给一个 1.12 的默认取景，并给 1.02 的硬下限；
        # 两端同一个 zoom，避免"边平移边推镜"的晃动感。
        if z_from <= 1.0 and z_to <= 1.0:
            z_from = z_to = 1.12
        z = max(1.02, z_from)
        z_from = z_to = z
    return kind, z_from, z_to


def build_treatment_filter(treatment, video, motion=None, frames=None, src_rotation=0):
    """把 treatment 编译成 ffmpeg 滤镜串（切镜与抽帧共用同一份，避免"预览和成片不一样"）。

    src_rotation：源的旋转元数据（probe 记录值）。非 0 时先 transpose 把画面转正，
    之后的 crop/zoompan/pad 坐标才是观众看到的显示空间；调用方（cut）同时要传
    -noautorotate，否则 ffmpeg 会自动转一次、这里再转一次（转两遍=转错）。

    treatment 字段（都可选，按顺序应用）：
      crop      "w:h:x:y"          先裁（去字幕/水印/去黑边）
      scale     "w:h"              再缩放（默认等比缩到输出宽）
      letterbox "w:h:x:y:color"    补遮幅（默认 pad 到输出画布，颜色取 letterbox_color）
      color     "eq=..."           最后调色（统一不同素材的色差）
      fps       数字               帧率（默认取 video.fps）
      motion    对象/预设名         仅静帧源：in/out/pan-*，from/to 是 zoom 倍数

    motion 与 frames 必须成对出现：zoompan 的步长要按**本镜帧数**算，没有帧数就退化成
    静态（宁可不动，也不要动错）。抽帧预览拿不到帧数，所以只对切镜生效。
    """
    vw = int(video.get("width") or 1920)
    vh = int(video.get("height") or 1080)
    fps = video.get("fps") or 30
    chain = []
    # 旋转归一放最前面：之后所有坐标（crop / zoompan 的 iw/ih / pad）都在显示空间。
    rot_filter = rotation_filter(src_rotation)
    if rot_filter:
        chain.append(rot_filter)
    crop = str(treatment.get("crop") or "").strip()
    if crop:
        parts = crop.split(":")
        if len(parts) != 4:
            raise SystemExit("treatment.crop 必须是 w:h:x:y 四段（收到 %r）" % crop)
        try:
            [int(float(x)) for x in parts]
        except ValueError:
            raise SystemExit("treatment.crop 四段都必须能转成数字（收到 %r）" % crop) from None
        chain.append("crop=" + crop)

    # 静帧运动（只对图片源生效，由调用方传 motion + frames）：先把画面放大到 2x 画布再裁回，
    # 留出推镜余量；zoompan 的 z/x/y 按**本镜帧数**线性推进，所以同一镜重渲一定同结果。
    motion_done = False
    if motion and frames:
        # motion + scale 同现 = 两套"输出尺寸"互相打架：zoompan 的 s=vw:vh 已经定死画幅，
        # 再 scale 一次等于把推镜后的画面二次缩放、推镜倍数全部失真。fail-closed：
        # 要人删掉一个，而不是像旧实现那样静默丢掉 treatment.scale。
        if str(treatment.get("scale") or "").strip():
            raise SystemExit("treatment.motion 与 treatment.scale 不能同时写："
                             "motion 已决定输出画幅（zoompan s=%dx%d），再 scale 会让"
                             "推镜倍数失真。删掉 scale，或把该源改成静态用法" % (vw, vh))
        kind, z_from, z_to = _motion_params(motion)
        n = max(2, int(frames))
        span = max(1, n - 1)
        if kind == "in":
            zexpr = "%g+(%g)*on/%d" % (z_from, z_to - z_from, span)
            xexpr, yexpr = "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
        elif kind == "out":
            zexpr = "%g+(%g)*on/%d" % (z_from, z_to - z_from, span)
            xexpr, yexpr = "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
        elif kind == "pan-right":
            zexpr = "%g" % z_from
            xexpr, yexpr = "(iw-iw/zoom)*on/%d" % span, "(ih-ih/zoom)/2"
        elif kind == "pan-left":
            zexpr = "%g" % z_from
            xexpr = "(iw-iw/zoom)*(1-on/%d)" % span
            yexpr = "(ih-ih/zoom)/2"
        elif kind == "pan-down":
            zexpr = "%g" % z_from
            xexpr = "(iw-iw/zoom)/2"
            yexpr = "(ih-ih/zoom)*on/%d" % span
        else:                                   # pan-up
            zexpr = "%g" % z_from
            xexpr = "(iw-iw/zoom)/2"
            yexpr = "(ih-ih/zoom)*(1-on/%d)" % span
        ow, oh = vw * 2, vh * 2
        chain.append("scale=%d:%d:force_original_aspect_ratio=increase:flags=lanczos"
                     % (ow, oh))
        chain.append("crop=%d:%d" % (ow, oh))
        # d=1：每个输入帧出一帧，on 就是输出帧号；精确出 n 帧由调用方的 -frames:v 保证
        chain.append("zoompan=z='%s':x='%s':y='%s':d=1:s=%dx%d:fps=%s"
                     % (zexpr, xexpr, yexpr, vw, vh, fps))
        # 关键：这里**不再提前 return**。旧实现在此直接返回滤镜串，把下面的 scale+pad
        # 收尾整段跳过——motion 段的 letterbox pad 丢了，拼接处与静态段对不齐，
        # 而且没有任何日志说明"这一段的 treatment 少应用了一项"。
        motion_done = True

    scale = str(treatment.get("scale") or "").strip()
    # contain 标记：不写 crop 时改用 ffmpeg 的 force_original_aspect_ratio=decrease，
    # 由 ffmpeg 按**素材原始宽高比**缩到能放进输出画布的最大尺寸，再居中 pad 补边。
    # 以前这里在"没有 crop"时把缩放宽高算成输出画布本身的宽高，等于强行拉伸：
    # 4:3 档案片、竖屏手机素材、2.39:1 宽银幕全被拉扁变形，而 docstring 承诺"不拉伸"。
    # 用 ffmpeg 原语而不是自己算：源宽高不必传进来（调用方没有它），也不会有取整误差。
    contain = False
    if motion_done:
        # motion 已输出 vw×vh：仍走一遍 contain+pad 收尾，保证"运动"不会绕过画面治理
        # 的统一收尾（pad 在这里是幂等的，但滤镜链与静态段保持同一形状，改收尾不必改两处）。
        contain = True
    elif not scale:
        if crop:
            # 有 crop：取景窗宽高比已知，按宽度缩、高度由比例反推，不拉伸。
            cw = int(float(crop.split(":")[0]))
            chh = int(float(crop.split(":")[1]))
            if cw and chh:
                scale = "%d:%d" % (vw, max(2, int(round(vw * chh / cw))))
        else:
            contain = True
    if scale:
        try:
            sw, sh = [int(float(x)) for x in scale.split(":")[:2]]
        except ValueError:
            raise SystemExit("treatment.scale 必须是 w:h 两段数字（收到 %r）" % scale) from None
        if sh > vh:      # 超高就按高度贴边，避免 pad 失败
            sw = max(2, int(round(sw * vh / float(sh))))
            sh = vh
        if sw % 2:
            sw += 1
        if sh % 2:
            sh += 1
        chain.append("scale=%d:%d:flags=lanczos" % (sw, sh))
        color = str(treatment.get("letterbox_color") or "0x0b0c0e")
        chain.append("pad=%d:%d:0:%d:color=%s" % (vw, vh, max(0, (vh - sh) // 2), color))
    elif contain:
        # 不写 crop 也不写 scale：contain（等比放进画布）+ 居中补边，绝不拉伸。
        color = str(treatment.get("letterbox_color") or "0x0b0c0e")
        chain.append("scale=%d:%d:force_original_aspect_ratio=decrease:flags=lanczos"
                     % (vw, vh))
        chain.append("pad=%d:%d:(ow-iw)/2:(oh-ih)/2:color=%s" % (vw, vh, color))
    color_eq = str(treatment.get("color") or "").strip()
    if color_eq:
        chain.append(color_eq)
    # motion 分支的 zoompan 自带 fps 参数，再挂一个 fps= 是重复滤镜（不是错误，但会让
    # 同一段画面多经一次时基换算；静态分支才需要显式统一帧率）。
    if not motion_done:
        chain.append("fps=%s" % fps)
    chain.append("setsar=1")
    chain.append("format=yuv420p")
    return ",".join(chain)


# ============================================================================
# 4. fetch：下载/落地
# ============================================================================

# ---- 4.1 素材缓存（检索结果 / 下载产物）----
#
# 三件套（参考 MoneyPrinterTurbo 的做法，按本仓库的边界收紧）：
#   * SHA-256 key —— 同一次检索 / 同一个 URL 在多次运行之间落到同一个条目；
#   * TTL（默认 24h）—— 素材站直链会过期、编码也会换，缓存不能当永久档案；
#   * 临时文件 + os.replace 原子发布 —— 中断/失败绝不留下"看着像缓存"的半截文件；
#   * 同 key 并发按 key 分片加锁合并 —— 两个进程同时要同一个素材时只下一次。
#
# 边界（写死在这里，免得后来人顺手扩）：
#   * 只缓存**检索结果**与**下载到本地的素材文件**；
#   * **不缓存转写结果** —— transcribe 有自己的内容指纹缓存（_cache_key），
#     两套缓存混在一起，会让"换模型不重转"那类事故重新长出来；
#   * 缓存只决定"要不要真的联网"，不改变产物内容：命中与未命中落地的文件字节相同，
#     EDL / 时间轴 / 门禁结论因此都不变。
CACHE_DIR_ENV = "VIDEO_STUDIO_FOOTAGE_CACHE"
CACHE_TTL_ENV = "VIDEO_STUDIO_FOOTAGE_CACHE_TTL"
CACHE_OFF_ENV = "VIDEO_STUDIO_FOOTAGE_CACHE_OFF"
DEFAULT_CACHE_TTL_S = 24 * 3600
# 同 key 并发合并：等锁上限。超时**不报错**，退回自己下载——缓存是省时间的手段，
# 不能变成出片的新单点（宁可多下一次，不要卡住整条线）。
CACHE_LOCK_TIMEOUT_S = 120.0
# 陈旧判定比等待上限长得多：真在下载时可能几分钟不碰锁文件，判早了会把活锁收尸，
# 两个进程于是同时下同一个 key——那正是合并机制要防的事。
CACHE_LOCK_STALE_S = 900.0


def _env_flag(name):
    """环境变量是否显式打开（1/true/yes/on）。缺省或其它值都算没开。"""
    return str(os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def cache_enabled():
    """缓存总开关（默认开）。VIDEO_STUDIO_FOOTAGE_CACHE_OFF=1 关闭。"""
    return not _env_flag(CACHE_OFF_ENV)


def cache_ttl_s():
    """缓存 TTL（秒，默认 24h）；<=0 表示不过期。

    非法值退回默认并在 stderr 告警：静默取一个数字会让人以为 TTL 生效了。
    """
    raw = str(os.environ.get(CACHE_TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_CACHE_TTL_S
    try:
        return float(raw)
    except ValueError:
        log("  [WARN] %s=%r 不是数字，按默认 %d 秒"
            % (CACHE_TTL_ENV, raw, DEFAULT_CACHE_TTL_S))
        return float(DEFAULT_CACHE_TTL_S)


def cache_root(work=None, root=None, enabled=None):
    """缓存根目录；返回 None = 本次不读写缓存。

    默认 <cwd>/work/.cache/footage（与 footage.py 的 --work 缺省一致）：缓存属于
    "一次出片的工作区"，放 work 里就跟着工程走、删 work 即清干净；放系统临时目录
    会被跨次清理打掉（缓存就失去意义），放用户 HOME 又越界写盘。
    覆盖顺序：root 参数 > VIDEO_STUDIO_FOOTAGE_CACHE > work 参数 > 缺省。
    """
    if enabled is False or not cache_enabled():
        return None
    if root is not None:
        return Path(root)
    env = str(os.environ.get(CACHE_DIR_ENV) or "").strip()
    if env:
        return Path(env)
    if work is not None:
        return Path(work) / ".cache" / "footage"
    return Path.cwd() / "work" / ".cache" / "footage"


def cache_key(namespace, payload):
    """缓存键 = SHA-256(命名空间 + 规范化 JSON 载荷)。

    为什么不用内置 hash()：它按进程随机化（PYTHONHASHSEED），跨进程的磁盘缓存会全废。
    为什么用 SHA-256 而不是转写缓存那种 sha1 短键：两套缓存要能一眼区分；这里的键是
    "内容地址"，也不该留前缀碰撞的余量。sort_keys=True 让字段顺序不影响键。
    """
    blob = json.dumps({"ns": namespace, "payload": payload},
                      ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _cache_entry(root, key, ext=".bin"):
    """缓存条目路径：(实体, 元数据)。<root>/<key 前两位>/<key><ext> 与 <key>.json。

    分片是为了别把几百个素材平铺在一个目录里（Windows 上目录遍历和删除都会明显变慢）；
    元数据单独一份，命中时读一个小 json 就能判 TTL，不必 stat 大文件。
    """
    root = Path(root)
    ext = str(ext or "").strip() or ".bin"
    if not ext.startswith("."):
        ext = "." + ext
    shard = root / key[:2]
    # 元数据必须用**独立后缀**：ext 取 ".json" 时（检索结果缓存）
    # key.json 同时是实体和元数据的话，写元数据会把检索结果本体覆盖掉，
    # 命中读回来的就是元数据而不是结果——一次真实踩过的坑（selftest 第 8 条现在守着它）。
    return shard / (key + ext), shard / (key + ".meta.json")


def _tmp_sibling(dst):
    """同目录的唯一临时名：os.replace 只在**同一文件系统**内是原子的，跨盘会退化成拷贝。"""
    dst = Path(dst)
    return dst.parent / (".%s.tmp.%d.%d" % (dst.name, os.getpid(), time.time_ns()))


def _publish_file(dst, write_fn):
    """原子发布：write_fn(句柄) 写完 -> fsync -> os.replace 到 dst。

    任何异常（包括 Ctrl-C 的 KeyboardInterrupt）都先删临时文件再抛出：
    失败绝不留下"看着像缓存"的半截文件，这是缓存能被信任的前提。
    """
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_sibling(dst)
    try:
        with open(str(tmp), "wb") as fh:
            write_fn(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp), str(dst))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return dst


def _write_meta(meta_path, doc):
    body = json.dumps(doc, ensure_ascii=False, indent=1).encode("utf-8")
    _publish_file(meta_path, lambda fh: fh.write(body))


def _file_sha256(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(str(path), "rb") as fh:
        while True:
            buf = fh.read(chunk)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def cache_store(root, key, src, *, ext=".bin", meta=None):
    """把**已经完整落地**的 src 发布成缓存条目，返回 {path, bytes, sha256}。

    只在"下载成功且产物通过校验"之后才调用：失败路径根本走不到这里，
    所以缓存里不会出现半截文件（原子发布再保证一次）。
    """
    if root is None:
        return None
    src = Path(src)
    digest = _file_sha256(src)
    size = int(src.stat().st_size)
    data_path, meta_path = _cache_entry(root, key, ext)

    def _copy(fh):
        with open(str(src), "rb") as rf:
            shutil.copyfileobj(rf, fh, 1024 * 1024)

    _publish_file(data_path, _copy)
    doc = {"key": key, "bytes": size, "sha256": digest,
           "created": time.time(), "created_at": _now(),
           "source": str(src), "entry": str(data_path)}
    doc.update(meta or {})
    _write_meta(meta_path, doc)
    return {"path": str(data_path), "bytes": size, "sha256": digest}


def cache_lookup(root, key, ext=".bin", *, ttl=None, now=None):
    """查缓存：有效返回实体路径，未命中/过期返回 None（过期条目顺手回收）。

    判定顺序：实体存在且非空 -> 元数据可读（拿 created）-> TTL 未过。
    过期直接删而不是留着：素材几十上百 MB，过期不删等于把磁盘当无限。
    """
    if root is None:
        return None
    data_path, meta_path = _cache_entry(root, key, ext)
    try:
        if not data_path.is_file() or data_path.stat().st_size <= 0:
            return None
    except OSError:
        return None
    created = None
    try:
        doc = json.loads(meta_path.read_text(encoding="utf-8"))
        created = float((doc or {}).get("created"))
    except (OSError, ValueError, TypeError):
        created = None
    if created is None:
        # 没有元数据的老条目：退回实体 mtime 判 TTL（不能直接当永不过期）。
        try:
            created = data_path.stat().st_mtime
        except OSError:
            return None
    if ttl is None:
        ttl = cache_ttl_s()
    if ttl and ttl > 0:
        cur = time.time() if now is None else float(now)
        if cur - created > float(ttl):
            cache_drop(root, key, ext)
            return None
    return data_path


def cache_drop(root, key, ext=".bin"):
    """删掉一条缓存。删失败不算错（别的进程可能正在读同一份）。"""
    if root is None:
        return False
    data_path, meta_path = _cache_entry(root, key, ext)
    gone = False
    for p in (data_path, meta_path):
        try:
            p.unlink()
            gone = True
        except OSError:
            pass
    return gone


def cache_serve(hit, dst):
    """把命中条目原子复制到 dst（命中时要的正是"文件出现在 dl/ 下"）。

    为什么拷贝而不是硬链接：dl/ 下的文件随后会被 ffmpeg 读、也可能被 --force 重下覆盖，
    硬链接会让"重下换了内容、缓存条目跟着变"，两边共用一个 inode 的隐性耦合不值得省。
    """
    if hit is None:
        return None
    dst = Path(dst)

    def _copy(fh):
        with open(str(hit), "rb") as rf:
            shutil.copyfileobj(rf, fh, 1024 * 1024)

    return _publish_file(dst, _copy)


def cache_json(root, key, producer, *, ext=".json", ttl=None, extra=None):
    """检索结果缓存：命中直接返回解析后的 JSON，未命中调用 producer() 再落缓存。

    只给**检索结果**这类"可重算但不该重复联网"的中间结果用（比如按关键词搜素材站
    返回的候选清单）。producer 抛异常时**不写缓存**：把失败结果缓存下来比没有缓存更坏，
    下一次会拿一份"上次失败"的记录当检索结果。
    """
    hit = cache_lookup(root, key, ext, ttl=ttl)
    if hit is not None:
        try:
            return json.loads(Path(hit).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log("  [WARN] 检索结果缓存读不出来，按未命中重算：%s（%s）" % (hit, exc))
            cache_drop(root, key, ext)
    data = producer()
    if root is not None:
        try:
            data_path, meta_path = _cache_entry(root, key, ext)
            body = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
            _publish_file(data_path, lambda fh: fh.write(body))
            doc = {"key": key, "bytes": len(body),
                   "sha256": hashlib.sha256(body).hexdigest(),
                   "created": time.time(), "created_at": _now(), "kind": "json"}
            doc.update(extra or {})
            _write_meta(meta_path, doc)
        except OSError as exc:
            log("  [WARN] 检索结果缓存写入失败（不影响本次）：%s" % exc)
    return data


def _cache_lock_path(root, key):
    """同 key 的锁文件：<root>/.locks/<key 前两位>/<key>.lock。

    按 key 前两位分片：不同 key 落在不同子目录，互不争抢；同 key 的并发请求
    必然落在同一个文件上，才能合并成"只下一次"。
    """
    return Path(root) / ".locks" / key[:2] / (key + ".lock")


def _acquire_cache_lock(path, *, timeout=CACHE_LOCK_TIMEOUT_S,
                        stale_s=CACHE_LOCK_STALE_S, poll=0.05):
    """抢同 key 的锁：抢到返回锁文件路径，等超时返回 None（调用方退回自己下载）。

    用 os.open(O_CREAT|O_EXCL) 建锁，与 lockfile.py 同口径；区别是这里**愿意等**
    （等别人下完就能直接命中），而 work 级锁是"抢不到就停手"。
    """
    p = str(path)
    parent = os.path.dirname(os.path.abspath(p))
    if parent:
        os.makedirs(parent, exist_ok=True)
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(p)
            except OSError:
                age = 0.0
            if age > float(stale_s):
                # 持锁进程崩了（或被 kill -9）：收尸后重试。收尸失败也无所谓，
                # 下一轮会再判一次，最坏是等满 timeout 后自己下。
                try:
                    os.remove(p)
                except OSError:
                    pass
                continue
            if time.time() >= deadline:
                return None
            time.sleep(poll)
        except OSError:
            return None
        else:
            try:
                os.write(fd, ("pid=%d %s" % (os.getpid(), _now())).encode("utf-8"))
            finally:
                os.close(fd)
            return p


def _release_cache_lock(path):
    """只删自己持有的锁（内容里的 pid 对不上就不动）。"""
    if not path:
        return False
    try:
        with open(str(path), "rb") as fh:
            body = fh.read(200).decode("utf-8", "replace")
    except OSError:
        return False
    if ("pid=%d " % os.getpid()) not in body:
        return False
    try:
        os.remove(str(path))
        return True
    except OSError:
        return False


def have_ytdlp():
    """检测 yt-dlp（外部命令）。返回可用的调用前缀，或 None。

    为什么不写成 Python 依赖：视频站的签名与风控变化快，只有持续更新的 yt-dlp 跟得上；
    把它当外部命令，技能本体就仍然只有 stdlib + numpy/PIL，缺它也只是"这一路走不了"，
    本地文件与直链两条路照常可用（这两条才是可复现的那两条）。
    """
    for cmd in (["yt-dlp", "--version"], [sys.executable, "-m", "yt_dlp", "--version"]):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=60)
            if p.returncode == 0 and (p.stdout or "").strip():
                return " ".join(cmd)
        except Exception:
            continue
    return None


def _http_download(url, dst, *, referer=None, user_agent=None, timeout=180):
    """流式下载：先写 .part，成功后原子替换（断网不会把已有好文件截成 0 字节）。"""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url)
    req.add_header("User-Agent", user_agent or
                   "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
    if referer:
        req.add_header("Referer", referer)
    tmp = dst.with_suffix(dst.suffix + ".part")
    with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(262144)
            if not chunk:
                break
            f.write(chunk)
    size = tmp.stat().st_size
    if size <= 1024:
        # 错误页也会以 200 落盘（HTML 只有几百字节）。小于 1KB 的"视频"一定是垃圾，
        # 直接删掉并报错，别让它混进 sources.json 变成 dur=0 的假素材。
        try:
            tmp.unlink()
        except OSError:
            pass
        raise SystemExit("下载产物只有 %d 字节，不可能是媒体文件（错误页/拦截页？）：%s"
                         % (size, url[:120]))
    os.replace(tmp, dst)
    return dst


def _fetch_uncached(footage, src, *, force=False, format_sel=None):
    """把一个素材源落地成本地文件，返回 {path, skipped, bytes}（path 是**真实**路径）。

    本函数只管"真的去拿文件"；缓存（命中 / 合并 / 原子发布）在外面的 download() 里。
    拆开是为了缓存能单独测（--selftest 全程不联网），下载逻辑不必为测试改成可注入。

    三条路径（按可复现性排序）：
      1. 本地 path —— 直接可用，离线可复现（推荐用于回归样例）
      2. 直链 —— urllib 流式下载
      3. 站点页面 —— yt-dlp（支持 sections 只下时间窗、format_sel 选清晰度）

    落地成功后一律写回 dl/fetch.json（remember_fetch）：yt-dlp 的产物带扩展名，
    光靠 URL 文件名推不出真实路径；不写回台账，fetch 之后的每个阶段都会报"素材不存在"。
    """
    dst = source_path(footage, src)
    if dst.exists() and dst.stat().st_size > 1024 and not force:
        log("  [skip] %s 已存在（%.1f MB）" % (dst.name, dst.stat().st_size / 1048576.0))
        remember_fetch(footage, src, dst)
        return {"path": str(dst), "skipped": True, "bytes": dst.stat().st_size}
    if src.get("path"):
        raise SystemExit("sources[%s].path 指向的文件不存在：%s" % (src.get("id"), dst))
    url = str(src.get("url") or "")
    if not url:
        raise SystemExit("sources[%s] 既没有本地文件也没有 url" % src.get("id"))
    headers = src.get("headers") or {}
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    kind = str(src.get("kind") or "").lower()
    if ext in (VIDEO_EXT + AUDIO_EXT + IMAGE_EXT) and not src.get("sections"):
        log("  [http] %s -> %s" % (url[:120], dst.name))
        _http_download(url, dst, referer=headers.get("Referer"),
                       user_agent=headers.get("User-Agent"))
        remember_fetch(footage, src, dst)
        return {"path": str(dst), "skipped": False, "bytes": dst.stat().st_size}
    ytdlp = have_ytdlp()
    if not ytdlp:
        raise SystemExit(
            "该源需要 yt-dlp（非直链），本机没有：\n"
            "  安装：python -m pip install -U yt-dlp\n"
            "  或自己下好文件，把 sources[%s].path 指向本地文件（推荐：可复现、可离线）\n"
            % src.get("id"))
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 落地名 = dl/<源id>_<URL文件名>.<真实扩展名>：源 id 必须在文件名里，
    # 否则同一页面的两个 section（URL 相同）会落到同一个文件、第二个静默复用第一个画面。
    stem = dst.with_suffix("")
    args = ytdlp.split() + ["--no-playlist", "--no-warnings",
                            "-o", str(stem) + ".%(ext)s"]
    for a, b in (src.get("sections") or []):
        args += ["--download-sections", "*%ss-%ss" % (a, b)]
    fs = format_sel or src.get("format_sel")
    if not fs:
        # 默认串只留一份（_DEFAULT_FORMAT_SEL）：它同时进缓存键（_fetch_spec），
        # 两处各写一份的话，改了下载器的默认值而缓存键没跟，就会拿旧清晰度的缓存当新结果。
        fs = "ba" if kind == "audio" else _DEFAULT_FORMAT_SEL
    args += ["-f", fs]
    if headers.get("Referer"):
        args += ["--referer", headers["Referer"]]
    if headers.get("User-Agent"):
        args += ["--user-agent", headers["User-Agent"]]
    args.append(url)
    log("  [yt-dlp] %s ..." % " ".join(args[:6]))
    p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise SystemExit("yt-dlp 失败（exit=%d）：\n%s"
                         % (p.returncode, (p.stderr or "")[-1500:]))
    # 不用 glob(stem.name + ".*")：URL 文件名里常带 [ ] * 这类字符，会被当成通配符匹配到
    # 别的源的文件（那样"下载成功"其实是拿错了画面）。按前缀精确比。
    cand, prefix = [], stem.name + "."
    try:
        for c in dst.parent.iterdir():
            if c.is_file() and c.name.startswith(prefix) \
                    and c.suffix.lower() not in (".part", ".ytdl"):
                cand.append(c)
    except OSError:
        cand = []
    if not cand:
        raise SystemExit("yt-dlp 报成功但找不到产物：%s.*" % stem)
    best = max(cand, key=lambda q: q.stat().st_size)
    remember_fetch(footage, src, best)
    return {"path": str(best), "skipped": False, "bytes": best.stat().st_size}


_DEFAULT_FORMAT_SEL = "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720]/bv*+ba"


def _fetch_spec(src, url, format_sel=None):
    """整理一次下载"影响结果的全部输入"，缓存键与下载器共用同一份口径。

    缓存键漏参数是缓存类事故的常见来源（改参数不生效，或两个不同请求共用一份结果）。
    把"算键用的字段"和"真正下发的参数"绑在同一个 dict 上，新增参数时只改一处。
    direct 的判定必须与 _fetch_uncached 里那条 if 完全同式：两处判得不一样，
    yt-dlp 专用参数就会漏进直链分支的键里（或反之），造成缓存误共用。
    """
    headers = src.get("headers") or {}
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    kind = str(src.get("kind") or "").lower()
    sections = list(src.get("sections") or [])
    direct = bool(ext in (VIDEO_EXT + AUDIO_EXT + IMAGE_EXT) and not sections)
    fmt = format_sel or src.get("format_sel")
    if not fmt:
        fmt = "ba" if kind == "audio" else _DEFAULT_FORMAT_SEL
    return {"url": url, "headers": headers, "ext": ext or ".bin", "kind": kind,
            "sections": sections, "direct": direct, "fmt": fmt,
            "referer": headers.get("Referer"),
            "user_agent": headers.get("User-Agent"),
            "key": {"url": url, "kind": kind, "sections": sections,
                    # 直链分支不用 format_sel：不放进键，否则同一个直链会因调用方
                    # 顺手传的 format_sel 不同而命中不了自己的缓存。
                    "format_sel": None if direct else fmt,
                    "referer": headers.get("Referer"),
                    "user_agent": headers.get("User-Agent")}}


def download(footage, src, *, force=False, format_sel=None, work=None, use_cache=None):
    """把一个素材源落地成本地文件，返回 {path, skipped, bytes[, cached]}。

    在 _fetch_uncached 外面套一层素材缓存（SHA-256 键 + TTL + 原子发布 + 同 key 锁合并）。
    开关与目录见 4.1 的 CACHE_* 常量：
      * work 缺省时缓存放 <cwd>/work/.cache/footage；
      * use_cache=False 或 VIDEO_STUDIO_FOOTAGE_CACHE_OFF=1 时完全不碰缓存，
        行为与加缓存之前一致（返回 dict 也不多任何键）。
    """
    dst = source_path(footage, src)
    root = cache_root(work=work, enabled=use_cache)
    url = str(src.get("url") or "")
    # 缓存关闭 / 本地文件源 / 没有 url：原样走老路径（失败也由老路径报它自己的错）。
    if root is None or src.get("path") or not url:
        return _fetch_uncached(footage, src, force=force, format_sel=format_sel)
    # dl 下已经是完整文件：老逻辑会打 [skip]，这时再打一行 cache 只会让状态含混。
    if dst.exists() and dst.stat().st_size > 1024 and not force:
        return _fetch_uncached(footage, src, force=force, format_sel=format_sel)

    spec = _fetch_spec(src, url, format_sel)
    key = cache_key("fetch", spec["key"])

    def _hit_result():
        return {"path": str(dst), "skipped": False,
                "bytes": dst.stat().st_size, "cached": True}

    def _serve(hit, tag):
        """命中 -> 原子复制到 dl/。复制失败（目标被占用等）退回真实下载，不中断出片。"""
        try:
            cache_serve(hit, dst)
        except OSError as exc:
            log("  [WARN] 素材缓存命中但落地失败（%s），退回真实下载：%s" % (tag, exc))
            return False
        log("  [cache] HIT  %s <- %s（%.1f MB，key=%s）"
            % (dst.name, hit, hit.stat().st_size / 1048576.0, key[:12]))
        remember_fetch(footage, src, dst)
        return True

    def _store(got):
        try:
            info = cache_store(root, key, got, ext=spec["ext"],
                               meta={"url": spec["url"], "kind": spec["kind"],
                                     "sections": spec["sections"],
                                     "format_sel": spec["fmt"]})
            log("  [cache] STORE %s（%.1f MB，sha256=%s…，key=%s）"
                % (got.name, info["bytes"] / 1048576.0, info["sha256"][:12], key[:12]))
        except OSError as exc:
            log("  [WARN] 素材缓存写入失败（不影响本次出片）：%s" % exc)

    if force:
        # --force = "别信任何已有结果"：连缓存一起忽略，重下完后把缓存刷新成最新。
        res = _fetch_uncached(footage, src, force=True, format_sel=format_sel)
        _store(Path(res["path"]))
        res["cached"] = False
        return res

    hit = cache_lookup(root, key, spec["ext"])
    if hit is not None and _serve(hit, "直查"):
        return _hit_result()
    lock = _acquire_cache_lock(_cache_lock_path(root, key))
    try:
        # 等锁期间别人可能已经下完并写好缓存：二次检查才能真的"只下一次"。
        hit = cache_lookup(root, key, spec["ext"])
        if hit is not None and _serve(hit, "等锁后"):
            return _hit_result()
        log("  [cache] MISS %s（key=%s）" % (dst.name, key[:12]))
        if lock is None:
            log("  [cache] 等同 key 的下载超时，本次自己下（不阻塞出片）")
        res = _fetch_uncached(footage, src, force=force, format_sel=format_sel)
        _store(Path(res["path"]))
        res["cached"] = False
        return res
    finally:
        _release_cache_lock(lock)



# ============================================================================
# 素材预算：按片长反算"至少要有几个不同素材源"
# ============================================================================
# 为什么需要它：素材线最容易偷懒的地方是"一路指同一个源"——40 个镜头全来自
# 2 张图，片子里每一秒都是同一张画在平移。QA 的 F1..F8 一条都拦不住它
# （EDL 不越界、没有字幕残留、音画等长、有出处），交付时只能靠人肉发现。
# 实测反例：一部 6 分 25 秒的片子用了 2 个来源，门禁全绿。
#
# 口径（用户拍板）：
#   * 推荐密度 3 个独立来源 / 分钟 -> 低于它 pass + warning（画面重复度偏高）
#   * 硬下限 2 个 / 分钟           -> 低于它 fail（不许静默放过）
#   * 再短的片子也不许少于 3 个来源（否则就是"一张图 + 字幕"）
SOURCE_PER_MIN_RECOMMENDED = 3
SOURCE_PER_MIN_MINIMUM = 2
SOURCE_ABS_MINIMUM = 3


def source_budget(total_sec, *, per_min_recommended=SOURCE_PER_MIN_RECOMMENDED,
                  per_min_minimum=SOURCE_PER_MIN_MINIMUM,
                  absolute_minimum=SOURCE_ABS_MINIMUM):
    """按片长算素材预算：{recommended: 推荐数, minimum: 硬下限, total_sec, per_min}。

    推荐值与硬下限**分开算**：推荐 3/min 是"画面不重复"的舒服线，硬下限 2/min
    是"明显偷懒"的红线。只留一个数的话，要么放过 2 张图，要么把正常片拦死。
    """
    import math
    t = max(0.0, float(total_sec or 0.0))
    minutes = t / 60.0
    recommended = max(absolute_minimum, int(math.ceil(minutes * per_min_recommended - 1e-9)))
    minimum = max(absolute_minimum, int(math.ceil(minutes * per_min_minimum - 1e-9)))
    minimum = min(minimum, recommended)
    return {"total_sec": round(t, 3), "per_min": per_min_recommended,
            "recommended": recommended, "minimum": minimum,
            "fresh_shot_sec": round(t / max(1, recommended), 2)}


def source_usage(edl):
    """EDL 的素材使用情况：distinct 源数 / 每源镜头数 / 最长连续同源 / 重复取景窗。

    只看 shot.source，不看文件名——同一张图被切成多个视频片段仍算**一个**来源，
    这正是"素材量不足"最容易被伪装的地方（把一张图切成 40 段也算 40 个镜头）。
    """
    shots = list((edl or {}).get("shots") or [])
    per_src, max_run, run_src, run = {}, 0, None, 0
    for s in shots:
        sid = str(s.get("source") or "")
        per_src[sid] = per_src.get(sid, 0) + 1
        if sid == run_src:
            run += 1
        else:
            run_src, run = sid, 1
        max_run = max(max_run, run)
    # 重复取景窗：同源且 at 相差 < 0.5s，说明是同一个画面被反复用
    dupes = 0
    by_src = {}
    for s in shots:
        by_src.setdefault(str(s.get("source") or ""), []).append(float(s.get("at") or 0.0))
    for _sid, ats in by_src.items():
        ats.sort()
        for a, b in zip(ats, ats[1:]):
            if b - a < 0.5:
                dupes += 1
    return {"shots": len(shots), "distinct": len(per_src),
            "per_source": per_src, "max_consecutive": max_run,
            "duplicate_windows": dupes}

def fetch_all(footage, *, force=False, work=None, use_cache=None):
    """批量落地所有素材源；work/use_cache 透传给 download 的素材缓存。

    带默认值是为了不改调用方（footage.py 现在只传 force）：缺省时缓存落在
    <cwd>/work/.cache/footage，想跟 --work 对齐的调用方再显式传 work。
    """
    out = {}
    for sid, src in source_map(footage).items():
        log("== fetch %s" % sid)
        out[sid] = download(footage, src, force=force, work=work, use_cache=use_cache)
    return out


# ============================================================================
# 5. transcribe：转写（素材线的"字幕轨"，也是定位镜头的唯一可靠依据）
# ============================================================================

def _decode_pcm(path, sr=16000):
    """ffmpeg 解成 float32 单声道 PCM。

    为什么不用 faster_whisper 自带的 decode_audio：它依赖 PyAV，而 PyAV 与
    faster_whisper 的版本组合经常对不上（实测 av.open(metadata_errors=...) 直接 TypeError）。
    自己用 ffmpeg 解一次只占极小成本，却把"环境一不匹配整条门禁就崩"的坑绕开。
    """
    p = subprocess.run([filmkit.FFMPEG, "-v", "error", "-i", str(path), "-vn",
                        "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                       capture_output=True)
    if p.returncode != 0:
        raise SystemExit("解码失败（%s）：%s"
                         % (path, p.stderr.decode("utf-8", "replace")[-800:]))
    import numpy as np
    return np.frombuffer(p.stdout, dtype=np.float32).copy()


def _cache_key(items):
    h = hashlib.sha1()
    for it in items:
        h.update(str(it).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def transcribe(media, work, *, model="small", lang="zh", force=False,
               allow_missing=False, source_id=None):
    """转写音轨/视频 -> work/transcripts/<key>.json，带内容指纹缓存。

    缓存键 = 文件名 + 大小 + mtime + 模型 + 语种。改素材或换模型都不会复用旧转写
    （"文件存在就用"这种缓存是会骗人的，TTS 那边踩过一次）。
    """
    media = Path(media)
    if not media.exists():
        raise SystemExit("要转写的文件不存在：%s" % media)
    st = media.stat()
    key = _cache_key([media.name, st.st_size, int(st.st_mtime), model, lang])
    out = Path(work) / "transcripts" / (key + ".json")
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists() and not force:
        # 只在"真的转写过"时复用。以前 enabled:false 的跳过记录也走同一路径缓存，
        # 于是第一次用 --allow-missing-asr 跳过之后，装了 faster-whisper 也不会重转——
        # 用户以为转写在跑，其实一直在复用一条"没转"的记录。
        try:
            cached = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if isinstance(cached, dict) and cached.get("enabled") is not False:
            log("  [skip] 复用转写 %s" % out.name)
            return cached
        log("  [asr] 旧缓存是跳过记录（enabled=false），本次重新转写")
    try:
        import faster_whisper  # noqa: F401
        has_fw = True
    except Exception:
        has_fw = False
    if not has_fw:
        if not allow_missing:
            raise SystemExit(
                "没装 faster-whisper，无法转写（素材线靠它定位镜头）：\n"
                "  python -m pip install -U faster-whisper\n"
                "  已经手填了 lines[].shot.at/len 的话，加 --allow-missing-asr 跳过转写")
        log("  [WARN] 没装 faster-whisper：跳过转写（定位退化为手填时间码）")
        data = {"schema": 1, "enabled": False, "segs": [], "dur": 0.0,
                "model": model, "lang": lang, "src": str(media),
                "skipped": "faster-whisper 不可用", "created": _now()}
        out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return data
    t0 = time.time()
    log("  [asr] 解码 %s" % media.name)
    # 采样率只写一次：_decode_pcm 的默认 sr 与这里算时长用的除数必须是同一个常量，
    # 否则改 sr 参数后时长会静默算错（16k 是 ASR 侧口径，与音频总线的 48k 无关）。
    asr_sr = 16000
    audio = _decode_pcm(media, sr=asr_sr)
    dur = len(audio) / float(asr_sr)
    log("  [asr] %.1fs 音频，加载模型 %s" % (dur, model))
    from faster_whisper import WhisperModel
    m = WhisperModel(model, device="cpu", compute_type="int8")
    it, info = m.transcribe(audio, language=(lang or None), vad_filter=True,
                            beam_size=1, condition_on_previous_text=False)
    segs = []
    for s in it:
        segs.append({"a": round(float(s.start), 2), "b": round(float(s.end), 2),
                     "t": (s.text or "").strip()})
        if len(segs) % 200 == 0:
            log("  [asr] %d 句 @ %.0fs" % (len(segs), time.time() - t0))
    data = {"schema": 1, "enabled": True, "src": str(media), "source_id": source_id,
            "dur": round(dur, 2), "model": model, "lang": lang,
            "lang_detected": getattr(info, "language", None),
            "cost_s": round(time.time() - t0, 1), "created": _now(), "segs": segs}
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    log("  [asr] %d 句 -> %s（%.0fs）" % (len(segs), out.name, data["cost_s"]))
    return data


# ============================================================================
# 6. locate：关键词定位（内容 -> 时间码）
# ============================================================================

def locate(transcript, keywords, *, n=12, min_dur=0.0, max_dur=60.0, window=None):
    """在转写里按关键词找候选时间码，按命中数排序。

    中文关键词**不要走 shell 命令行参数**：Windows 控制台是 GBK，
    python x.py "茅台" 传进来的字符串已经是乱码，在 UTF-8 文本里永远 0 命中。
    这个坑在一次真实出片里直接导致误判"转写里没有这个词"。所以定位只走本函数，
    或把关键词写进 JSON 再读。

    window=(a, b) 先把范围收敛到某段时间——比堆关键词有效得多
    （地名容易转错，"茅台/毛台"、"娄山关/楼山关"混着出现）。
    """
    segs = transcript.get("segs") or []
    hits = []
    for i, s in enumerate(segs):
        dur = float(s["b"]) - float(s["a"])
        if dur < min_dur or dur > max_dur:
            continue
        if window and (float(s["b"]) < window[0] or float(s["a"]) > window[1]):
            continue
        text = str(s.get("t") or "")
        matched = [k for k in keywords if k and k in text]
        if not matched:
            continue
        ctx = "".join(str(segs[j].get("t") or "")
                      for j in range(max(0, i - 1), min(len(segs), i + 2)))
        hits.append({"a": s["a"], "b": s["b"], "text": text, "score": len(matched),
                     "matched": matched, "context": ctx[:160]})
    hits.sort(key=lambda h: (-h["score"], h["a"]))
    return hits[:n]


def locate_report(hits, keywords=None):
    """把候选排成 UTF-8 文本（控制台乱码，所以由调用方写文件或直接进 --json）。"""
    lines = []
    if keywords:
        lines.append("关键词: %s" % " / ".join(keywords))
    if not hits:
        lines.append("（无命中。先确认转写是否覆盖该时间窗；中文关键词不要走 shell 参数）")
        return "\n".join(lines)
    for h in hits:
        lines.append("%8.2f-%8.2f  score=%d  %s" % (h["a"], h["b"], h["score"], h["text"][:60]))
    return "\n".join(lines)


# ============================================================================
# 7. selftest：素材缓存三件套的回归（--selftest 用）
# ============================================================================

def _selftest():
    """内置回归：命中复用 / TTL 过期 / 原子发布 / 关闭开关 / 同 key 锁合并 / 失败不缓存。

    纯标准库、不联网、不碰真实 work（全程临时目录），秒级返回。
    只测缓存层，不测下载：下载要联网，而缓存的价值恰恰是"命中时不用联网"，
    所以把缓存和下载拆成两层（download / _fetch_uncached）正是为了让这里能离线跑。
    """
    import tempfile

    # 被管道/文件重定向时切 UTF-8：用例名是中文，Windows 控制台默认 cp936 会直接抛编码错。
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass

    total = [0, 0]

    def check(name, ok, detail=""):
        total[0] += 1
        if not ok:
            total[1] += 1
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                            ("  -> " + str(detail)) if detail else ""))

    # 自检必须在受控环境里跑：外部若设了 CACHE_* 变量，测出来的就不是默认行为。
    saved_env = {k: os.environ.get(k) for k in (CACHE_DIR_ENV, CACHE_TTL_ENV, CACHE_OFF_ENV)}
    for k in saved_env:
        os.environ.pop(k, None)
    try:
        payload = {"url": "https://example.invalid/a.mp4", "kind": "video"}
        k1 = cache_key("fetch", payload)
        k2 = cache_key("fetch", {"kind": "video", "url": "https://example.invalid/a.mp4"})
        k3 = cache_key("fetch", {"url": "https://example.invalid/b.mp4", "kind": "video"})
        check("cache_key 是 64 位 SHA-256 十六进制",
              len(k1) == 64 and all(c in "0123456789abcdef" for c in k1), k1[:16])
        check("cache_key 对字段顺序不敏感", k1 == k2, "%s vs %s" % (k1[:12], k2[:12]))
        check("cache_key 随输入变化", k1 != k3, k1[:12])

        with tempfile.TemporaryDirectory(prefix="footagekit-cache-") as tmp:
            root = Path(tmp)
            origin = root / "origin.bin"
            origin.write_bytes(b"frame" * 1024)

            # 1) 写入 -> 命中 -> 复制到目标：命中路径字节必须与写入时一致
            info = cache_store(root, k1, origin, ext=".mp4", meta={"url": payload["url"]})
            hit = cache_lookup(root, k1, ".mp4")
            check("写入后可命中且字节一致",
                  hit is not None and Path(str(hit)).read_bytes() == origin.read_bytes(),
                  info["sha256"][:12] if info else None)
            out = root / "dl" / "a.mp4"
            cache_serve(hit, out)
            check("命中复制到 dl/ 且字节一致",
                  out.is_file() and out.read_bytes() == origin.read_bytes(), out)

            # 2) TTL：未过 -> 命中；过期 -> 未命中且条目被回收
            check("TTL 内命中", cache_lookup(root, k1, ".mp4", ttl=3600) is not None)
            check("TTL 过期判未命中",
                  cache_lookup(root, k1, ".mp4", ttl=60, now=time.time() + 3600) is None)
            data_path, meta_path = _cache_entry(root, k1, ".mp4")
            check("过期条目被回收（实体与元数据都删）",
                  not data_path.exists() and not meta_path.exists(),
                  "%s / %s" % (data_path.name, meta_path.name))

            # 3) TTL<=0 = 不过期（长期归档用）
            cache_store(root, k1, origin, ext=".mp4")
            check("ttl<=0 不过期",
                  cache_lookup(root, k1, ".mp4", ttl=0,
                               now=time.time() + 10 ** 9) is not None)
            cache_drop(root, k1, ".mp4")

            # 4) 原子性：写到一半抛异常 -> 目标不出现、临时文件不残留
            target = root / "atomic" / "payload.bin"

            def _half(fh):
                fh.write(b"half")
                raise RuntimeError("模拟下载中断")

            raised = False
            try:
                _publish_file(target, _half)
            except RuntimeError:
                raised = True
            leftovers = [p.name for p in target.parent.iterdir()] if target.parent.exists() else []
            check("写一半失败 -> 目标不存在", raised and not target.exists(), leftovers)
            check("写一半失败 -> 不留临时文件", not leftovers, leftovers)

            # 5) Ctrl-C 走 BaseException，同样必须清理
            def _abort(fh):
                fh.write(b"half")
                raise KeyboardInterrupt

            raised = False
            try:
                _publish_file(target, _abort)
            except KeyboardInterrupt:
                raised = True
            leftovers = [p.name for p in target.parent.iterdir()]
            check("中断（BaseException）也不留半截",
                  raised and not target.exists() and not leftovers, leftovers)

            # 6) 失败不污染已有缓存：第二次 store 失败后，旧条目仍完整可命中
            cache_store(root, k1, origin, ext=".mp4")
            before = cache_lookup(root, k1, ".mp4")
            try:
                cache_store(root, k1, root / "missing.bin", ext=".mp4")
            except OSError:
                pass
            after = cache_lookup(root, k1, ".mp4")
            check("store 失败不影响已有条目",
                  before is not None and after is not None
                  and Path(str(before)).read_bytes() == Path(str(after)).read_bytes())
            cache_drop(root, k1, ".mp4")

            # 7) 同 key 并发合并：锁被占时第二个请求等到超时返回 None（不抛、不卡死）
            lock_path = _cache_lock_path(root, k1)
            held = _acquire_cache_lock(lock_path, timeout=0.0)
            check("抢锁成功", held is not None, lock_path)
            if held is not None:
                check("同 key 第二个请求等不到就放弃（返回 None 而非抛错）",
                      _acquire_cache_lock(lock_path, timeout=0.0) is None)
                check("不同 key 落在不同锁路径",
                      _cache_lock_path(root, k3) != lock_path, _cache_lock_path(root, k3))
                check("释放只删自己持有的锁",
                      _release_cache_lock(held) and not lock_path.exists())
                again = _acquire_cache_lock(lock_path, timeout=0.0)
                check("锁释放后可重新抢到", again is not None)
                _release_cache_lock(again)

                # 持锁进程被 kill -9 的场景：mtime 超过陈旧阈值后可以被收尸
                stale = _acquire_cache_lock(lock_path, timeout=0.0)
                if stale is not None:
                    old = time.time() - (CACHE_LOCK_STALE_S + 60)
                    os.utime(str(lock_path), (old, old))
                    reclaimed = _acquire_cache_lock(lock_path, timeout=0.0)
                    check("陈旧锁可被收尸后重抢", reclaimed is not None)
                    _release_cache_lock(reclaimed)
                else:
                    check("陈旧锁用例准备", False, "抢不到锁")

            # 8) 检索结果缓存：命中不重复调用 producer；producer 失败绝不落缓存
            jkey = cache_key("search", {"q": "茅台 素材"})
            calls = [0]

            def _producer():
                calls[0] += 1
                return {"hits": [{"url": "https://example.invalid/1.mp4"}]}

            first = cache_json(root, jkey, _producer)
            second = cache_json(root, jkey, _producer)
            check("检索结果命中不重复调用 producer",
                  first == second and calls[0] == 1, "calls=%d" % calls[0])

            bad_key = cache_key("search", {"q": "这次失败了"})

            def _bad():
                raise RuntimeError("检索失败")

            raised = False
            try:
                cache_json(root, bad_key, _bad)
            except RuntimeError:
                raised = True
            check("producer 失败不写缓存",
                  raised and cache_lookup(root, bad_key, ".json") is None)

        # 9) 开关与覆盖：关闭后完全不碰缓存；env 覆盖目录 / TTL
        check("未设 env 时默认开启", cache_enabled())
        os.environ[CACHE_OFF_ENV] = "1"
        check("VIDEO_STUDIO_FOOTAGE_CACHE_OFF=1 -> cache_root 返回 None",
              cache_root(work="work") is None and cache_enabled() is False)
        os.environ.pop(CACHE_OFF_ENV, None)
        check("显式 enabled=False 同样不写缓存", cache_root(work="work", enabled=False) is None)
        check("缺省目录在 work 体系内",
              cache_root() == Path.cwd() / "work" / ".cache" / "footage", cache_root())
        check("work 参数改变缺省目录",
              cache_root(work=Path("tmp-x")) == Path("tmp-x") / ".cache" / "footage")
        custom = os.path.join("D:", "cache-root")
        os.environ[CACHE_DIR_ENV] = custom
        check("env 目录覆盖", cache_root(work=Path("tmp-x")) == Path(custom))
        os.environ.pop(CACHE_DIR_ENV, None)
        os.environ[CACHE_TTL_ENV] = "123"
        check("env TTL 覆盖", cache_ttl_s() == 123.0, cache_ttl_s())
        os.environ[CACHE_TTL_ENV] = "abc"
        check("非法 TTL 退回默认（并告警）", cache_ttl_s() == float(DEFAULT_CACHE_TTL_S),
              cache_ttl_s())
        os.environ.pop(CACHE_TTL_ENV, None)
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    print("  %d 条用例：PASS %d / FAIL %d"
          % (total[0], total[0] - total[1], total[1]))
    return 0 if total[1] == 0 else 1


def main(argv=None):
    """本模块是库，CLI 只提供 --selftest（正式入口是 python footage.py）。"""
    ap = argparse.ArgumentParser(
        description="素材取材层：契约 / probe / 治理 / fetch / 转写 / 定位")
    ap.add_argument("--selftest", action="store_true",
                    help="跑内置用例（纯标准库、不联网、<3 秒）")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    ap.error("要么 --selftest —— 本模块是库，正式入口是 python footage.py")


if __name__ == "__main__":
    sys.exit(main())
