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
import re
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
_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def valid_id(value):
    """契约里的 id 是否合法（schema: ^[A-Za-z0-9_.-]+$）。

    id 不是只给人看的标签：它会拼进 dl/<id>_<文件名>（source_path）、
    work/segs/<n>_<id>.mp4（cut_shots）和 work/tts/<id>.mp3。带路径分隔符 / .. 的
    id 能把下载或切镜写出项目与 work 目录，所以运行期必须和 schema 同口径校验。
    """
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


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
        raw_lid = ln.get("id")
        lid = str(raw_lid or "").strip()
        if not lid:
            raise SystemExit("lines[] 有一项缺 id")
        if not valid_id(raw_lid):
            raise SystemExit("lines[%s].id=%r 非法：只允许字母、数字、下划线、点、连字符"
                             "（^[A-Za-z0-9_.-]+$），首尾不能有空白（id 会拼进 tts/segs 文件名）"
                             % (lid, raw_lid))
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
        raw_sid = s.get("id")
        sid = str(raw_sid or "").strip()
        if not sid:
            raise SystemExit("sources[] 有一项缺 id")
        if not valid_id(raw_sid):
            raise SystemExit("sources[%s].id=%r 非法：只允许字母、数字、下划线、点、连字符"
                             "（^[A-Za-z0-9_.-]+$），不能用路径分隔符或 ..（id 会拼进 dl/ 文件名）"
                             % (sid, raw_sid))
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
        # clean 的布尔值不能靠 bool() 猜：字符串 "false" 是真值，会被 F2/F3 当成"已核实干净"。
        # 与 footageqa._clean_claim 同口径：不是 dict / 不是真布尔，直接当契约硬错误拒绝。
        clean = s.get("clean")
        if clean is not None:
            if not isinstance(clean, dict):
                raise SystemExit("sources[%s].clean 必须是对象（收到 %r）" % (sid, clean))
            for ck in ("burned_subs", "watermark"):
                if ck in clean and clean.get(ck) is not None and not isinstance(clean.get(ck), bool):
                    raise SystemExit("sources[%s].clean.%s 必须是 true/false（收到 %r）"
                                     % (sid, ck, clean.get(ck)))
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
               allow_missing=False, source_id=None, words=False):
    """转写音轨/视频 -> work/transcripts/<key>.json，带内容指纹缓存。

    缓存键 = 解析后的绝对路径 + 大小 + mtime_ns + 模型 + 语种。改素材或换模型都不会
    复用旧转写（"文件存在就用"这种缓存是会骗人的，TTS 那边踩过一次）。
    必须带路径：只按 basename+size+mtime 时，两个目录下同名同大小且恰好同一秒 mtime 的
    文件会撞键，第二个文件直接拿到第一个的转写（src 还指着另一个文件）。

    words=True（--asr-words）才请求词级时间戳，写顶层 "words": [{a,b,w}]（源时间轴绝对秒）。
    默认 False：既有缓存键与输出结构逐字节不变（不把词级时间戳强加给所有调用方）。
    词级时间戳是 roughcut 词级口癖/结巴与 EDL 词级不变量的输入；没有它时粗剪退化为
    句级 + 能量/停顿规则（仍可用，只是句中停顿与切点切词看不到）。
    """
    media = Path(media)
    if not media.exists():
        raise SystemExit("要转写的文件不存在：%s" % media)
    st = media.stat()
    try:
        resolved = str(media.resolve())
    except OSError:
        resolved = os.path.abspath(str(media))
    key = _cache_key([resolved, st.st_size, st.st_mtime_ns, model, lang]
                     + (["words"] if words else []))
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
                            beam_size=1, condition_on_previous_text=False,
                            word_timestamps=bool(words))
    segs, words_out = [], []
    for s in it:
        segs.append({"a": round(float(s.start), 2), "b": round(float(s.end), 2),
                     "t": (s.text or "").strip()})
        if words:
            for w in (getattr(s, "words", None) or []):
                wt = str(getattr(w, "word", "") or "").strip()
                if wt:
                    words_out.append({"a": round(float(w.start), 3),
                                      "b": round(float(w.end), 3), "w": wt})
        if len(segs) % 200 == 0:
            log("  [asr] %d 句 @ %.0fs" % (len(segs), time.time() - t0))
    data = {"schema": 1, "enabled": True, "src": str(media), "source_id": source_id,
            "dur": round(dur, 2), "model": model, "lang": lang,
            "lang_detected": getattr(info, "language", None),
            "cost_s": round(time.time() - t0, 1), "created": _now(), "segs": segs}
    if words:
        data["words"] = words_out
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    log("  [asr] %d 句 -> %s（%.0fs）" % (len(segs), out.name, data["cost_s"]))
    return data


# ============================================================================
# 6. locate：关键词定位（内容 -> 时间码）
# ============================================================================

def locate(transcript, keywords, *, n=12, min_dur=0.0, max_dur=60.0, window=None,
           scenes=None):
    """在转写里按关键词找候选时间码，按命中数排序。

    中文关键词**不要走 shell 命令行参数**：Windows 控制台是 GBK，
    python x.py "茅台" 传进来的字符串已经是乱码，在 UTF-8 文本里永远 0 命中。
    这个坑在一次真实出片里直接导致误判"转写里没有这个词"。所以定位只走本函数，
    或把关键词写进 JSON 再读。

    window=(a, b) 先把范围收敛到某段时间——比堆关键词有效得多
    （地名容易转错，"茅台/毛台"、"娄山关/楼山关"混着出现）。

    scenes：detect_scenes 的返回或场景列表（可选）。给了就在命中里附 scene/scene_a/scene_b，
    报告前面带 [镜N]；不给时输出与历史完全一致（关键词定位默认行为不变）。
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
        if scenes is not None:
            sc = scene_of(scenes, s["a"])
            if sc is not None:
                hits[-1].update({"scene": int(sc.get("i", 0)),
                                 "scene_a": round(float(sc.get("a", 0.0)), 3),
                                 "scene_b": round(float(sc.get("b", 0.0)), 3)})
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
        pre = ("[镜%02d] " % int(h["scene"])) if h.get("scene") is not None else ""
        lines.append("%s%8.2f-%8.2f  score=%d  %s"
                     % (pre, h["a"], h["b"], h["score"], h["text"][:60]))
    return "\n".join(lines)


# ============================================================================
# 7. 粗剪决策层（roughcut）：静音 / 口癖 / 重拍 / 假起句 候选（P0-2）
# ============================================================================
# 定位：素材线原来的时间轴完全由旁白（TTS 实测时长）反推，没有"口播原片去停顿/
# 去口癖/去重拍"这一层。真实口播素材里，停顿、口癖、重拍常占 10%–30% 时长；
# 不先粗剪，成片要么拖沓，要么靠人手在几十个镜头里逐个猜切点。
#
# 纪律（为什么不是"扫描完直接剪"）：
#   * 只产候选：本模块只回答"哪里值得剪、为什么、有多确定"，落 work/roughcut.json；
#     只有 footage.py --stage roughcut --confirm（或人工把 confirmed 改成 true）之后，
#     edl 才按 timemap 把 shot.at 从原片秒数映射到粗剪后的保留时间轴。
#   * 硬上限：单源删除时长 > 35% 或删除区间 > 400 段直接拒绝（防参数写错把整片台词
#     当"口癖"删光）；报错前先用 --list 看候选。
#   * 接缝气口：句间停顿压到 0.17–0.30s（默认 pad_in=0.08 + pad_out=0.10 = 0.18s），
#     句中停顿压到 0.05–0.15s（默认 0.05 + 0.06 = 0.11s）；和 F11 接缝静音同一目标。
#   * 保护词：任何删除区间都会从"受保护语音区间"里扣掉——转写词级时间戳在就用词区间，
#     没有就用整句区间；口癖/重拍只删明确标记的那一段，其余语音一律不碰。
#   * 中文口癖表保守：只认**独立成句**或**句首**（且句首"那个/这个/然后/就是"这类
#     必须紧跟标点，避免把"那个人"的"那个"当口癖）；句中出现一律不删。
#
# 借鉴（只借思路与阈值，Python 标准库 + numpy 重写，未搬运代码；许可为 MIT/兼容）：
#   * ffmpeg-skill silence.rs：--list/--timemap/--audition/--max-cuts/--protect-ranges 语义；
#   * ghost-editor takes.py / subcheck.py：重拍/假起句候选 + 置信度、接缝静音；
#   * herk-edit-kit find-cut-candidates.mjs：结巴/立即重复/前缀 Jaccard 重拍，只提议不剪；
#   * reels-edit joincheck.py：句间 0.17–0.30s / 句中 0.05–0.15s、底噪 + 6 dB 阈值；
#   * contentskills edl.json：去停顿默认 padIn/padOut 保守气口。

ROUGHCUT_SCHEMA = 1
ROUGHCUT_MAX_REMOVE_RATIO = 0.35
ROUGHCUT_MAX_REMOVE_SEGMENTS = 400
ROUGHCUT_SEAM_SENTENCE = (0.17, 0.30)   # 句间接缝气口目标区间（joincheck 口径）
ROUGHCUT_SEAM_INNER = (0.05, 0.15)      # 句中接缝气口目标区间

ROUGHCUT_DEFAULT_PARAMS = {
    # 句间：前一段语音结束后留 pad_in、下一段语音开始前留 pad_out，合计即接缝气口 0.18s。
    "pad_in": 0.08, "pad_out": 0.10,
    # 句中：合计 0.11s（落在 0.05–0.15s）。
    "inner_pad_in": 0.05, "inner_pad_out": 0.06,
    # 停顿超过阈值才压：<=0.45s 的句间呼吸 / <=0.30s 的句中停顿不动，避免把正常节奏剪碎。
    "sentence_gap_max": 0.45, "inner_gap_max": 0.30,
    "head_keep": 0.15, "tail_keep": 0.20, "edge_min_trim": 0.10,
    "min_remove": 0.12,
    "max_remove_ratio": ROUGHCUT_MAX_REMOVE_RATIO,
    "max_remove_segments": ROUGHCUT_MAX_REMOVE_SEGMENTS,
    "filler_lang": "zh", "extra_fillers": [], "keep_words": [],
    "strip_fillers": True, "strip_takes": True, "compress_pauses": True,
    "trim_edges": True,
    "word_gap_max": 0.50,          # 词级结巴：相邻同词间隔 <0.5s
    "retake_gap_max": 0.85,        # 紧邻重拍（herk 0.85s 口径）
    "retake_long_gap": 2.50,       # 长间隔假起句（herk 0.85–2.5s + Jaccard 0.34）
    "retake_sim": 0.34,
    "retake_prefix_min": 2,
    "noise_pct": 8.0,              # 底噪取第 8 百分位
    "speech_margin_db": 6.0,       # 语音阈值 = 底噪 + 6 dB（joincheck 口径）
    "speech_floor_db": -55.0,      # 数字静音（-90dBFS）时的阈值兜底
    "min_speech": 0.08, "min_gap": 0.06,
}

# 中文口癖（保守）：独立成句 = 整段只有它；句首 = 出现于句首且有足够正文剩余。
ZH_FILLER_STANDALONE = (
    "嗯嗯", "啊啊", "嗯", "啊", "呃", "额", "唔", "哦", "噢", "哎", "诶", "唉",
    "那个", "这个", "然后", "就是", "所以说", "怎么说呢", "就是那个",
)
ZH_FILLER_INTERJ = ("嗯", "啊", "呃", "额", "唔", "哦", "噢", "哎", "诶", "唉")
ZH_FILLER_INITIAL = tuple(ZH_FILLER_INTERJ) + (
    "那个", "这个", "就是", "就是说", "然后呢", "怎么说呢", "就是那个",
)
EN_FILLER_STANDALONE = ("um", "uh", "uhm", "erm", "hmm", "like", "you know",
                        "so", "okay so", "i mean")
EN_FILLER_INITIAL = EN_FILLER_STANDALONE
_RC_PUNCT = set("，。！？；：、,.!?;:…—\"'“”‘’()（）[]【】 \t\u3000")


class RoughcutCapError(ValueError):
    """粗剪删除量超过硬上限（>35% 时长 / >400 段）。str(e) 是给人看的完整说明。"""


def roughcut_params(**overrides):
    """合并并校验粗剪参数。接缝目标必须落在 0.17–0.30（句间）/ 0.05–0.15（句中）内。"""
    p = dict(ROUGHCUT_DEFAULT_PARAMS)
    p["extra_fillers"] = list(p.get("extra_fillers") or [])
    p["keep_words"] = list(p.get("keep_words") or [])
    for k, v in (overrides or {}).items():
        if v is None:
            continue
        if k not in ROUGHCUT_DEFAULT_PARAMS:
            raise ValueError("roughcut 未知参数 %r（可选：%s）"
                             % (k, "、".join(sorted(ROUGHCUT_DEFAULT_PARAMS))))
        p[k] = v
    for k in ("pad_in", "pad_out", "inner_pad_in", "inner_pad_out",
              "sentence_gap_max", "inner_gap_max", "head_keep", "tail_keep",
              "edge_min_trim", "min_remove", "max_remove_ratio", "word_gap_max",
              "retake_gap_max", "retake_long_gap", "retake_sim", "noise_pct",
              "speech_margin_db", "speech_floor_db", "min_speech", "min_gap"):
        p[k] = float(p[k])
    p["max_remove_segments"] = int(p["max_remove_segments"])
    p["retake_prefix_min"] = int(p["retake_prefix_min"])
    p["filler_lang"] = str(p.get("filler_lang") or "zh").strip().lower()
    if p["filler_lang"] not in ("zh", "en", "none"):
        raise ValueError("filler_lang 只能是 zh / en / none（收到 %r）" % p["filler_lang"])
    if p["max_remove_segments"] <= 0:
        raise ValueError("max_remove_segments 必须为正整数（收到 %r）" % p["max_remove_segments"])
    if not (0.0 < p["max_remove_ratio"] <= 1.0):
        raise ValueError("max_remove_ratio 必须落在 (0, 1]（收到 %r）" % p["max_remove_ratio"])
    seam_s = p["pad_in"] + p["pad_out"]
    if not (ROUGHCUT_SEAM_SENTENCE[0] - 1e-9 <= seam_s <= ROUGHCUT_SEAM_SENTENCE[1] + 1e-9):
        raise ValueError("句间接缝 pad_in+pad_out=%.3fs 不在目标区间 [%.2f, %.2f]s 内"
                         % (seam_s, ROUGHCUT_SEAM_SENTENCE[0], ROUGHCUT_SEAM_SENTENCE[1]))
    seam_i = p["inner_pad_in"] + p["inner_pad_out"]
    if not (ROUGHCUT_SEAM_INNER[0] - 1e-9 <= seam_i <= ROUGHCUT_SEAM_INNER[1] + 1e-9):
        raise ValueError("句内接缝 inner_pad_in+inner_pad_out=%.3fs 不在目标区间 [%.2f, %.2f]s 内"
                         % (seam_i, ROUGHCUT_SEAM_INNER[0], ROUGHCUT_SEAM_INNER[1]))
    if p["pad_in"] < 0 or p["pad_out"] < 0 or p["inner_pad_in"] < 0 or p["inner_pad_out"] < 0:
        raise ValueError("气口 pad 不能为负")
    return p


# ---------------------------------------------------------------- 能量 / 静音度量
def frame_db(samples, sr=16000, hop=0.01):
    """PCM（float，单声道；多声道按帧平均）-> 每 hop 秒一帧的 RMS dBFS（下限 -90）。

    与 reels-edit joincheck / ghost-editor plan_cut 同口径：10 ms 非重叠帧；
    不引 librosa / silero，纯 numpy。"""
    import numpy as np
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    x = x.ravel()
    hop_n = max(1, int(round(float(hop) * float(sr))))
    if x.size == 0:
        return np.zeros(0, dtype=np.float32)
    n = int(np.ceil(x.size / float(hop_n)))
    pad = n * hop_n - x.size
    xd = np.pad(x.astype(np.float64), (0, pad)).reshape(n, hop_n)
    rms = np.sqrt(np.mean(xd * xd, axis=1))
    db = 20.0 * np.log10(np.maximum(rms, 1e-9))
    return np.maximum(db, -90.0).astype(np.float32)


def frame_noise_floor(db, noise_pct=8.0):
    """底噪估计：dB 帧的第 noise_pct 百分位（默认第 8 百分位；不被长静音拉低到 -90）。"""
    import numpy as np
    a = np.asarray(db, dtype=np.float32)
    if a.size == 0:
        return -90.0
    pct = min(100.0, max(0.0, float(noise_pct)))
    return float(np.percentile(a, pct))


def speech_regions(db, hop=0.01, *, noise_floor_db=None, noise_pct=8.0,
                   margin_db=6.0, floor_db=-55.0, min_speech=0.08, min_gap=0.06):
    """dB 帧数组 -> 语音岛 [(a, b)]（秒）。阈值 = max(底噪 + margin_db, floor_db)。"""
    import numpy as np
    a = np.asarray(db, dtype=np.float32)
    if a.size == 0:
        return []
    nf = frame_noise_floor(a, noise_pct) if noise_floor_db is None else float(noise_floor_db)
    thr = max(nf + float(margin_db), float(floor_db))
    above = a >= thr
    runs, start = [], None
    for i in range(a.size):
        if above[i]:
            if start is None:
                start = i
        elif start is not None:
            runs.append((start * hop, i * hop))
            start = None
    if start is not None:
        runs.append((start * hop, a.size * hop))
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] < float(min_gap):
            merged[-1] = (merged[-1][0], r[1])
        else:
            merged.append(r)
    return [(round(x, 3), round(y, 3)) for x, y in merged if y - x >= float(min_speech)]


def measure_speech(audio_path, *, sr=16000, hop=0.01, params=None):
    """解音轨算 10ms 能量 -> 语音岛 + 底噪/阈值（粗剪与 F11 共用的度量入口）。"""
    p = params or ROUGHCUT_DEFAULT_PARAMS
    samples = _decode_pcm(audio_path, sr=sr)
    db = frame_db(samples, sr=sr, hop=hop)
    nf = frame_noise_floor(db, p.get("noise_pct", 8.0))
    thr = max(nf + float(p.get("speech_margin_db", 6.0)), float(p.get("speech_floor_db", -55.0)))
    speech = speech_regions(db, hop=hop, noise_floor_db=nf,
                            margin_db=float(p.get("speech_margin_db", 6.0)),
                            floor_db=float(p.get("speech_floor_db", -55.0)),
                            min_speech=float(p.get("min_speech", 0.08)),
                            min_gap=float(p.get("min_gap", 0.06)))
    return {"speech": speech, "dur": round(samples.size / float(sr), 3),
            "noise_floor_db": round(nf, 2), "threshold_db": round(thr, 2),
            "frames": int(db.size), "hop": hop}


def measure_seam_gap(db, hop, boundary, *, threshold_db, lookback=1.2, lookahead=1.2):
    """在 dB 帧上量 boundary 附近的接缝静音：前一段语音结束 -> 后一段语音开始。

    前后各回看 / 前看 lookback/lookahead 秒；两边都找到过阈值帧才算测到，
    否则返回 None（没测到 != 静音为 0）。voice 跨过边界时接缝按 0 计。"""
    import numpy as np
    a = np.asarray(db, dtype=np.float32)
    if a.size == 0:
        return None
    idx = int(round(float(boundary) / float(hop)))
    lo = max(0, idx - int(round(float(lookback) / float(hop))))
    hi = min(a.size, idx + int(round(float(lookahead) / float(hop))) + 1)
    if hi <= lo:
        return None
    prev_i = None
    for i in range(min(idx, a.size) - 1, lo - 1, -1):
        if a[i] >= threshold_db:
            prev_i = i
            break
    next_i = None
    for i in range(max(0, idx), hi):
        if a[i] >= threshold_db:
            next_i = i
            break
    if prev_i is None or next_i is None:
        return None
    prev_end = (prev_i + 1) * float(hop)
    next_start = next_i * float(hop)
    return {"seam_s": round(max(0.0, next_start - prev_end), 3),
            "prev_end": round(prev_end, 3), "next_start": round(next_start, 3)}


# ---------------------------------------------------------------- 文本 / 区间小工具
def _rc_norm(text):
    """归一化：只留字母数字（中文按字），小写。"""
    out = []
    for ch in str(text or ""):
        if ch.isalnum():
            out.append(ch.lower())
    return "".join(out)


def _rc_bigrams(norm):
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i:i + 2] for i in range(len(norm) - 1)}


def _rc_sim(a, b):
    ba, bb = _rc_bigrams(a), _rc_bigrams(b)
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / float(len(ba | bb))


def _rc_merge_intervals(intervals, gap=1e-6):
    xs = sorted((float(a), float(b)) for a, b in intervals if float(b) - float(a) > 1e-9)
    out = []
    for a, b in xs:
        if out and a <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _rc_subtract(a, b, spans):
    """(a,b) 减去若干保护区 -> 剩余片段列表（保护词不变量的执行点）。"""
    pieces = [(float(a), float(b))]
    for p0, p1 in _rc_merge_intervals(spans or []):
        nxt = []
        for x0, x1 in pieces:
            if p1 <= x0 or p0 >= x1:
                nxt.append((x0, x1))
                continue
            if p0 > x0:
                nxt.append((x0, min(p0, x1)))
            if p1 < x1:
                nxt.append((max(p1, x0), x1))
        pieces = nxt
    return [(x0, x1) for x0, x1 in pieces if x1 - x0 > 1e-6]


def _rc_clean_intervals(items, dur):
    out = []
    for it in items or []:
        if isinstance(it, dict):
            a, b = it.get("a", it.get("orig_a")), it.get("b", it.get("orig_b"))
        elif isinstance(it, (list, tuple)) and len(it) >= 2:
            a, b = it[0], it[1]
        else:
            continue
        try:
            a_f, b_f = float(a), float(b)
        except (TypeError, ValueError):
            continue
        a_f = max(0.0, min(float(dur), a_f))
        b_f = max(0.0, min(float(dur), b_f))
        if b_f - a_f > 1e-6:
            out.append((a_f, b_f))
    return _rc_merge_intervals(out)


def _rc_segs(transcript):
    segs = []
    for s in (transcript or {}).get("segs") or []:
        if not isinstance(s, dict):
            continue
        try:
            a, b = float(s.get("a")), float(s.get("b"))
        except (TypeError, ValueError):
            continue
        if not (b > a):
            continue
        segs.append({"a": round(a, 3), "b": round(b, 3),
                     "t": str(s.get("t") if s.get("t") is not None else (s.get("text") or "")).strip()})
    segs.sort(key=lambda x: (x["a"], x["b"]))
    return segs


def _rc_word_entry(w):
    if isinstance(w, dict):
        a = w.get("a", w.get("start"))
        b = w.get("b", w.get("end"))
        t = w.get("w", w.get("word", w.get("text", "")))
    elif isinstance(w, (list, tuple)) and len(w) >= 3:
        a, b, t = w[0], w[1], w[2]
    else:
        return None
    try:
        a_f, b_f = float(a), float(b)
    except (TypeError, ValueError):
        return None
    if not (b_f > a_f):
        return None
    return {"a": round(a_f, 3), "b": round(b_f, 3), "w": str(t or "").strip()}


def _rc_words(transcript):
    """取词级时间戳（源时间轴绝对秒）：优先顶层 words，其次 segs[].words。"""
    raw = (transcript or {}).get("words")
    docs = []
    if isinstance(raw, (list, tuple)) and raw:
        docs.extend(raw)
    else:
        for s in (transcript or {}).get("segs") or []:
            if isinstance(s, dict) and isinstance(s.get("words"), (list, tuple)):
                docs.extend(s["words"])
    out = []
    for w in docs:
        e = _rc_word_entry(w)
        if e is not None:
            out.append(e)
    out.sort(key=lambda x: (x["a"], x["b"]))
    return out


def _rc_words_by_seg(segs, words):
    out = {}
    for w in words or []:
        mid = (w["a"] + w["b"]) / 2.0
        for i, s in enumerate(segs):
            if s["a"] - 0.02 <= mid <= s["b"] + 0.02:
                out.setdefault(i, []).append(w)
                break
    return out


def _rc_filler_tables(lang, extra=()):
    lang = str(lang or "zh").strip().lower()
    if lang == "none":
        standalone, initial, interj = (), (), ()
    elif lang == "en":
        standalone, initial, interj = EN_FILLER_STANDALONE, EN_FILLER_INITIAL, ()
    else:
        standalone, initial, interj = ZH_FILLER_STANDALONE, ZH_FILLER_INITIAL, ZH_FILLER_INTERJ
    extra_t = tuple(str(x) for x in (extra or ()) if str(x).strip())
    standalone = tuple(sorted(tuple(standalone) + extra_t, key=len, reverse=True))
    initial = tuple(sorted(tuple(initial) + extra_t, key=len, reverse=True))
    return standalone, initial, set(interj), set(extra_t)


def _rc_filler_prefix_match(raw, token, lang, is_interj=False, is_extra=False):
    """句首口癖匹配：返回 (是否命中, 剩余正文)。保守规则：剩余正文 >=2 字；
    "那个/这个/然后/就是"这类实词义口癖必须紧跟标点/空白（防"那个人"被删）。"""
    t = str(raw or "").strip()
    if not t:
        return False, ""
    if lang == "en":
        f = str(token).lower()
        if not t.lower().startswith(f):
            return False, ""
        rem = t[len(f):]
        if rem and rem[0].isalnum():
            return False, ""
        if len(_rc_norm(rem)) < 2:
            return False, ""
        return True, rem
    f = str(token)
    if not t.startswith(f):
        return False, ""
    rem = t[len(f):]
    if len(_rc_norm(rem)) < 2:
        return False, ""
    if is_interj or is_extra:
        return True, rem
    if rem[:1] in _RC_PUNCT:
        return True, rem
    return False, ""


def _rc_filler_candidates(segs, words, params):
    """返回 (候选列表, 警告列表)。整段口癖 whole=True（段级删除）；句首口癖只删前缀词，
    时长优先用词级时间戳；没有词级时间戳时按字数占整句比例估算并记警告（不装精确）。"""
    lang = params["filler_lang"]
    standalone, initial, interj, extra_set = _rc_filler_tables(lang, params.get("extra_fillers"))
    out, warnings = [], []
    if not standalone and not initial:
        return out, warnings
    keep_norm = {_rc_norm(k) for k in (params.get("keep_words") or []) if _rc_norm(k)}
    standalone_norm = {_rc_norm(x) for x in standalone}
    interj_norm = {_rc_norm(x) for x in interj}
    seg_words = _rc_words_by_seg(segs, words)
    for i, s in enumerate(segs):
        norm = _rc_norm(s["t"])
        if not norm or norm in keep_norm:
            continue
        if norm in standalone_norm:
            conf = "high" if norm in interj_norm else "medium"
            out.append({"seg": i, "a": s["a"], "b": s["b"], "token": s["t"].strip(),
                        "confidence": conf, "whole": True,
                        "detail": "整句只有口癖「%s」" % s["t"].strip()[:12]})
            continue
        raw = s["t"].strip()
        for f in initial:
            fn = _rc_norm(f)
            if not fn or fn in keep_norm:
                continue
            ok, _rem = _rc_filler_prefix_match(raw, f, lang, f in interj,
                                               f in extra_set)
            if not ok:
                continue
            cut_end, src = None, ""
            ws = seg_words.get(i) or []
            if ws:
                acc, cnt = "", 0
                for w in ws:
                    wn = _rc_norm(w["w"])
                    if not wn:
                        continue
                    if (acc + wn) == fn:
                        acc += wn
                        cnt += 1
                        cut_end = w["b"]
                        src = "words"
                        break
                    if fn.startswith(acc + wn):
                        acc += wn
                        cnt += 1
                        continue
                    break
            if cut_end is None:
                cut_end = s["a"] + (s["b"] - s["a"]) * (len(fn) / float(len(norm)))
                src = "ratio"
                warnings.append("口癖「%s」@%.2fs 无词级时间戳：切点按字数占比估算（%.3fs），可能有 ±1 字误差"
                                % (f, s["a"], cut_end))
            if cut_end <= s["a"] + 0.02:
                cut_end = min(s["b"], s["a"] + 0.02)
            out.append({"seg": i, "a": s["a"], "b": round(cut_end, 3), "token": f,
                        "confidence": "medium", "whole": False,
                        "detail": "句首口癖「%s」（%s）"
                                  % (f, "词级时间戳" if src == "words" else "按字数占比估算")})
            break
    return out, warnings


def _rc_min_conf(confs):
    order = {"high": 0, "medium": 1, "low": 2}
    vals = [c for c in confs if c in order]
    if not vals:
        return "medium"
    return sorted(vals, key=lambda c: order[c])[0]


def _rc_retake_candidates(segs, params):
    """相邻句重拍 / 假起句候选。返回 (removed_whole, review)。

    删前留后：后一句内容 >= 前一句 80% 且相同/前缀/相似 -> 删前一句；后一句明显更短
    （可能被放弃的重起）-> 只进 review（不自动删），并以仍完整的前一句继续当参照。"""
    removed, review = {}, []
    if not params.get("strip_takes") or len(segs) < 2:
        return removed, review
    gap_max = float(params["retake_gap_max"])
    long_gap = float(params["retake_long_gap"])
    sim_thr = float(params["retake_sim"])
    prefix_min = int(params["retake_prefix_min"])
    keep_norm = {_rc_norm(k) for k in (params.get("keep_words") or []) if _rc_norm(k)}
    last_kept = 0
    for i in range(1, len(segs)):
        prev, cur = segs[last_kept], segs[i]
        pn, cn = _rc_norm(prev["t"]), _rc_norm(cur["t"])
        if len(pn) < 2 or len(cn) < 1 or pn in keep_norm or cn in keep_norm:
            last_kept = i
            continue
        gap = cur["a"] - prev["b"]
        if gap < -0.05:
            last_kept = i
            continue
        same = pn == cn
        prefix = (cn.startswith(pn) or pn.startswith(cn)) and min(len(pn), len(cn)) >= max(2, prefix_min)
        sim = _rc_sim(pn, cn)
        if same:
            conf, kind = "high", "retake"
        elif gap <= gap_max:
            if cn.startswith(pn) and len(cn) >= len(pn) and len(pn) >= prefix_min:
                conf, kind = "high", "retake"
            elif prefix or sim >= 0.60:
                conf, kind = "medium", "retake"
            elif sim >= sim_thr and len(pn) >= 4:
                conf, kind = "low", "retake"
            else:
                last_kept = i
                continue
        elif gap <= long_gap:
            if cn.startswith(pn) and len(cn) >= len(pn) and len(pn) >= prefix_min:
                conf, kind = "medium", "false_start"
            elif sim >= sim_thr and len(pn) >= 4:
                conf, kind = "low", "false_start"
            else:
                last_kept = i
                continue
        else:
            last_kept = i
            continue
        detail = ("前一句「%s」（%.2f–%.2fs）与后一句「%s」（%.2f–%.2fs）%s，间隔 %.2fs，相似度 %.2f"
                  % (prev["t"][:24], prev["a"], prev["b"], cur["t"][:24], cur["a"], cur["b"],
                     "完全相同" if same else ("前缀重拍" if prefix else "内容相近"),
                     max(0.0, gap), sim))
        if len(cn) < 0.8 * len(pn):
            # 后一句明显更短：更像被放弃的重起；删前会丢信息 -> 只复核，且不把短句当新参照
            review.append({"seg": i, "a": cur["a"], "b": cur["b"], "reason": kind,
                           "confidence": "low", "recommend": "review",
                           "detail": detail + "；后一句更短，可能是被放弃的重起——默认不删，请人工试听决定删哪一句"})
            continue
        rec = {"seg": last_kept, "a": prev["a"], "b": prev["b"], "reason": kind,
               "confidence": conf, "recommend": "cut" if conf in ("high", "medium") else "review",
               "detail": detail, "keep_seg": i}
        if rec["recommend"] == "cut":
            removed[last_kept] = rec
        else:
            review.append(rec)
        last_kept = i
    return removed, review


def _rc_word_stutter_candidates(words, params):
    """词级结巴：相邻同词且间隔 <= word_gap_max -> 删前一个（连续 3 个同词删前两个）。"""
    out = []
    if not words or not params.get("strip_takes"):
        return out
    gap_max = float(params["word_gap_max"])
    keep_norm = {_rc_norm(k) for k in (params.get("keep_words") or []) if _rc_norm(k)}
    prev = None
    for w in words:
        wn = _rc_norm(w["w"])
        if prev is not None:
            pn = _rc_norm(prev["w"])
            gap = w["a"] - prev["b"]
            if wn and wn == pn and wn not in keep_norm and -0.05 <= gap <= gap_max:
                out.append({"a": prev["a"], "b": prev["b"], "reason": "stutter",
                            "confidence": "high", "detail":
                            "词级结巴：连续两个「%s」（间隔 %.2fs）→ 删前一个"
                            % (prev["w"], max(0.0, gap))})
        prev = w
    return out


def _rc_group_bounds(prev_end, next_start, g0_a, g1_b, p, dur):
    """整段删除 [g0_a, g1_b] 的展开边界：把被删段连同它两侧的停顿一起收进删除区间，
    但给相邻保留语音留出目标气口（句间 pad_in+pad_out=0.18s）。"""
    target = p["pad_in"] + p["pad_out"]
    if prev_end is None and next_start is None:
        return 0.0, dur
    if prev_end is None:
        gap_after = max(0.0, next_start - g1_b)
        keep_after = min(gap_after, target)
        return 0.0, max(0.0, next_start - keep_after)
    if next_start is None:
        gap_before = max(0.0, g0_a - prev_end)
        keep_before = min(gap_before, target)
        return min(dur, prev_end + keep_before), dur
    gap_before = max(0.0, g0_a - prev_end)
    gap_after = max(0.0, next_start - g1_b)
    want_before = min(gap_before, p["pad_in"])
    want_after = target - want_before
    if want_after > gap_after:
        want_after = gap_after
        want_before = min(gap_before, target - want_after)
    lo = prev_end + want_before
    hi = next_start - want_after
    if lo > g0_a:
        lo = g0_a
    if hi < g1_b:
        hi = g1_b
    return max(0.0, min(dur, lo)), max(0.0, min(dur, hi))


def _rc_complement(removes, dur):
    out, cur = [], 0.0
    for r in removes:
        if r["a"] - cur > 1e-4:
            out.append({"a": round(cur, 3), "b": round(r["a"], 3)})
        cur = max(cur, r["b"])
    if dur - cur > 1e-4:
        out.append({"a": round(cur, 3), "b": round(dur, 3)})
    return out


def scan_source(transcript=None, *, dur=None, speech=None, db=None, hop=0.01, sr=16000,
                audio_path=None, params=None, source_id=None):
    """粗剪候选扫描（单源；纯逻辑可离线测试，音频路径可选）。

    语音依据优先级：audio_path（ffmpeg 解 PCM -> 10ms 能量 -> 语音岛）> speech=[(a,b)]
    > db=[...]（10ms dBFS 帧）> transcript.segs（只用转写也能跑，但看不到句中停顿）。
    返回 {source, dur, keeps, removes, review, reasons, confidence, timemap, stats, cut_warnings}。
    只产候选：不抛硬上限错误（由 enforce_roughcut_caps 在确认/落盘时统一拦）。"""
    p = roughcut_params(**(params or {}))
    segs = _rc_segs(transcript)
    words = _rc_words(transcript)
    dur_v = dur
    if dur_v is None:
        dur_v = float((transcript or {}).get("dur") or 0.0)
    if not dur_v:
        cands = [s["b"] for s in segs] + [w["b"] for w in words]
        if speech:
            cands += [float(x[1]) for x in speech]
        elif db is not None and len(db):
            cands.append(len(db) * hop)
        dur_v = max(cands) if cands else 0.0
    dur_v = round(float(dur_v), 3)
    if dur_v <= 0:
        raise ValueError("roughcut 需要正的源时长（dur）或非空 transcript/speech/db")
    cut_warnings = []
    meta = {"speech_source": None, "noise_floor_db": None, "threshold_db": None}
    if speech is None and db is None and audio_path:
        ms = measure_speech(audio_path, sr=sr, hop=hop, params=p)
        speech = ms["speech"]
        meta.update({"speech_source": "energy", "noise_floor_db": ms["noise_floor_db"],
                     "threshold_db": ms["threshold_db"]})
        if not dur or abs(ms["dur"] - dur_v) > 0.5:
            if ms["dur"] > 0:
                dur_v = round(float(ms["dur"]), 3)
    elif speech is None and db is not None:
        nf = frame_noise_floor(db, p["noise_pct"])
        thr = max(nf + p["speech_margin_db"], p["speech_floor_db"])
        speech = speech_regions(db, hop=hop, noise_floor_db=nf,
                                margin_db=p["speech_margin_db"], floor_db=p["speech_floor_db"],
                                min_speech=p["min_speech"], min_gap=p["min_gap"])
        meta.update({"speech_source": "energy", "noise_floor_db": round(nf, 2),
                     "threshold_db": round(thr, 2)})
    elif speech is not None:
        meta["speech_source"] = "given"
        if not speech and (segs or words):
            # 外部给的语音岛为空 + 有转写：退回转写区间（否则静音/极低音量音频会让粗剪
            # 静默产出 0 候选，看起来像"没什么可剪"——实际是能量阈值没测到语音）。
            speech = [(s["a"], s["b"]) for s in segs] if segs else [(w["a"], w["b"]) for w in words]
            meta["speech_source"] = "transcript_fallback"
            cut_warnings.append("能量/给定语音岛为空：改用转写句区间当语音岛（停顿/口癖/重拍仍按转写判断）")
    else:
        if segs:
            speech = [(s["a"], s["b"]) for s in segs]
        elif words:
            speech = [(w["a"], w["b"]) for w in words]
        else:
            speech = []
        meta["speech_source"] = "transcript"
        if segs and not words:
            cut_warnings.append("没有音频能量/词级时间戳：句中停顿看不到，只按转写句边界压缩句间停顿")
    if not speech and (segs or words):
        # 能量分支（audio_path / db）测出 0 个语音岛但转写有内容：音频可能是数字静音/极低音量，
        # 退回转写句区间当语音岛并显式告警（不静默产出 0 候选冒充"无需粗剪"）。
        speech = [(s["a"], s["b"]) for s in segs] if segs else [(w["a"], w["b"]) for w in words]
        meta["speech_source"] = "transcript_fallback"
        cut_warnings.append("能量检测没有语音岛（音轨静音/音量过低？）：退回转写句区间当语音岛，请核对音轨")
    speech_raw = _rc_clean_intervals(speech, dur_v)

    # ---- 1) 段级候选：重拍 / 假起句（整句）与口癖 ----
    retake_removed, review = _rc_retake_candidates(segs, p)
    filler_cands, filler_warn = _rc_filler_candidates(segs, words, p)
    cut_warnings.extend(filler_warn)
    whole_removed = dict(retake_removed)
    partial_cands = []
    for fc in filler_cands:
        if fc["seg"] in whole_removed:
            continue
        if fc["whole"]:
            whole_removed[fc["seg"]] = {"seg": fc["seg"], "a": fc["a"], "b": fc["b"],
                                         "reason": "filler", "confidence": fc["confidence"],
                                         "detail": fc["detail"]}
        else:
            partial_cands.append({"seg": None, "a": fc["a"], "b": fc["b"], "reason": "filler",
                                  "confidence": fc["confidence"], "detail": fc["detail"]})
    # 词级结巴（只在有词级时间戳时可用）
    for st in _rc_word_stutter_candidates(words, p):
        a, b = float(st["a"]), float(st["b"])
        if any(wx["a"] - 1e-6 <= a and b <= wx["b"] + 1e-6 for wx in partial_cands):
            continue
        partial_cands.append({"seg": None, "a": round(a, 3), "b": round(b, 3),
                              "reason": "stutter", "confidence": st["confidence"],
                              "detail": st["detail"]})

    # ---- 2) 受保护语音区间（= 不被任何删除碰到的部分） ----
    partial_spans = _rc_merge_intervals([(c["a"], c["b"]) for c in partial_cands])
    seg_words = _rc_words_by_seg(segs, words)
    protected = []
    for i, s in enumerate(segs):
        if i in whole_removed:
            continue
        ws = seg_words.get(i) or []
        my_partial = [(a, b) for a, b in partial_spans if b > s["a"] + 1e-6 and a < s["b"] - 1e-6]
        if ws:
            for w in ws:
                mid = (w["a"] + w["b"]) / 2.0
                if any(a - 1e-6 <= mid <= b + 1e-6 for a, b in my_partial):
                    continue
                protected.append((w["a"], w["b"]))
        elif my_partial:
            end_cut = max(b for _, b in my_partial)
            if s["b"] - end_cut > 1e-6:
                protected.append((end_cut, s["b"]))
        else:
            protected.append((s["a"], s["b"]))
    protected = _rc_merge_intervals(protected)

    # ---- 3) 整段删除的展开（连同两侧停顿收进同一个删除区间） ----
    removed_idx = sorted(whole_removed.keys())
    groups = []
    for idx in removed_idx:
        if groups and idx == groups[-1][-1] + 1:
            groups[-1].append(idx)
        else:
            groups.append([idx])
    group_records = []
    for grp in groups:
        g0, g1 = grp[0], grp[-1]
        prev_end = None
        for k in range(g0 - 1, -1, -1):
            if k not in whole_removed:
                prev_end = segs[k]["b"]
                break
        next_start = None
        for k in range(g1 + 1, len(segs)):
            if k not in whole_removed:
                next_start = segs[k]["a"]
                break
        lo, hi = _rc_group_bounds(prev_end, next_start, segs[g0]["a"], segs[g1]["b"], p, dur_v)
        recs = [whole_removed[k] for k in grp]
        main = max(recs, key=lambda r: (r["b"] - r["a"]))
        seam = 0.0
        if prev_end is not None:
            seam += max(0.0, lo - prev_end)
        if next_start is not None:
            seam += max(0.0, next_start - hi)
        if prev_end is not None and next_start is not None and seam < 0.05:
            cut_warnings.append("删除「%s」后自然接缝仅 %.2fs（<0.05s）：两侧几乎无停顿，确认听感"
                                % (main["reason"], seam))
        detail = "；".join(r["detail"] for r in recs[:2])
        if len(recs) > 2:
            detail += "；等 %d 段" % len(recs)
        group_records.append({"a": round(lo, 3), "b": round(hi, 3), "reason": main["reason"],
                              "confidence": _rc_min_conf([r["confidence"] for r in recs]),
                              "detail": detail, "seam_s": round(seam, 3), "segs": list(grp)})

    # ---- 4) 停顿压缩（在保留语音岛之间的静音缝上） ----
    seed_removes = _rc_merge_intervals([(r["a"], r["b"]) for r in group_records] + partial_spans)
    islands = []
    for a, b in speech_raw:
        for x0, x1 in _rc_subtract(a, b, seed_removes):
            if x1 - x0 >= 0.03:
                islands.append((x0, x1))
    islands = _rc_merge_intervals(islands)
    pause_cands = []
    warned_within = False
    if p["compress_pauses"] and len(islands) >= 2:
        for k in range(len(islands) - 1):
            a, b = islands[k][1], islands[k + 1][0]
            if b - a <= 0.02:
                continue
            mid = (a + b) / 2.0
            inside_seg = any(s["a"] < mid < s["b"] for s in segs)
            kind = "within" if inside_seg else "sentence"
            gap_max = p["inner_gap_max"] if kind == "within" else p["sentence_gap_max"]
            if b - a <= gap_max + 1e-9:
                continue
            if kind == "within" and segs and not words:
                if not warned_within:
                    cut_warnings.append("句中停顿（%.2fs @%.2fs）没有词级时间戳：转写整句受保护，未压缩"
                                        "（要压句中停顿请给转录加 --asr-words 重转）" % (b - a, a))
                    warned_within = True
                continue
            pin = p["inner_pad_in"] if kind == "within" else p["pad_in"]
            pout = p["inner_pad_out"] if kind == "within" else p["pad_out"]
            ra, rb = max(0.0, a + pin), min(dur_v, b - pout)
            if rb - ra < p["min_remove"]:
                continue
            for x0, x1 in _rc_subtract(ra, rb, protected):
                if x1 - x0 < p["min_remove"]:
                    continue
                if any(x0 < e1 - 1e-6 and x1 > e0 + 1e-6 for e0, e1 in seed_removes):
                    continue
                seam_s = round((x0 - a) + (b - x1), 3)
                conf = "high" if (b - a) >= gap_max + 0.15 else "medium"
                pause_cands.append({"a": round(x0, 3), "b": round(x1, 3), "reason": "pause",
                                    "confidence": conf, "kind": kind, "seam_s": seam_s,
                                    "detail": "%s停顿 %.2fs → 保留气口 %.2fs（目标区间 %s）"
                                              % ("句中" if kind == "within" else "句间", b - a, seam_s,
                                                 "0.05–0.15s" if kind == "within" else "0.17–0.30s")})

    # ---- 5) 首尾静音裁短 ----
    edge_cands = []
    if p["trim_edges"] and islands:
        first, last = islands[0][0], islands[-1][1]
        if first - p["head_keep"] >= p["edge_min_trim"]:
            for x0, x1 in _rc_subtract(0.0, first - p["head_keep"], protected + seed_removes):
                if x1 - x0 < p["edge_min_trim"]:
                    continue
                if any(x0 < e1 - 1e-6 and x1 > e0 + 1e-6 for e0, e1 in seed_removes):
                    continue
                edge_cands.append({"a": 0.0 if x0 < 1e-6 else round(x0, 3), "b": round(x1, 3),
                                   "reason": "lead_silence", "confidence": "high",
                                   "detail": "片头静音 %.2fs → 保留 %.2fs 引子" % (first, first - x1),
                                   "seam_s": round(first - x1, 3)})
        if dur_v - last - p["tail_keep"] >= p["edge_min_trim"]:
            for x0, x1 in _rc_subtract(last + p["tail_keep"], dur_v, protected + seed_removes):
                if x1 - x0 < p["edge_min_trim"]:
                    continue
                if any(x0 < e1 - 1e-6 and x1 > e0 + 1e-6 for e0, e1 in seed_removes):
                    continue
                edge_cands.append({"a": round(x0, 3), "b": round(x1, 3),
                                   "reason": "tail_silence", "confidence": "high",
                                   "detail": "片尾静音 %.2fs → 保留 %.2fs 收尾" % (dur_v - last, dur_v - x0),
                                   "seam_s": round(dur_v - x0, 3)})

    # ---- 6) 统一归一：硬保护扣减 -> 合并 -> 补集 keeps/timemap ----
    raw = group_records + partial_cands + pause_cands + edge_cands
    normalized = []
    for c in raw:
        a = max(0.0, min(dur_v, float(c["a"])))
        b = max(0.0, min(dur_v, float(c["b"])))
        if b - a <= 1e-6:
            continue
        for x0, x1 in _rc_subtract(a, b, protected):
            if x1 - x0 >= 0.02:
                rec = dict(c)
                rec["a"] = round(x0, 3)
                rec["b"] = round(x1, 3)
                normalized.append(rec)
    normalized.sort(key=lambda r: (r["a"], r["b"]))
    final_removes = []
    for r in normalized:
        if final_removes and r["a"] <= final_removes[-1]["b"] + 0.002:
            prev = final_removes[-1]
            if r["b"] > prev["b"]:
                prev["b"] = r["b"]
            if r.get("detail") and r["detail"] not in prev.get("detail", ""):
                prev["detail"] = (prev.get("detail") or "") + "；" + r["detail"]
            prev["confidence"] = _rc_min_conf([prev.get("confidence"), r.get("confidence")])
            if prev.get("reason") == "pause" and r.get("reason") != "pause":
                prev["reason"] = r["reason"]
        else:
            final_removes.append(r)
    for r in final_removes:
        r["source"] = source_id
        r["recommend"] = "cut"
        r.setdefault("confidence", "medium")
    keep_pairs = _rc_complement(final_removes, dur_v)
    keeps = [{"source": source_id, "a": k["a"], "b": k["b"]} for k in keep_pairs]
    timemap = []
    out_t = 0.0
    for k in keep_pairs:
        d = round(k["b"] - k["a"], 3)
        timemap.append({"source": source_id, "orig_a": k["a"], "orig_b": k["b"],
                        "out_a": round(out_t, 3), "out_b": round(out_t + d, 3), "dur": d})
        out_t += d
    review_out = []
    for r in review:
        rr = dict(r)
        rr["source"] = source_id
        rr.setdefault("recommend", "review")
        review_out.append(rr)
    total_removed = round(sum(r["b"] - r["a"] for r in final_removes), 3)
    kept = round(out_t, 3)
    reasons, sec_by_reason = {}, {}
    conf_counts = {"high": 0, "medium": 0, "low": 0}
    for r in final_removes:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
        sec_by_reason[r["reason"]] = round(sec_by_reason.get(r["reason"], 0.0) + (r["b"] - r["a"]), 3)
        c = r.get("confidence") or "medium"
        conf_counts[c] = conf_counts.get(c, 0) + 1
    weights = {"high": 1.0, "medium": 0.75, "low": 0.4}
    overall = (round(sum(weights.get(r.get("confidence"), 0.75) * (r["b"] - r["a"])
                         for r in final_removes) / total_removed, 2)
               if total_removed > 1e-9 else None)
    stats = {"total": dur_v, "kept": kept, "removed": total_removed,
             "removed_ratio": round(total_removed / dur_v, 4),
             "removed_segments": len(final_removes), "keeps_segments": len(keeps),
             "review_segments": len(review_out),
             "speech_source": meta.get("speech_source"),
             "noise_floor_db": meta.get("noise_floor_db"),
             "threshold_db": meta.get("threshold_db")}
    return {"source": source_id, "dur": dur_v, "keeps": keeps, "removes": final_removes,
            "review": review_out, "reasons": reasons, "removed_sec_by_reason": sec_by_reason,
            "confidence": dict(conf_counts, overall=overall),
            "timemap": timemap, "stats": stats, "cut_warnings": cut_warnings,
            "speech_source": meta.get("speech_source"),
            "noise_floor_db": meta.get("noise_floor_db"),
            "threshold_db": meta.get("threshold_db")}


def roughcut_confirm_sig(doc):
    """候选签名：只哈希删除/保留区间、参数与源时长——重扫同一批候选签名不变，
    确认状态可保留；候选一变签名就变，旧的 confirmed 失效、edl 旧映射也被 F10 抓到。"""
    def _r(x):
        try:
            return round(float(x), 3)
        except (TypeError, ValueError):
            return 0.0
    payload = {
        "removes": [[str(r.get("source") or ""), _r(r.get("a")), _r(r.get("b")),
                     str(r.get("reason") or "")] for r in (doc or {}).get("removes") or []],
        "keeps": [[str(k.get("source") or ""), _r(k.get("a")), _r(k.get("b"))]
                  for k in (doc or {}).get("keeps") or []],
        "params": (doc or {}).get("params") or {},
        "sources": {str(sid): _r((s or {}).get("dur", 0.0))
                    for sid, s in ((doc or {}).get("sources") or {}).items()},
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def enforce_roughcut_caps(doc):
    """硬上限：删除占比 > max_remove_ratio 或删除区间 > max_remove_segments -> RoughcutCapError。
    报错文案点名先 --list 看候选并给出调参方向（不静默截断、不偷偷放行）。"""
    caps = (doc or {}).get("caps") or {}
    if caps.get("ok", True):
        return doc
    raise RoughcutCapError(
        "粗剪删除量超过硬上限：%s。\n"
        "  拒绝写入 confirmed=true。先 --stage roughcut --list 看候选；确认是口癖/重拍规则误杀后"
        "调 --filler-lang none / --max-remove-ratio / --max-cuts，或先用 --list 人工挑段。"
        % "；".join(caps.get("violations") or ["（无明细）"]))


def confirm_roughcut(doc, by="cli", note=""):
    """显式确认：硬上限通过才写 confirmed=true / confirmed_at；不通过抛 RoughcutCapError。"""
    enforce_roughcut_caps(doc)
    out = dict(doc)
    out["confirmed"] = True
    out["confirmed_at"] = _now()
    out["confirmed_by"] = str(by or "cli")
    if note:
        out["confirm_note"] = str(note)
    out.setdefault("candidate_sig", roughcut_confirm_sig(out))
    return out


def build_roughcut(source_inputs, *, params=None, confirmed=False, notes=None):
    """多源汇总 -> work/roughcut.json 结构。source_inputs: [{source, transcript, dur,
    speech, db, audio}]（audio 给了且没 speech/db 时现场解码量能量）。

    顶层契约：schema / params / keeps / removes / review / timemap / reasons / confidence /
    sources / stats / caps / cut_warnings / confirmed / candidate_sig / created。
    硬上限只写进 caps（不在这里抛）：调用方要先把候选落盘/打印，再 enforce/confirm。"""
    p = roughcut_params(**(params or {}))
    per = []
    for item in source_inputs or []:
        sid = str(item.get("source") or item.get("id") or "")
        if not sid:
            raise ValueError("roughcut source_inputs 每项需要 source（源 id）")
        per.append(scan_source(item.get("transcript"), dur=item.get("dur"),
                               speech=item.get("speech"), db=item.get("db"),
                               hop=float(item.get("hop", 0.01)), sr=int(item.get("sr", 16000)),
                               audio_path=item.get("audio"), params=p, source_id=sid))
    keeps, removes, review, timemap = [], [], [], []
    reasons, sec_by_reason = {}, {}
    conf_counts = {"high": 0, "medium": 0, "low": 0}
    sources, cut_warnings = {}, []
    for r in per:
        sid = r["source"]
        keeps.extend(r["keeps"])
        removes.extend(r["removes"])
        review.extend(r["review"])
        timemap.extend(r["timemap"])
        for k, v in (r.get("reasons") or {}).items():
            reasons[k] = reasons.get(k, 0) + int(v)
        for k, v in (r.get("removed_sec_by_reason") or {}).items():
            sec_by_reason[k] = round(sec_by_reason.get(k, 0.0) + float(v), 3)
        for k in ("high", "medium", "low"):
            conf_counts[k] += int((r.get("confidence") or {}).get(k) or 0)
        st = r["stats"]
        sources[sid] = {"dur": r["dur"], "kept": st["kept"], "removed": st["removed"],
                        "removed_ratio": st["removed_ratio"],
                        "removed_segments": st["removed_segments"],
                        "keeps_segments": st["keeps_segments"],
                        "review_segments": st["review_segments"],
                        "speech_source": st.get("speech_source"),
                        "noise_floor_db": st.get("noise_floor_db"),
                        "threshold_db": st.get("threshold_db")}
        for w in r.get("cut_warnings") or []:
            cut_warnings.append({"source": sid, "warning": w})
    total = round(sum(s["dur"] for s in sources.values()), 3)
    removed_total = round(sum(s["removed"] for s in sources.values()), 3)
    kept_total = round(sum(s["kept"] for s in sources.values()), 3)
    n_seg = len(removes)
    total_ratio = round(removed_total / total, 4) if total > 0 else 0.0
    weights = {"high": 1.0, "medium": 0.75, "low": 0.4}
    overall = (round(sum(weights.get(r.get("confidence"), 0.75) * (r["b"] - r["a"]) for r in removes)
                     / removed_total, 2) if removed_total > 1e-9 else None)
    stats = {"total": total, "kept": kept_total, "removed": removed_total,
             "removed_ratio": total_ratio, "removed_segments": n_seg,
             "keeps_segments": len(keeps), "review_segments": len(review),
             "sources": len(sources)}
    violations = []
    for sid, s in sources.items():
        if s["dur"] > 0 and s["removed_ratio"] > p["max_remove_ratio"] + 1e-9:
            violations.append("%s 删除占比 %.1f%% > 上限 %.1f%%（删 %.2fs / 共 %.2fs）"
                              % (sid, s["removed_ratio"] * 100.0, p["max_remove_ratio"] * 100.0,
                                 s["removed"], s["dur"]))
    if len(sources) > 1 and total_ratio > p["max_remove_ratio"] + 1e-9:
        violations.append("全片删除占比 %.1f%% > 上限 %.1f%%"
                          % (total_ratio * 100.0, p["max_remove_ratio"] * 100.0))
    if n_seg > p["max_remove_segments"]:
        violations.append("删除区间 %d 段 > 上限 %d 段" % (n_seg, p["max_remove_segments"]))
    caps = {"max_remove_ratio": p["max_remove_ratio"],
            "max_remove_segments": p["max_remove_segments"],
            "seam_sentence": list(ROUGHCUT_SEAM_SENTENCE),
            "seam_within": list(ROUGHCUT_SEAM_INNER),
            "ok": not violations, "violations": violations}
    doc = {"schema": ROUGHCUT_SCHEMA, "version": "roughcut-1", "created": _now(),
           "params": p, "keeps": keeps, "removes": removes, "review": review,
           "timemap": timemap, "reasons": reasons, "removed_sec_by_reason": sec_by_reason,
           "confidence": dict(conf_counts, overall=overall),
           "sources": sources, "stats": stats, "caps": caps,
           "cut_warnings": cut_warnings, "notes": list(notes or []),
           "confirmed": False}
    doc["candidate_sig"] = roughcut_confirm_sig(doc)
    if confirmed:
        return confirm_roughcut(doc)
    return doc


def load_roughcut(path):
    """读 work/roughcut.json；不存在 / 坏 JSON / 结构不对 -> None（调用方按未粗剪处理）。"""
    p = Path(str(path))
    if not p.is_file():
        return None
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or int(d.get("schema") or 0) != ROUGHCUT_SCHEMA:
        return None
    if not isinstance(d.get("timemap"), list) or not isinstance(d.get("sources"), dict):
        return None
    return d


def _rc_timemap_for(doc, source):
    return [e for e in ((doc or {}).get("timemap") or [])
            if str(e.get("source") or "") == str(source)]


def roughcut_kept_duration(doc, source):
    """该源粗剪后的总时长（秒）；源不在粗剪里返回 None。"""
    sid = str(source)
    entries = _rc_timemap_for(doc, sid)
    if entries:
        return round(max(float(e.get("out_b", 0.0)) for e in entries), 3)
    s = ((doc or {}).get("sources") or {}).get(sid)
    if isinstance(s, dict) and s.get("kept") is not None:
        return round(float(s["kept"]), 3)
    return None


def roughcut_map_time(doc, source, t, snap="forward"):
    """原片秒数 -> 粗剪后保留时间轴的秒数（timemap 映射）。

    snap：落在删除区间/越界时 'forward'（默认，吸附到下一个保留段起点，适合镜头入点）、
    'backward'（上一保留段终点）、'nearest'、None（返回 None）。
    该源不在粗剪 timemap 里返回 None（调用方视为"这个源没粗剪"，按恒等处理）。"""
    entries = _rc_timemap_for(doc, source)
    tf = float(t)
    if not entries:
        s = ((doc or {}).get("sources") or {}).get(str(source))
        if isinstance(s, dict) and s.get("kept") is not None \
                and abs(float(s.get("dur", 0.0)) - float(s.get("kept", 0.0))) < 1e-6:
            return round(tf, 4)
        return None
    eps = 1e-6
    for e in entries:
        oa, ob = float(e["orig_a"]), float(e["orig_b"])
        if oa - eps <= tf <= ob + eps:
            oa2 = min(max(tf, oa), ob)
            return round(float(e["out_a"]) + (oa2 - oa), 4)
    if snap is None:
        return None
    before = [e for e in entries if float(e["orig_b"]) <= tf + eps]
    after = [e for e in entries if float(e["orig_a"]) >= tf - eps]
    if snap == "backward":
        if before:
            return round(float(before[-1]["out_b"]), 4)
        return round(float(after[0]["out_a"]), 4) if after else None
    if snap == "nearest":
        b = float(before[-1]["orig_b"]) if before else None
        a = float(after[0]["orig_a"]) if after else None
        if b is not None and (a is None or (tf - b) <= (a - tf)):
            return round(float(before[-1]["out_b"]), 4)
        return round(float(after[0]["out_a"]), 4) if after else None
    if after:
        return round(float(after[0]["out_a"]), 4)
    return round(float(entries[-1]["out_b"]), 4) if before else None


def roughcut_unmap_time(doc, source, t):
    """粗剪后保留时间轴 -> 原片秒数（逆向映射，F10/词级切点检查用）；越界返回 None。"""
    entries = _rc_timemap_for(doc, source)
    if not entries:
        return None
    tf = float(t)
    for e in entries:
        oa_out, ob_out = float(e["out_a"]), float(e["out_b"])
        # 输出时间轴的接缝处（前段 out_b == 后段 out_a）归**后一段**起点：与剪辑口径一致，
        # 也保证 orig->out->orig 往返在采样点 out_a 上回到本段 orig_a 而不是上一段 orig_b。
        if oa_out - 1e-6 <= tf < ob_out - 1e-6:
            tf2 = min(max(tf, oa_out), ob_out)
            return round(float(e["orig_a"]) + (tf2 - oa_out), 4)
    last = entries[-1]
    if abs(tf - float(last["out_b"])) <= 1e-6:
        return round(float(last["orig_b"]), 4)
    return None


def format_roughcut_report(doc):
    """--list 的人读文本：逐条删/审/告警/硬上限结论（与 work/roughcut.json 同源）。"""
    p = doc.get("params") or {}
    lines = ["粗剪候选（候选只列不删；--confirm 后才写 confirmed=true 供 edl 映射）"]
    lines.append("参数：口癖表=%s；句间气口 %.2f+%.2f=%.2fs；句中气口 %.2f+%.2f=%.2fs；"
                 "上限 删除占比≤%.0f%% / 区间≤%d 段"
                 % (p.get("filler_lang"), float(p.get("pad_in", 0.0)), float(p.get("pad_out", 0.0)),
                    float(p.get("pad_in", 0.0)) + float(p.get("pad_out", 0.0)),
                    float(p.get("inner_pad_in", 0.0)), float(p.get("inner_pad_out", 0.0)),
                    float(p.get("inner_pad_in", 0.0)) + float(p.get("inner_pad_out", 0.0)),
                    float(p.get("max_remove_ratio", 0.0)) * 100.0,
                    int(p.get("max_remove_segments", 0))))
    for sid, s in (doc.get("sources") or {}).items():
        lines.append("")
        lines.append("### 源 %s  原长 %.2fs → 保留 %.2fs（删 %.2fs / %.1f%%，%d 段删除；语音依据 %s）"
                     % (sid, float(s.get("dur", 0.0)), float(s.get("kept", 0.0)),
                        float(s.get("removed", 0.0)), float(s.get("removed_ratio", 0.0)) * 100.0,
                        int(s.get("removed_segments", 0)), s.get("speech_source") or "-"))
        for r in [x for x in doc.get("removes") or [] if str(x.get("source")) == sid]:
            lines.append("  [删] %8.3f–%8.3f (%5.2fs)  %-13s %-6s  %s"
                         % (float(r["a"]), float(r["b"]), float(r["b"]) - float(r["a"]),
                            r.get("reason"), r.get("confidence"), r.get("detail", "")))
    if not doc.get("removes"):
        lines.append("  （没有需要删的候选）")
    if doc.get("review"):
        lines.append("")
        lines.append("待人工复核（review，不会自动删）：")
        for r in doc["review"]:
            lines.append("  [?] %s %8.3f–%8.3f  %-11s %-6s  %s"
                         % (r.get("source"), float(r["a"]), float(r["b"]),
                            r.get("reason"), r.get("confidence"), r.get("detail", "")))
    for w in doc.get("cut_warnings") or []:
        lines.append("  [warn] %s：%s" % (w.get("source"), w.get("warning")))
    caps = doc.get("caps") or {}
    if caps.get("ok"):
        lines.append("硬上限：OK（删除占比与段数均在限内）")
    else:
        lines.append("硬上限：不通过 —— " + "；".join(caps.get("violations") or []))
    return "\n".join(lines)


def roughcut_audition(footage, doc, work, *, seam_pad=0.7, max_clips=40):
    """--audition：为每个接缝导出试听片段（前段结尾 seam_pad 秒 + 后段开头 seam_pad 秒拼起来）
    与切点帧联系表 -> work/roughcut_audition/（wav + png + sheet.png + manifest.json）。
    用 numpy 切片原音轨写 24k 单声道 wav（不依赖网络/额外编码器）；帧用 filmkit.snap。
    只导出前 max_clips 个接缝，截断写进 manifest（不静默漏）。"""
    import wave
    import numpy as np
    work = Path(work)
    outdir = work / "roughcut_audition"
    outdir.mkdir(parents=True, exist_ok=True)
    srcs = source_map(footage)
    clips, skipped, joins = [], [], []
    for sid in (doc.get("sources") or {}):
        if sid not in srcs:
            skipped.append("%s：footage.json 里没有这个源" % sid)
            continue
        path = source_path(footage, srcs[sid])
        if not path.exists():
            skipped.append("%s：文件不存在 %s" % (sid, path))
            continue
        try:
            rec = probe_file(path)
        except SystemExit:
            rec = {}
        if not rec.get("has_audio"):
            skipped.append("%s：没有音轨，跳过试听" % sid)
            continue
        tm = sorted(_rc_timemap_for(doc, sid), key=lambda e: float(e.get("orig_a", 0.0)))
        for k in range(len(tm) - 1):
            joins.append({"source": sid, "path": str(path), "is_video": bool(rec.get("video")),
                          "dur": float(rec.get("dur") or 0.0),
                          "prev_end": float(tm[k]["orig_b"]), "next_start": float(tm[k + 1]["orig_a"]),
                          "join_out": float(tm[k + 1]["out_a"]), "idx": len(joins)})
    total_seams = len(joins)
    truncated = total_seams > int(max_clips)
    audio_cache = {}
    sr = 24000
    for j in joins[:int(max_clips)]:
        sid = j["source"]
        p, q = float(j["prev_end"]), float(j["next_start"])
        if sid not in audio_cache:
            try:
                audio_cache[sid] = _decode_pcm(j["path"], sr=sr)
            except SystemExit as exc:
                skipped.append("%s：解码失败 %s" % (sid, exc))
                audio_cache[sid] = None
        samples = audio_cache[sid]
        if samples is None:
            continue
        a0 = max(0, int(round((p - seam_pad) * sr)))
        a1 = min(samples.size, max(0, int(round(p * sr))))
        b0 = min(samples.size, max(0, int(round(q * sr))))
        b1 = min(samples.size, int(round((q + seam_pad) * sr)))
        parts = []
        if a1 > a0:
            parts.append(samples[a0:a1])
        if b1 > b0:
            parts.append(samples[b0:b1])
        if not parts:
            skipped.append("接缝 #%03d（%s @%.2fs）：原音轨切不出片段" % (j["idx"], sid, q))
            continue
        seg = np.concatenate(parts)
        wav = outdir / ("seam_%03d_%s_%08.2fs.wav" % (j["idx"], sid, q))
        pcm = (np.clip(seg, -1.0, 1.0) * 32767.0).astype(np.int16)
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.tobytes())
        frame = None
        if j["is_video"]:
            png = outdir / ("seam_%03d_%s_%08.2fs.png" % (j["idx"], sid, q))
            try:
                t_snap = min(max(0.0, q + 0.05), max(0.0, j["dur"] - 0.05))
                filmkit.snap(j["path"], t_snap, str(png))
                if png.is_file():
                    frame = str(png)
            except Exception as exc:  # noqa: BLE001 —— 抽帧失败只影响联系表，不丢试听片段
                skipped.append("接缝 #%03d 抽帧失败：%s" % (j["idx"], exc))
        rem = None
        for r in doc.get("removes") or []:
            if str(r.get("source")) == sid and abs(float(r["a"]) - p) < 0.01 \
                    and abs(float(r["b"]) - q) < 0.01:
                rem = {"a": r["a"], "b": r["b"], "reason": r.get("reason"),
                       "confidence": r.get("confidence"), "detail": r.get("detail")}
                break
        clips.append({"idx": j["idx"], "source": sid, "join_orig": round(q, 3),
                      "join_out": round(j["join_out"], 3), "wav": str(wav),
                      "frame": frame, "remove": rem})
    sheet = None
    frames = [c for c in clips if c.get("frame")]
    if frames:
        try:
            from PIL import Image, ImageDraw
            cols, tw = 4, 320
            im0 = Image.open(frames[0]["frame"])
            th = max(2, int(round(tw * im0.height / float(im0.width))))
            rows = (len(frames) + cols - 1) // cols
            bar = 34
            sh = Image.new("RGB", (cols * tw, rows * (th + bar)), (10, 11, 13))
            dr = ImageDraw.Draw(sh)
            for i, c in enumerate(frames):
                im = Image.open(c["frame"]).convert("RGB").resize((tw, th), Image.LANCZOS)
                x, y = (i % cols) * tw, (i // cols) * (th + bar)
                sh.paste(im, (x, y))
                dr.text((x + 6, y + th + 6),
                        "#%03d %s orig %.2fs -> out %.2fs"
                        % (c["idx"], c["source"], c["join_orig"], c["join_out"]),
                        fill=(230, 230, 230))
            sheet_p = outdir / "sheet.png"
            sh.save(str(sheet_p))
            sheet = str(sheet_p)
        except Exception as exc:  # noqa: BLE001 —— 缺 PIL/坏帧只跳过联系表
            skipped.append("联系表生成失败：%s" % exc)
            sheet = None
    manifest = {"schema": 1, "created": _now(), "seam_pad": float(seam_pad),
                "clips": clips, "total_seams": total_seams, "truncated": truncated,
                "max_clips": int(max_clips), "skipped": skipped, "sheet": sheet}
    (outdir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    return manifest


# ============================================================================
# 8. 镜头边界索引（scdet）与按镜头定位（P1-3）
# ============================================================================
# 为什么：关键词 locate 只能回答"哪一句转了写什么"，回答不了"这句落在第几个镜头里"；
# 长素材内部的硬切点是人工填 lines[].shot.at 时最缺的信息。这里用 ffmpeg 内置 scdet
# （零新依赖）建镜头边界索引，按 (路径, size, mtime_ns, threshold, min_duration) 走
# cache_key 复用（与转写/下载缓存同一套 TTL 与目录）。定位仍默认走关键词：--by-scene
# 是显式开关，不改变既有 --stage locate --keywords 的输出。
# 借鉴：HKUDS/VideoAgent scenes.py（MIT）的 scdet 命令形态与"镜头边界=可复用索引"。
SCENES_SCHEMA = 1
SCDET_THRESHOLD = 10.0
SCENES_MIN_DURATION = 1.0
_SCDET_TIME_RE = re.compile(r"lavfi\.scd\.time\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)")
_SHOWINFO_PTS_RE = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")


def _scdet_run(path, threshold):
    """跑 ffmpeg scdet -> (切点秒列表, stderr, backend)。老 ffmpeg 没有 scdet 时退回
    select(scene)+showinfo（阈值按 scdet=10 折算成 scene=0.3），仍然只用 ffmpeg 内置滤镜。"""
    vf = "scale='min(iw,320)':-2,scdet=threshold=%g:sc_pass=1" % float(threshold)
    p = filmkit._run([filmkit.FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
                      "-an", "-vf", vf, "-f", "null", "-"])
    err = (p.stderr or b"").decode("utf-8", "replace")
    if p.returncode == 0:
        cuts = [float(m.group(1)) for m in _SCDET_TIME_RE.finditer(err)]
        return cuts, err, "scdet"
    low = err.lower()
    if "scdet" in low and ("no such filter" in low or "not found" in low):
        vf2 = "scale='min(iw,320)':-2,select='gt(scene,0.3)',showinfo"
        p2 = filmkit._run([filmkit.FFMPEG, "-hide_banner", "-nostats", "-i", str(path),
                           "-an", "-vf", vf2, "-f", "null", "-"])
        err2 = (p2.stderr or b"").decode("utf-8", "replace")
        if p2.returncode == 0:
            cuts = []
            for line in err2.splitlines():
                if "showinfo" in line and "pts_time" in line:
                    m = _SHOWINFO_PTS_RE.search(line)
                    if m:
                        cuts.append(float(m.group(1)))
            return cuts, err2, "showinfo"
        raise SystemExit("镜头边界检测失败（scdet 不可用，showinfo 回退也失败，rc=%d）：%s"
                         % (p2.returncode, err2.strip()[-400:]))
    raise SystemExit("镜头边界检测失败（ffmpeg rc=%d）：%s" % (p.returncode, err.strip()[-400:]))


def detect_scenes(path, *, threshold=SCDET_THRESHOLD, min_duration=SCENES_MIN_DURATION,
                  work=None, force=False, cache=True, dur=None):
    """镜头边界索引（scdet，默认 threshold=10、最短 1s）-> work/scenes.json 的数据源。

    缓存：cache_key("scenes", {解析路径, size, mtime_ns, threshold, min_duration}) 存
    <cache_root>/；命中返回 cached=True。图片源返回空 scenes（is_image=True，不报错）。
    返回值 {schema, src, dur, threshold, min_duration, backend, cuts, raw_cuts, scenes, cached}；
    scenes=[{i, a, b, dur}]，边界处归后一镜。"""
    p = Path(str(path))
    if not p.exists():
        raise SystemExit("要建镜头索引的素材不存在：%s" % p)
    threshold = float(threshold)
    min_duration = float(min_duration)
    resolved = str(p.resolve())
    if p.suffix.lower() in IMAGE_EXT:
        return {"schema": SCENES_SCHEMA, "src": resolved, "is_image": True, "dur": 0.0,
                "threshold": threshold, "min_duration": min_duration, "backend": None,
                "cuts": [], "raw_cuts": [], "scenes": [], "cached": False, "created": _now()}
    st = p.stat()
    key = cache_key("scenes", {"path": resolved, "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                               "threshold": threshold, "min_duration": min_duration})
    root = cache_root(work=work, enabled=cache)
    if root is not None and not force:
        hit = cache_lookup(root, key, ".json")
        if hit is not None:
            try:
                data = json.loads(Path(str(hit)).read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("scenes"), list):
                    out = dict(data)
                    out["cached"] = True
                    return out
            except (OSError, ValueError):
                pass
            cache_drop(root, key, ".json")
    dur_v = dur
    if dur_v is None:
        try:
            dur_v = filmkit.media_dur_checked(str(p), "镜头索引")
        except RuntimeError:
            try:
                dur_v = float(probe_file(p).get("dur") or 0.0)
            except SystemExit:
                dur_v = 0.0
    dur_v = round(float(dur_v or 0.0), 3)
    raw_cuts, _err, backend = _scdet_run(p, threshold)
    if dur_v <= 0 and raw_cuts:
        dur_v = round(max(raw_cuts), 3)
    dedup = []
    for t in sorted(raw_cuts):
        t = round(float(t), 3)
        if t <= 0.0 or (dur_v and t >= dur_v - 0.02):
            continue
        if dedup and abs(t - dedup[-1]) < 0.05:
            continue
        dedup.append(t)
    cuts, prev = [], 0.0
    for t in dedup:
        if t - prev >= min_duration and (not dur_v or dur_v - t >= min_duration):
            cuts.append(t)
            prev = t
    bounds = [0.0] + cuts + ([dur_v] if dur_v else [])
    scenes = []
    for i in range(len(bounds) - 1):
        a, b = round(bounds[i], 3), round(bounds[i + 1], 3)
        if b - a > 1e-6:
            scenes.append({"i": len(scenes), "a": a, "b": b, "dur": round(b - a, 3)})
    data = {"schema": SCENES_SCHEMA, "src": resolved, "is_image": False, "dur": dur_v,
            "threshold": threshold, "min_duration": min_duration, "backend": backend,
            "cuts": cuts, "raw_cuts": dedup, "scenes": scenes, "created": _now(),
            "cached": False}
    if root is not None:
        try:
            if force:
                cache_drop(root, key, ".json")
            cache_json(root, key, lambda: {k: v for k, v in data.items() if k != "cached"},
                       extra={"kind": "scenes", "src": resolved})
        except OSError as exc:
            log("  [WARN] 镜头索引缓存写入失败（不影响本次）：%s" % exc)
    return data


def scene_of(scenes, t):
    """t 落在哪一镜（边界处归后一镜）；scenes 可传 detect_scenes 返回或场景列表。"""
    if isinstance(scenes, dict):
        scenes = scenes.get("scenes") or []
    items = list(scenes or [])
    tf = float(t)
    for s in items:
        a, b = float(s.get("a", 0.0)), float(s.get("b", 0.0))
        if a - 1e-6 <= tf < b - 1e-6:
            return s
    if items and abs(tf - float(items[-1].get("b", 0.0))) <= 1e-6:
        return items[-1]
    return None


def locate_by_scene(scenes, transcript=None, keywords=None):
    """镜头边界 + 转写文本对齐：每镜一行 {i, a, b, dur, text, segs, hits}。
    没有 transcript 时 text 为空（纯画面镜头表）；keywords 只统计命中数（不过滤行）。"""
    if isinstance(scenes, dict):
        scenes = scenes.get("scenes") or []
    segs = _rc_segs(transcript) if transcript else []
    kws = [str(k) for k in (keywords or []) if str(k)]
    rows = []
    for s in scenes or []:
        a, b = float(s.get("a", 0.0)), float(s.get("b", 0.0))
        inside, texts, hits = [], [], 0
        for sg in segs:
            mid = (sg["a"] + sg["b"]) / 2.0
            overlap = min(b, sg["b"]) - max(a, sg["a"])
            if (a <= mid < b) or (overlap > 0.25 * (sg["b"] - sg["a"])):
                inside.append({"a": sg["a"], "b": sg["b"], "t": sg["t"]})
                texts.append(sg["t"])
                hits += sum(1 for k in kws if k and k in sg["t"])
        rows.append({"i": s.get("i", len(rows)), "a": round(a, 3), "b": round(b, 3),
                     "dur": round(b - a, 3), "text": " ".join(texts)[:200],
                     "segs": inside, "hits": hits})
    return rows


def scene_report(rows, source=None, keywords=None):
    """locate_by_scene 的行 -> 人读文本（--by-scene 打印用）。"""
    lines = []
    if source:
        lines.append("### %s" % source)
    if keywords:
        lines.append("关键词: %s" % " / ".join(keywords))
    if not rows:
        lines.append("（没有镜头）")
        return "\n".join(lines)
    for r in rows:
        line = "[镜 %02d] %8.2f-%8.2f (%5.2fs)" % (int(r["i"]), float(r["a"]), float(r["b"]), float(r["dur"]))
        if keywords:
            line += "  hits=%d" % int(r.get("hits") or 0)
        if r.get("text"):
            line += "  " + str(r["text"])[:60]
        lines.append(line)
    return "\n".join(lines)


def load_transcripts(work):
    """读 work/transcripts/*.json（跳过 index.json；enabled=false 的跳过记录不算）。"""
    tdir = Path(str(work)) / "transcripts"
    out = []
    if not tdir.is_dir():
        return out
    for p in sorted(tdir.glob("*.json")):
        if p.name == "index.json":
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("enabled") is not False:
            out.append(d)
    return out


def match_transcript(transcripts, source_id, path=None):
    """转写 -> 源：先 source_id；再 src 解析路径相同；再同名 stem（仅在转写无 source_id 时）。"""
    sid = str(source_id or "")
    for d in transcripts or []:
        if str(d.get("source_id") or "") == sid:
            return d
    if path is not None:
        try:
            target = os.path.normcase(str(Path(str(path)).resolve()))
        except OSError:
            target = os.path.normcase(os.path.abspath(str(path)))
        for d in transcripts or []:
            src = d.get("src")
            if not src:
                continue
            try:
                cur = os.path.normcase(str(Path(str(src)).resolve()))
            except OSError:
                cur = os.path.normcase(os.path.abspath(str(src)))
            if cur == target:
                return d
        for d in transcripts or []:
            src = d.get("src")
            if not src or d.get("source_id"):
                continue
            if Path(str(src)).stem == Path(str(path)).stem:
                return d
    return None


# ============================================================================
# 9. selftest：素材缓存三件套的回归（--selftest 用）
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
