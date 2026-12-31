# -*- coding: utf-8 -*-
"""render.py — 一条命令从剧本到成片。

    python render.py --script film.json --scenes scenes.py --out out/film.mp4 [--stage all]

阶段（每个 stage 只做自己的事，不顺手重渲全片）：
    style   解析设计 -> work/style.json（画风/配乐/旁白/节奏一次定死）
    tts     逐句合成旁白 + 实测时长（带输入校验的缓存；按声线计划换人换语气）
    layout  由实测时长排时间轴 -> timeline.json / sub.srt / sub.ass（含停留窗口 hold）
    cues    画面提示点 -> work/cues.json（web 引擎从页面导出，pil 引擎从 film.json 生成）
    score   参数化配乐 -> work/music.wav（musicgen；缺了直接报错，不再回退模板引擎）
    sfx     按提示点合成音效轨 -> work/sfx.wav（sfxkit；无则跳过）
    audio   三总线混音（旁白 + 配乐 + 音效，音效响起时配乐让位）-> audio.wav
    frames  逐帧渲染 -> silent.mp4（--engine pil|web；分块并行、断点续跑）
    mux     合成（视频流 copy，两遍 loudnorm）
    qa      质检 + 抽帧 + 联系表 + 帧级深检（闪烁/空窗/音画同步）
    stills  只渲染若干关键帧做母版预览（不生成视频）
    review  独立终检评审包 -> work/review/（每镜 enter/settle 两张帧 + PACKET.md + 门禁摘要）
    accept  人工签核一道闸（--gate style|stills|facts|review|release），写 work/signoff.json
    explain 打印"现在哪些 stage 是旧的、为什么、该跑什么"（--explain-stale 的入口）

依赖顺序：style -> tts -> layout -> score -> beats -> cues -> sfx -> audio -> frames -> mux -> qa。
--stage all 按顺序跑完；单跑某个 stage 时，若前置产物缺失会明确报错并提示先跑哪个。
--engine 覆盖 film.json 的 engine：pil = Pillow 逐帧（默认，依赖最少）；web = 无头浏览器逐帧。

每个 stage 都往「门禁账本」记结论（pass / fail / skipped 三档），并在
--stage qa（或 --stage all 收尾）写出 out/QC-REPORT.md：这是**机器可读的交付结论**，
而不是"agent 在对话里复述质检结果"。人工签核走 --stage accept，绑内容指纹——
改了剧本 / scenes.py / 引擎，旧签核自动失效。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _early_layout(argv=None):
    """在 import filmkit **之前**把 --layout 落到环境变量。

    Thin wrapper：真正实现在 _bootstrap.early_layout（唯一一份，含白名单校验）。
    必须在模块顶部、业务 import 之前调用：scenes.py 的 `from filmkit import W, H`
    在导入那一刻就绑死了画布。
    """
    from _bootstrap import early_layout
    return early_layout(argv)


_early_layout()

import filmkit as K
import gates as GT
import stagewatch as SW

STAGES = ("style", "tts", "layout", "cues", "score", "sfx", "audio", "frames",
          "mux", "qa", "beats", "stills", "review", "editlist", "jianying",
          "accept", "explain", "all")

# --stage 多值时的**真实出片依赖顺序**（与 main 里 dispatch 的先后一致）：
#   * style/tts/layout 是上游产物；
#   * score 必须在 beats/cues 之前——cues 要对着这一版 music.wav 解拍（G14 的
#     musicFp 校验），先跑 cues 会拿上一轮的音乐建网格，错位且门禁看不出来；
#   * editlist 排在 qa 后（要读 cues.json 的音效落点）；
#   * jianying 是出口（要 --no-subs 的干净画面），不在出片必经序列里。
# 注意它**不是** STAGES 的子集顺序：STAGES 是 CLI 合法值清单（历史上 cues 写在
# score 前），拿它排序会把 cues 排到 score 前面，与真实依赖相反。
ALL_ORDER = ("style", "tts", "layout", "score", "beats", "cues", "sfx", "audio",
             "frames", "mux", "qa", "editlist")

# 两处直接调 ffmpeg 的超时上限（秒）：filmkit._run 统一 900s 并转成可读 RuntimeError，
# 这两个附带动作以前是裸 subprocess.run —— 坏输入会让整条管线无限挂起。
# GIF 只是"快速看一眼"的派生产物；抽一帧更该是秒级。
GIF_TIMEOUT_S = 300
FRAME_EXTRACT_TIMEOUT_S = 120

# _render_range 每帧都要主题：按 script 对象缓存一次，避免每帧重新解析（几百毫秒的浪费）
_THEME_CACHE = {}

# 本次运行的门禁账本（main() 里建；stage 函数通过它记账）
_LEDGER = None


def _gate():
    """取当前账本；被单测直接调用 stage 函数时返回 None（不记账，照常打印）。"""
    return _LEDGER


def _setup_stdio():
    """输出被管道/文件重定向时把 stdout/stderr 切到 UTF-8。

    只在"非交互"时切（isatty=False）：Windows 下 python render.py ... | tee out.log
    的 stdout 默认是 GBK 代码页，日志里中文全是乱码；真实控制台保持系统编码，
    交互运行时中文照样正常。与 musicgen / webengine 的入口处理保持同一口径。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _file_sha1(path):
    """文件内容指纹（缺文件返回 missing，不抛异常）。"""
    try:
        h = hashlib.sha1()
        with open(str(path), "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
        return h.hexdigest()[:16]
    except OSError:
        return "missing"


def _scene_frame_bounds(tl):
    """把时间轴切成"每段一条"的帧区间，返回 [(i, f0, f1), ...]，恰好铺满 [0, frames)。

    为什么按段切而不是按固定帧数切：固定 2400 帧的块横跨若干段，改任意一句都会让整块
    （以及所有随后的块）的指纹失效 —— 实测一部 27 段 6 分钟片，改一行文案就要重渲 9767 帧
    约 100 s。按段切之后，受影响的只有被改那一段（约 2–13 s / 60–400 帧）。

    边界用 round(start*fps) 而不是累加：累加会漂，而 tl["scenes"] 的 start/end 本来就是
    由同一套取整算出来的，round 回去与时间轴逐帧对齐。最后一段强制收到 frames 上，
    保证没有尾帧被漏掉（也不会越界）。
    """
    fps = float(tl["fps"])
    total = int(tl["frames"])
    out = []
    scenes = tl.get("scenes") or []
    for i, s in enumerate(scenes):
        f0 = int(round(float(s.get("start") or 0.0) * fps))
        f1 = total if i == len(scenes) - 1 else int(round(float(s.get("end") or 0.0) * fps))
        # 相邻段必须首尾相接：时间轴有 min_dur 夹持时，个别段可能算成 0 帧或倒挂。
        if out and f0 != out[-1][2]:
            f0 = out[-1][2]
        f1 = max(f0, min(f1, total))
        if f0 >= total:
            break
        out.append((i, f0, f1))
    if not out:
        return [(0, 0, total)]
    # 兜底：最后一段必须收到 total
    i, f0, f1 = out[-1]
    out[-1] = (i, f0, total)
    return out


def _scene_chunk_stamp(tl, script, scenes_path, idx, f0, f1, crf, preset, engine):
    """单段分块的指纹：只含这一段自己的输入。

    刻意**不含**整份 timeline / 整份 script：那正是固定分块的问题——任何改动都会让全部
    块失效。这里只放这一段的 scene（含 start/end/dur/sub/type/items…）与该段用到的
    全局量（总帧数、fps、画幅、主题指纹、scenes.py 内容、编码参数）。

    仍然安全的理由：场景函数是 draw_frame(scene, t_local, dur, t_global, script, frame)，
    对同一 (scene, t_local, dur, t_global, script 中本段相关的字段) 是纯函数；
    跨段连续动效走 t_global/frame，而这两者由本段 f0 与 fps 唯一确定 —— 所以
    "本段 f0 变了" 一定会进指纹（f0 在 payload 里），不会出现"复用了错位帧"。
    """
    scene = (tl.get("scenes") or [])[idx] if idx < len(tl.get("scenes") or []) else {}
    # 白名单必须覆盖 draw_frame 真正读到的**全部** scene 字段。
    # 漏掉的后果是静默复用错画面：改 scene_type/decor/layout/variant/phase 后指纹不变，
    # `--resume` / `--segments` 照旧复用上一版的段（实测：只改 scene_type，stamp 完全一致）。
    # 而且 grammar 会按**前一段**的 chapter/类型降权来决定本段构图，所以"改前一段"就能让
    # 后一段换构图——那段自己的 id/text 都没变，恰好绕过全部旧字段。
    # _stats/_sides/_steps/_series 不在这里：它们由 grammar 从 items/text 派生、不进 timeline
    # （timeline 里读不到），护栏见 selfcheck 的 AST 断言（scenes.py 里 scene.get 的键
    # 必须落在本白名单或派生字段集合内）。
    keep = ("id", "start", "end", "dur", "text", "sub", "midcap", "big", "subtitle",
            "chapter", "kicker", "kind", "type", "tone", "items", "stats", "series",
            "sides", "steps", "quote", "by", "voice", "words_abs",
            # ---- 构图字段：draw_frame 按它们选绘制器 / 版式 / 装饰密度 / 相位 ----
            "scene_type", "scene_variant", "scene_decor", "scene_layout", "scene_phase",
            # ---- draw_frame 直接读的其余 scene 字段 ----
            "theme", "lead")
    slim = {k: scene.get(k) for k in keep if scene.get(k) is not None}
    # title / end_text 也要进指纹：draw_frame 直接读它们（封面标题、收尾大字）。
    # _style 不进（体量大），主题改动用 _theme_fp 覆盖。
    script_slim = {k: script.get(k)
                   for k in ("video", "subtitle", "_total", "title", "end_text")
                   if script.get(k) is not None}
    # _no_subs 是烧录开关：同一段带字幕/不带字幕的帧完全不同，必须进指纹
    # （否则先 --resume 出过带字幕的段、再 --no-subs --resume 会直接复用旧段）。
    # 只在为真时写入：_no_subs=False 与未设置应与历史指纹一致（旧段仍可复用）。
    if script.get("_no_subs"):
        script_slim["_no_subs"] = True
    payload = dict(f0=int(f0), f1=int(f1), fps=int(tl["fps"]), frames=int(tl["frames"]),
                   crf=int(crf), preset=str(preset), engine=str(engine),
                   scenes=_file_sha1(scenes_path),
                   theme=str(script.get("_theme_fp") or ""),
                   script=json.dumps(script_slim, sort_keys=True, ensure_ascii=False, default=str),
                   scene=json.dumps(slim, sort_keys=True, ensure_ascii=False, default=str))
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def _frames_plan_stamp(tl, script, scenes_path, chunk):
    """分块计划的指纹：时长 / scenes.py 内容 / 剧本快照 / 时间轴内容任一变化，旧分块就画出错帧。

    断点续跑只看"分块文件在不在"是危险的：改一句台词 -> 时间轴变了 -> 旧分块
    仍然被跳过复用，最后拼出一部"画面和旁白对不上"的片子却不报错。

    为什么不能只哈希 total/frames/fps：字幕窗口（voice_start/voice_end）与词级断点
    （words_abs）都在 tl["scenes"] 里，而它们可以在 total 分毫不动的情况下变化
    ——逐句被 min_dur 夹住时，重新合成的 TTS 只改句内时长、不改段落总长。只比三个
    标量会让这种情况静默复用旧分块（字幕按上一版的词断行画）。代价是每家分块计划
    多一次 timeline.json 的 json.dumps（几十 KB，相对渲一帧可忽略）。
    """
    body = json.dumps(dict(script), sort_keys=True, ensure_ascii=False, default=str)
    tl_body = json.dumps(tl, sort_keys=True, ensure_ascii=False, default=str)
    payload = dict(total=round(float(tl["total"]), 3), frames=int(tl["frames"]),
                   fps=int(tl["fps"]), chunk=int(chunk),
                   timeline=hashlib.sha1(tl_body.encode("utf-8")).hexdigest()[:16],
                   scenes=_file_sha1(scenes_path),
                   script=hashlib.sha1(body.encode("utf-8")).hexdigest()[:16])
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:16]

# 可选模块：缺哪个就明确报错/跳过，不影响主流程
HERE_SCRIPTS = str(HERE)


def _opt_module(name, hint):
    """按需 import 同目录的可选模块；缺了给一句能照着做的提示。"""
    if HERE_SCRIPTS not in sys.path:
        sys.path.insert(0, HERE_SCRIPTS)
    try:
        return __import__(name)
    except Exception as e:                                  # noqa: BLE001
        raise SystemExit("[缺少 %s.py] %s（%s）" % (name, hint, e)) from e


def _try_module(name):
    """尽力 import 可选模块；缺了返回 None（用于"有就多做一步"的增强，不阻断主流程）。"""
    if HERE_SCRIPTS not in sys.path:
        sys.path.insert(0, HERE_SCRIPTS)
    try:
        return __import__(name)
    except Exception:                                       # noqa: BLE001
        return None


def _engine(script, override=None):
    return (override or script.get("engine") or "pil").lower()


def _web_entry(script):
    """浏览器渲染的入口 HTML：film.json 的 web.entry，或项目目录下 web/index.html。"""
    web = script.get("web") or {}
    entry = web.get("entry") or os.path.join(script.get("_dir", "."), "web", "index.html")
    entry = str(Path(entry).resolve())
    if not os.path.exists(entry):
        raise SystemExit(
            "[缺少 web 页面] %s\n"
            "  web 引擎需要**你自己的页面**（本技能不提供模板）。\n"
            "  PIL 路线不需要页面，零拷贝就能出片（--engine pil）。\n"
            "  想先跑通 web 链路可拷示例页：\n"
            "    cp -r <SKILL_DIR>/assets/web ./web   # 示例页只有 3 段占位场景，不是出片模板\n"
            "  或在 film.json 里写 web.entry 指向你自己的页面。" % entry)
    return entry


def _web_where(entry):
    """报错里告诉用户 DURATION / FPS 到底写在哪：入口 HTML + 同目录脚本 + 一条能照抄的 grep。

    只报入口 HTML 不够用：模板的 window.DURATION 写在 web/film.js 开头（engine.js 另有
    兜底默认值），用户拿到 index.html 还是得全文翻。这里把候选文件一起列出来。
    """
    d = os.path.dirname(entry)
    try:
        scripts = sorted(n for n in os.listdir(d)
                         if n.lower().endswith((".js", ".mjs", ".html")))
    except OSError:
        scripts = []
    tail = ("要改的文件：%s（入口 HTML）" % entry)
    if scripts:
        tail += "；页面脚本在 %s%s" % (
            d, "（%s）" % " / ".join(scripts) if len(scripts) <= 6 else "")
    tail += "\n  查 DURATION / FPS 定义在哪：grep -n \"window.DURATION\\|global.DURATION\\|DURATION =\" %s" % d
    return tail


# ---------------------------------------------------------------- 装载
def load_module(path: str, name="film_scenes"):
    """每次都用独立模块名 + 全新 module 对象，避免跨片污染（否则会渲染出上一部片）。"""
    path = str(Path(path).resolve())
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def load_script(p) -> dict:
    """读剧本并做前置校验：坏 film.json 给一句能照着改的错，而不是 Python traceback。"""
    p = Path(p).resolve()
    if not p.exists():
        raise SystemExit("[缺少剧本] %s（--script 指向 film.json）" % p)
    try:
        s = json.load(open(p, encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit("[剧本格式错误] %s 不是合法 JSON：%s" % (p, e)) from e
    if not isinstance(s, dict):
        raise SystemExit("[剧本格式错误] %s 顶层必须是一个 JSON 对象" % p)
    for req in ("title", "lines"):
        if req not in s:
            raise SystemExit("film.json 缺少字段: " + req)
    lines = s["lines"]
    if not isinstance(lines, list) or not lines:
        raise SystemExit("film.json 的 lines 必须是非空数组（当前是 %r）" % (lines,))
    for k in ("music", "sfx", "web"):
        if s.get(k) is not None and not isinstance(s.get(k), dict):
            raise SystemExit("film.json 的 %s 必须是对象（当前是 %s）" % (k, type(s[k]).__name__))
    # bpm 允许 "auto"（由风格梯度 + 内容指纹决定）。
    # 同时允许写在 music.bpm 里（优先级更高）。
    for _k, _v in (("bpm", s.get("bpm")),
                   ("music.bpm", (s.get("music") or {}).get("bpm"))):
        if _v in (None, "") or (isinstance(_v, str) and _v.strip().lower() == "auto"):
            continue
        try:
            if float(_v) <= 0:
                raise ValueError("必须大于 0")
        except (TypeError, ValueError) as e:
            raise SystemExit("film.json 的 %s 必须是正数或 \"auto\"（收到 %r：%s）"
                             % (_k, _v, e)) from e
    seen = set()
    for i, ln in enumerate(lines):
        if not isinstance(ln, dict):
            raise SystemExit("film.json 的 lines[%d] 必须是对象（当前是 %s）"
                             % (i, type(ln).__name__))
        if not str(ln.get("text") or "").strip():
            raise SystemExit("film.json 的 lines[%d] 缺少 text（朗读文本）" % i)
        ln.setdefault("id", "l%02d" % (i + 1))
        ln.setdefault("sub", ln["text"])
        sid = str(ln["id"])
        if sid in seen:
            raise SystemExit("film.json 的 lines id 重复: %r（TTS 文件与 cue 都会串）" % ln["id"])
        seen.add(sid)
    s["_path"] = str(p)
    s["_dir"] = str(p.parent)
    return s


def _to_gif(mp4, gif, fps=12, width=640):
    """mp4 -> GIF（两遍调色板，避免"一屏噪点"的默认调色板）。

    GIF 只用来"快速看一眼大概长什么样"（发给别人、贴到文档里），
    不是交付物：它没有声音、色彩也被量化。真正的交付仍是 mp4。
    """
    pal = gif + ".palette.png"
    vf1 = "fps=%d,scale=%d:-1:flags=lanczos,palettegen=stats_mode=diff" % (fps, width)
    vf2 = "fps=%d,scale=%d:-1:flags=lanczos,paletteuse=dither=bayer:bayer_scale=3" % (fps, width)
    for args in ([K.FFMPEG, "-y", "-v", "error", "-i", str(mp4), "-vf", vf1, pal],
                 [K.FFMPEG, "-y", "-v", "error", "-i", str(mp4), "-i", pal,
                  "-lavfi", vf2, "-loop", "0", str(gif)]):
        # 必须带 timeout：这里以前是裸 subprocess.run，坏输入/卡死的 ffmpeg
        # 会把整条管线无限挂起，而 GIF 只是"快速看一眼"的附带产物。
        try:
            p = subprocess.run(args, capture_output=True, timeout=GIF_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise RuntimeError("GIF 生成超时（>%d s）：%s"
                               % (GIF_TIMEOUT_S, os.path.basename(gif))) from None
        if p.returncode != 0:
            raise RuntimeError("GIF 生成失败: " + p.stderr.decode("utf-8", "replace")[:400])
    try:
        os.remove(pal)
    except OSError:
        pass
    return gif


def _need(cond, msg):
    if not cond:
        raise SystemExit("[前置产物缺失] " + msg)


# ---------------------------------------------------------------- 风格解析
def _design_path(work):
    return os.path.join(str(work), "design.json") if work else ""


def _plan_from_design(script, work, verbose=True):
    """如果 work/design.json 存在（用户已确认提案），**以它为准**解析计划。

    这是唯一主路径：design.json 是"这一版长什么样"的冻结点，剧本只提供台词。
    返回 None 表示没有 design（调用方按 fail-closed 报错并给出两步指引）。
    """
    direct = script.get("design")
    design = None
    if isinstance(direct, dict):
        design = direct
    else:
        p = _design_path(work)
        if p and os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    design = json.load(fh)
            except (OSError, json.JSONDecodeError) as e:
                raise SystemExit("[design] %s 读不出来：%s（重新 propose.py --confirm 一次）"
                                 % (p, e)) from e
    if not isinstance(design, dict):
        return None
    # 人工覆盖层（work/overrides.json，P1-1）：在 design.json 之上叠加人工改动，
    # 重新提案/重生成 design.json 不会覆盖它；覆盖层内容进 contentHash（gates.content_hash）。
    if work:
        try:
            import overrides as OV
            _entries = OV.load(work=str(work))
            if _entries:
                design = OV.apply_to_design(design, _entries)
                if verbose:
                    print("   人工覆盖层: %d 条（work/overrides.json）" % len(_entries))
        except ImportError:
            pass
        except ValueError as e:
            raise SystemExit("[overrides] %s" % e) from e
    try:
        import designkit as DK
    except ImportError as e:
        raise SystemExit("[design] 缺少 designkit.py（%s）——design.json 需要它解析成计划" % e) from e
    # 骨架版/半成品 designkit 会 import 成功但接口没实现：那种情况必须给一句人话，
    # 不能让 AttributeError 的 traceback 冒充"渲染器坏了"（这种误报踩过多次）。
    missing = [n for n in ("validate_design", "design_to_plan")
               if not callable(getattr(DK, n, None))]
    if missing:
        raise SystemExit("[design] designkit.py 不完整：缺 %s（这个文件还没实现完）"
                         % "、".join(missing))
    bad = DK.validate_design(design)
    if bad:
        raise SystemExit("[设计体检失败] %s\n  - %s"
                         % (design.get("id") or "(无 id)", "\n  - ".join(bad)))
    plan = DK.design_to_plan(design)
    _apply_audio_overrides(script, plan)
    if verbose:
        print("   设计: %s（%s）" % (plan.get("style"), (design.get("pitch") or "")[:60]))
    return plan


def _apply_audio_overrides(script, plan):
    """把 design.audio 里的音量/音效参数填进 script 的 music/sfx **缺省位**。

    为什么需要：design.json 里 audio.music.gain_db / duck_db 与 audio.sfx.enabled /
    density / gain_db 若只被 validate_design 接受、没有任何渲染代码读它，
    用户改了它们，成片一模一样（audit 实测：enabled=false 仍出 8 条音效）。

    优先级（明确且可预期）：**film.json 显式写了的 > design 的值 > 模块内置默认**。
    只填缺省位，绝不覆盖剧本里的显式写法——用户手里的 film.json 永远是最终裁决权。
    """
    ov = plan.get("audio_overrides") if isinstance(plan, dict) else None
    if not isinstance(ov, dict):
        return
    mus_ov = ov.get("music") if isinstance(ov.get("music"), dict) else {}
    sfx_ov = ov.get("sfx") if isinstance(ov.get("sfx"), dict) else {}
    mus = script.get("music")
    if mus_ov:
        if not isinstance(mus, dict):
            mus = {}
            script["music"] = mus
        for k, v in mus_ov.items():
            mus.setdefault(k, v)
    sfx = script.get("sfx")
    if sfx_ov:
        if not isinstance(sfx, dict):
            sfx = {}
            script["sfx"] = sfx
        for k, v in sfx_ov.items():
            sfx.setdefault(k, v)


def resolve_style(script, work=None, verbose=True):
    """解析风格计划并挂到 script["_style"] 上（同一进程内各 stage 共享）。

    优先级：
      1. script["_style"] 已存在（同进程内各 stage 复用）
      2. work/design.json（用户已确认的提案）—— 这是唯一正式主路径
      3. 都没有 -> fail-closed 报错（没有内置风格可回落）

    纯函数 + 落盘 work/style.json（审计用：用户能看到"为什么是这套风格"）。
    """
    if isinstance(script.get("_style"), dict):
        return script["_style"]
    plan = _plan_from_design(script, work, verbose=verbose)
    if plan is not None:
        script["_style"] = plan
        # 主题指纹：scene 分块（_scene_chunk_stamp）与 chunk 计划指纹都读它。
        # 以前全仓只有读取、没有赋值，于是 design.json 改了配色/字幕样式后
        # `--resume` 仍会复用旧段（"本段输入未变"），成片沿用旧主题却退 0。
        _fp_full = (plan.get("fingerprint") or {}).get("full")
        if _fp_full:
            script["_theme_fp"] = str(_fp_full)
        if work and verbose:
            try:
                os.makedirs(work, exist_ok=True)
                with open(os.path.join(work, "style.json"), "w", encoding="utf-8") as fh:
                    json.dump(plan, fh, ensure_ascii=False, indent=1)
            except Exception as e:                          # noqa: BLE001
                print("   [WARN] style.json 落盘失败：%s" % e)
        return plan
    # **没有第三优先级**：回落到"按关键词自动选风格"等于模板库，
    # 那正是本技能不提供的，所以必须明确报错，不静默回落。
    raise SystemExit(
        "[style] 找不到设计（work/design.json）：\n"
        "  本技能不提供任何内置风格，每一版外观都必须现场生成并由人确认。\n"
        "  正确做法：\n"
        "    1) python propose.py --brief \"题材/要求\" --script film.json   # 出 3 个方案\n"
        "    2) python propose.py --confirm --candidate A                   # 冻结设计\n"
        "    3) python render.py --script film.json --stage all             # 出片\n"
        "  （work=%r）" % (work,))


def _theme_for(script, work=None):
    """返回当前片的主题字典；legacy 计划返回 None（现存的兼容分支）。

    work **必须传**：design 路径的身份在 work/design.json 里，不传就直接 SystemExit ——
    但"传错 work"仍然值得防：work 指到别的目录时会读到**另一份** design.json，
    参考帧与成片不同源（实测：--stage qa 单独跑 VMAF 1.07，全部内联跑 97.15）。
    """
    plan = script.get("_style") if isinstance(script.get("_style"), dict) else None
    if plan is not None and plan.get("legacy"):
        return None
    plan = resolve_style(script, work)
    if plan.get("legacy"):
        return None
    # plan["theme"] 是 stylekit 合并过 film.json 的 visual.theme_overrides 之后的最终主题，
    # resolve_style 的对比度体检（theme_lint）用的就是它。这里必须用同一份：否则
    # scenes 画背景吃 overrides、字幕底板/字色仍用基础主题——字幕压在同色背景上会看不清，
    # 而体检还照报通过（"门禁看着干净、其实没在查"）。老 stylekit / 老计划没有 theme
    # 字段时回落到基础主题，行为与本行改动前一致。
    th = plan.get("theme")
    if isinstance(th, dict):
        return th
    # **先看 plan["theme"]**（designkit 生成的计划自带完整 35 字段主题）。
    # 不能按 theme_id 去查表：没有内置主题表，设计路径的 theme_id（如 "a-44957fb5"）
    # 查不到 -> KeyError，整条出片链路会在 layout 阶段崩掉。
    th = plan.get("theme")
    if isinstance(th, dict) and th:
        return th
    # 没有 theme 计划就是"这份 script 没走过 design/propose"。
    # 明确报错并给迁移指引，不静默回落（静默回落 = 用一套不存在的默认外观出片）。
    raise SystemExit(
        "[style] 这份剧本没有可用的主题：\n"
        "  计划里缺 theme 字段，而内置主题表已在本版删除。\n"
        "  正确做法：python propose.py --brief \"题材\" --script film.json   # 出方案\n"
        "            python propose.py --confirm --candidate A               # 冻结 design.json\n"
        "            python render.py --script film.json --stage all\n"
        "  （theme_id=%r）" % (plan.get("theme_id"),))


def _print_style(plan):
    m = plan["music"]
    v = plan["voice"]
    print("   风格: %s（%s）%s" % (plan["style"], plan["style_source"],
                                  "" if plan["legacy"] else " / " + plan["style_name"]))
    print("        理由: %s" % "；".join(plan["style_reason"]))
    print("        主题: %s  版式: %s" % (plan["theme_id"],
                                         ",".join(sorted(set(plan["chapter_layout"].values())))
                                         or plan["layout_default"]))
    # 视觉语言（结构签名）也要能在这里看到 —— 用户判断"这套风格是不是只是换色"
    # 的第一现场就是 --stage style 的打印，藏起来等于让他去读 style.json。
    vl = plan.get("language") if isinstance(plan.get("language"), dict) else None
    if vl:
        mf = vl.get("motif") or {}
        tr = vl.get("transition") or {}
        ty = vl.get("typography") or {}
        bi = vl.get("bias") or {}
        print("        视觉语言: 母题=%s 转场=%s(%.2fs) 字距=%.1f 编号=%s 重心=(%+.0f,%+.0f)"
              % (mf.get("kind"), tr.get("kind"), float(tr.get("dur") or 0.0),
                 float(ty.get("tracking") or 0.0), ty.get("number"),
                 float(bi.get("x") or 0.0), float(bi.get("y") or 0.0)))
    # 不能无条件读 m["style"]：designkit 明确不写这个键（配乐风格表已删），
    # 那样公开命令 `--stage style` 会 100% KeyError: "style"。
    # 按「参数化配乐」的真实身份打印：调式 + BPM + 调性 + mood。
    _music_id = m.get("arranger") or m.get("style") or ("%s %gBPM" % (m.get("scale", "?"), m.get("bpm", 0)))
    print("        配乐: %s  BPM %g（%s）  调性 %s（%s）  mood %s"
          % (_music_id, m["bpm"], m["bpm_source"], m["key"], m["key_source"], m["mood"]))
    _sub = plan.get("subtitle") if isinstance(plan.get("subtitle"), dict) else None
    if _sub:
        _y = _sub.get("y")
        print("        字幕: %s %dpx 对齐=%s 背板α=%d 圆角=%d 最多%d行"
              % ("y=%s" % _y if _y is not None else "底部安全区",
                 int(_sub.get("size") or 46), _sub.get("align") or "center",
                 int(_sub.get("plate_alpha") if _sub.get("plate_alpha") is not None else 170),
                 int(_sub.get("radius") if _sub.get("radius") is not None else 10),
                 int(_sub.get("max_lines") or 2)))
    _cyc = plan.get("layout_cycle") or []
    if len(_cyc) >= 2:
        print("        版式轮换: %s（按章节轮换，防全片一张版式）" % " -> ".join(map(str, _cyc)))
    if v["map"]:
        print("        旁白: %s" % "  ".join("%s=%s" % kv for kv in sorted(v["map"].items())))
    p = plan["pacing"]
    print("        节奏: lead %.2f / tail %.2f / min_dur %.1f / 条目步长 %.2f"
          % (p["lead"], p["tail"], p["min_dur"], p["item_stagger"]))


    return plan


# ---------------------------------------------------------------- TTS
def _voice_arg(script):
    """传给 tts_batch 的全局 voice 参数必须是字符串（schema 允许顶层 voice 为 {default,map} 对象）。

    voicekit 正常时会给出逐句 plan，全局参数只在 legacy/空计划时用；解析失败时若把整个 dict
    传给 TTS，错误会变成晦涩的 "unhashable type: 'dict'"，所以这里先解出字符串或明确报错。
    """
    v = script.get("voice") if isinstance(script, dict) else None
    if isinstance(v, str) and v.strip():
        return v.strip()
    if isinstance(v, dict):
        d = v.get("default")
        if isinstance(d, str) and d.strip():
            return d.strip()
        raise SystemExit("[voice] script.voice 是对象但没有字符串 default，无法传给 TTS：%r"
                         % (v,))
    if v is None:
        return "zh-CN-YunxiNeural"
    raise SystemExit("[voice] script.voice 必须是字符串或 {default,map} 对象：%r" % (v,))


def _voice_plan(script, plan):
    """声线计划（voicekit）。缺 voicekit 时返回 None -> tts_batch 走单声线路径。

    只有**模块缺失/导入失败**才允许回退单声线；voicekit 在场但解析失败（非法声线、坏映射、
    旧结构）是配置错误，必须带可读原因失败关闭——吞掉异常回退后会把 dict 形态的 voice 直接
    传给 edge-tts，错误信息离真正原因很远。
    """
    try:
        import voicekit as VK
    except Exception as e:                                  # noqa: BLE001
        print("   [WARN] 没有 voicekit.py，本次旁白单声线（单声线兼容）：%s" % e)
        return None
    try:
        vp = VK.voice_plan(script, plan)
    except Exception as e:                                  # noqa: BLE001
        raise SystemExit("[voice] 声线计划解析失败：%s（检查 design.audio.voice / lines[].voice；"
                         "参考 references/audio.md）" % e) from e
    return vp


def st_tts(script, work, force=False):
    lines = script["lines"]
    plan = resolve_style(script, work)
    print("== TTS (%d 句)" % len(lines))
    if plan["legacy"]:
        print("   声线: 兼容模式（单一声线 %s）" % _voice_arg(script))
        vp = None
    else:
        vp = _voice_plan(script, plan)
        if vp:
            import voicekit as VK
            print(VK.describe(vp))
            json.dump({"style": plan["style"], "policy": plan["voice"]["policy"], "lines": vp},
                      open(os.path.join(work, "voice_plan.json"), "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
    if force:
        shutil.rmtree(os.path.join(work, "tts"), ignore_errors=True)
    # 可选本地 TTS（P1-5）：film.json 的 tts.local_cmd（命令模板/JSON 数组）写进
    # work/tts_local.json，tts_local 后端懒加载时读取；未配置/未选本地后端时零影响。
    _tts_cfg = script.get("tts") if isinstance(script.get("tts"), dict) else {}
    if _tts_cfg.get("local_cmd"):
        try:
            _loc = {"cmd": _tts_cfg.get("local_cmd")}
            for _k in ("local_engine", "local_timeout"):
                if _tts_cfg.get(_k) is not None:
                    _loc[_k.replace("local_", "")] = _tts_cfg.get(_k)
            with open(os.path.join(work, "tts_local.json"), "w", encoding="utf-8") as _fh:
                json.dump(_loc, _fh, ensure_ascii=False, indent=1)
        except Exception as _e:                              # noqa: BLE001
            print("   [WARN] tts_local.json 写入失败（本地 TTS 配置不生效）：%s" % _e)
    want_words = bool(script.get("words", True))
    done = K.tts_batch(lines, work,
                       voice=_voice_arg(script),
                       rate=script.get("rate", "+0%"),
                       pitch=script.get("pitch", "+0Hz"),
                       workers=int(script.get("tts_workers", 4)),
                       trim=bool(script.get("trim_silence", True)),
                       plan=None if vp is None else
                       [{"voice": r["voice"], "rate": r["rate"], "pitch": r["pitch"],
                         "volume": r.get("volume", "+0%"),
                         "persona": r.get("persona"), "tone": r.get("tone")} for r in vp],
                       trim_db=float(script.get("trim_db", -42.0)),
                       words=want_words,
                       backend=str((script.get("tts") or {}).get("backend") or "edge"),
                       pronunciation=(script.get("tts") or {}).get("pronunciations") or {},
                       backend_module=str((script.get("tts") or {}).get("backend_module") or ""))
    json.dump(done, open(os.path.join(work, "tts.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    total = sum(float(x["dur"]) for x in done)
    print("   语音总时长 %.2fs / %d 句" % (total, len(done)))
    _write_words(work, done, want_words)
    return done


def _write_words(work, done, want_words):
    """把逐句词级时间戳汇总成 work/words.json。

    结构：{schema, enabled, lines:{<id>:{dur, n, covered, tail, mono, words:[...]}}, stats}
    门禁与字幕都从这里读，不再各自去翻 *.mp3.json（单一事实来源）。
    """
    if not want_words:
        print("   词级时间戳: 未启用（film.json 里 words=false）")
        return None
    lines = {}
    n_words = 0
    n_bad = []
    for row in done or []:
        ws = row.get("words") or []
        summ = K.words_summary(ws, row.get("dur"))
        lines[str(row["id"])] = dict(dur=round(float(row.get("dur") or 0.0), 4),
                                     words=ws, **{k: v for k, v in summ.items() if k != "n"},
                                     n=summ["n"])
        n_words += len(ws)
        if not ws:
            n_bad.append(row["id"])
    payload = dict(schema=1, enabled=True, lines=lines,
                   stats=dict(lines=len(lines), words=n_words, empty=n_bad))
    p = os.path.join(work, "words.json")
    json.dump(payload, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if n_bad:
        print("   [WARN] %d 句拿不到词级事件（%s）；这些句的词级门禁会记 skipped"
              % (len(n_bad), "、".join(n_bad[:6])))
    else:
        print("   词级时间戳: %d 句 / %d 词 -> %s" % (len(lines), n_words, p))
    return payload


# ---------------------------------------------------------------- 排版
# 只影响画面、不影响语音的 line 字段。改这些时 layout 可以直接把它们从剧本合进
# tts.json 的 line 快照（不需要重合成语音，也就不该逼用户重跑 --stage tts）。
# 与 references/change-impact.md 的「画面字段」一节同口径；新增字段请同步两处。
VISUAL_LINE_FIELDS = ("type", "items", "stats", "steps", "series", "sides",
                      "big", "kicker", "sub", "chapter", "quote", "by", "subtitle")
# 影响「语音/语气/配乐」的 line 字段：改这些就必须重跑 tts，否则声音与画面对不上。
# kind 决定声线计划与配乐能量；text 决定念什么。两个都不能靠合并自愈。
AUDIO_LINE_FIELDS = ("text", "kind")


def _merge_visual_lines(script, lines):
    """把剧本里当前的「画面字段」合并进 tts.json 的 line 快照，返回 (lines, changed_ids)。

    为什么合并而不是直接失败：tts.json 存的只是**整条 line dict** 的快照（它需要带上
    这些字段是因为 timeline 由它排轴）。画面字段对音频没有任何影响，从剧本覆盖过去
    就是**正确答案**，不存在"部分修复"的残留——所以这里合并，不逼用户重跑 tts
    （否则改一个字幕文案也要重合成语音，与 change-impact.md 承诺的「TTS 可复用」矛盾）。

    真正需要失败的是**影响声音**的漂移：行集合变了（增减句）、text 变了、kind 变了。
    这些合并不了（音频已经按旧的念出来了），只能用 SystemExit 说清楚要重跑 tts。
    """
    want = {}
    for ln in (script or {}).get("lines") or []:
        lid = str((ln or {}).get("id") or "")
        if lid:
            want[lid] = ln
    changed = []
    merged = []
    for ln in lines or []:
        cur = dict(ln or {})
        lid = str(cur.get("id") or "")
        src = want.get(lid)
        if src is not None:
            for k in VISUAL_LINE_FIELDS:
                if k in src:
                    if cur.get(k) != src[k]:
                        cur[k] = src[k]
                        if lid not in changed:
                            changed.append(lid)
                elif k in cur and k not in src:
                    # 剧本里删掉了这个可选字段（例如把 steps 换成 items）：快照里也要删，
                    # 否则 timeline 会带着上一版的废旧字段，版式选型跟着错。
                    cur.pop(k, None)
                    if lid not in changed:
                        changed.append(lid)
        merged.append(cur)
    return merged, changed


def _audio_drift(script, lines):
    """剧本与 tts.json 的**影响声音**的差异：返回 (缺失 id, 多余 id, 内容变了的 id)。

    这三类都不能靠合并自愈（音频已经按旧内容合成完了），必须让用户重跑 --stage tts。
    """
    want, got = {}, {}
    for ln in (script or {}).get("lines") or []:
        lid = str((ln or {}).get("id") or "")
        if lid:
            want[lid] = ln
    for ln in lines or []:
        lid = str((ln or {}).get("id") or "")
        if lid:
            got[lid] = ln
    missing = [lid for lid in want if lid not in got]
    extra = [lid for lid in got if lid not in want]
    changed = [lid for lid, ln in want.items()
               if lid in got and any((got[lid] or {}).get(k) != ln.get(k)
                                     for k in AUDIO_LINE_FIELDS)]
    return missing, extra, changed


def st_layout(script, work, lines=None):
    from_tts = lines is None
    lines = lines or json.load(open(os.path.join(work, "tts.json"), encoding="utf-8"))
    # tts.json 是「上一次 tts 时的整条 line 快照」。两类漂移分开处理：
    #   ① 影响声音的（增减句 / text / kind）→ 合并不了，直接失败并给重跑命令；
    #   ② 只影响画面的（type/items/stats/steps/sub/chapter…）→ 从剧本合并进来。
    # ② 如果不处理，就会「退出码 0、stills 照出，但画的是上一版」——最坏的一类失败；
    # 但也**不该**为它逼用户重跑 tts（画面字段对音频毫无影响）。
    if from_tts:
        missing, extra, audio_bad = _audio_drift(script, lines)
        if missing or extra or audio_bad:
            bits = []
            if missing:
                bits.append("剧本有、tts.json 没有：%s" % "、".join(missing[:6]))
            if extra:
                bits.append("tts.json 有、剧本没有（已删句）：%s" % "、".join(extra[:6]))
            if audio_bad:
                bits.append("text/kind 改了：%s" % "、".join(audio_bad[:6]))
            raise SystemExit(
                "[layout] 这些改动**影响声音**，work/tts.json 是旧的，画面对不上旁白：\n"
                "   %s\n"
                "   修法：重跑 --stage tts（没改的句子命中缓存，只补改动的）：\n"
                "     python render.py --script film.json --work work --stage tts\n"
                "   然后照常 --stage layout …。用 --stage all 不会遇到这个问题。"
                % "\n   ".join(bits))
        lines, merged = _merge_visual_lines(script, lines)
        if merged:
            print("   [note] 剧本的画面字段已合并进时间轴（不必重跑 tts）：%s"
                  % "、".join(merged[:8]))
    plan = resolve_style(script, work)
    print("== Layout")
    pace = plan["pacing"]
    # 逐句 lead/tail：voicekit 的 voice_plan 已经算好每句的停顿，这里只负责喂给时间轴。
    # legacy 计划没有 voice_plan.json，lead_map/tail_map 都是 None -> 全局常数。
    vp = None
    vp_path = os.path.join(work, "voice_plan.json")
    if not plan["legacy"] and os.path.exists(vp_path):
        try:
            vp = json.load(open(vp_path, encoding="utf-8"))["lines"]
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] voice_plan.json 读不了，逐句停顿退回全局值：%s" % e)
    lead_map = {r["id"]: float(r["lead"]) for r in vp} if vp else None
    tail_map = {r["id"]: float(r["tail"]) for r in vp} if vp else None
    if vp and script.get("tail_map"):
        tail_extra = script["tail_map"]
        for lid, v in tail_extra.items():
            if lid in tail_map:
                tail_map[lid] = float(v)
    vp = K.video_plan(script)          # 画幅/帧率：非法配置在这里就报错，不拖到渲帧
    tl = K.build_timeline(lines,
                          lead=script.get("lead", pace["lead"]),
                          tail=script.get("tail", pace["tail"]),
                          min_dur=script.get("min_dur", pace["min_dur"]),
                          tail_map=tail_map or script.get("tail_map"),
                          lead_map=lead_map,
                          hold=script.get("hold", pace["hold"]),
                          max_dur=script.get("max_dur"),
                          fps=vp["fps"])
    tl["video"] = vp
    print("   画幅: %d×%d @ %d fps（内部构图 %d×%d%s）"
          % (vp["out_w"], vp["out_h"], vp["fps"], vp["w"], vp["h"],
             "，编码时 lanczos 缩放" if vp["scale"] else ""))
    tl["title"] = script["title"]
    # timeline.voice 只是展示/记录字段；真实声线由 voicekit 的声线计划决定。
    # 以前直接取 script.get("voice", "zh-CN-YunxiNeural")，series-film.json 不写 voice 时
    # 顶层就落成默认 Yunxi，与 design/tts 实际用的声线不一致（独立评审 2026-12-28 指出）。
    _pv = plan.get("voice") if isinstance(plan.get("voice"), dict) else {}
    tl["voice"] = str(_pv.get("default") or script.get("voice") or _voice_arg(script))
    # 词级时间戳（句子时长仍是权威；词只用于字幕断行/锚点/门禁）
    tl["words"] = bool(script.get("words", True))
    wp = os.path.join(work, "words.json")
    if tl["words"] and os.path.exists(wp):
        try:
            wj = json.load(open(wp, encoding="utf-8"))
            tl["word_stats"] = wj.get("stats")
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] words.json 读不了，词级能力本次不可用：%s" % e)
            tl["words"] = False
    tl["crf"] = script.get("crf", 18)
    tl["preset"] = script.get("preset", "medium")
    tl["style"] = {"style": plan["style"], "theme_id": plan["theme_id"],
                   "legacy": plan["legacy"],
                   "chapter_layout": plan["chapter_layout"],
                   "item_stagger": pace["item_stagger"]}
    # ---- 场景语法：内容 -> 构图选型（落 timeline.scenes[] 与 work/storyboard.json） ----
    # legacy 不注入：兼容绘制器只读 kind，注入新字段等于给基线加噪声。
    if not plan["legacy"]:
        try:
            import grammar as G
        except Exception as e:                              # noqa: BLE001
            G = None
            print("   [WARN] 没有 grammar.py，本次全部按 kind 走兼容构图：%s" % e)
        if G is not None:
            sb = G.plan_scenes(tl["scenes"], script, plan)
            try:
                json.dump(sb, open(os.path.join(work, "storyboard.json"), "w", encoding="utf-8"),
                          ensure_ascii=False, indent=1)
            except Exception as e:                          # noqa: BLE001
                print("   [WARN] storyboard.json 落盘失败：%s" % e)
            print("   分镜: %s" % G.describe(sb))
            for r in sb["scenes"]:
                print("     %-6s %-8s -> %-9s v%d d%d  %s"
                      % (r["id"], r["kind"], r["type"], r["variant"], r["decor"],
                         "；".join(r["reason"][:2]) or "-"))
            tl["storyboard"] = {"type_counts": sb["type_counts"]}
    # ---- 竖屏逐类停留：必须在 plan_scenes 之后（要读 scene_type）、落盘之前 ----
    tl = _apply_type_hold(tl, script, plan)
    # ---- 每镜固定验收帧：时间轴定稿的**最后一刻**算，写进 timeline.review ----
    # 为什么放在这里（hold 之后）：段长被逐类停留改过，帧号必须按最终时长算；
    # 放前面会让 chart 段这类被加过停留的段抽出"已经把话说完了"的尾部帧。
    # 为什么写进 timeline 而不是另立文件：评审包、回归、人工复核要读的是**同一份**
    # 帧号，"这次抽哪帧"不能有第二个来源。
    try:
        import reviewkit as RK
        tl["review"] = RK.review_marks(tl)
        print("   验收帧: 每段 enter/settle 共 %d 张（timeline.review）"
              % tl["review"]["expect_frames"])
    except Exception as e:                              # noqa: BLE001
        print("   [WARN] 验收帧没算出来（阶段仍继续，--stage review 会因此报错）：%s" % e)
    json.dump(tl, open(os.path.join(work, "timeline.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    _max_hold = script.get("sub_max_hold")
    # 外挂字幕与烧录字幕必须同一窗口：render 的烧录分支读 script["sub_max_hold"]，
    # 以前写 srt/ass 没传 max_hold，成片字幕被钳短、外挂字幕却仍显示到句尾。
    n_srt = K.write_srt(tl["scenes"], os.path.join(work, "sub.srt"), max_hold=_max_hold)
    _lint_srt(work, tl)
    # 同上：设计计划自带 theme，不能假定 theme_id 一定在内置表里（见 _theme_for 的注释）
    # 没有内置主题表：theme 必须由计划自带（design 路径一定有）
    theme = (plan.get("theme") if not plan["legacy"] else None)
    n_ass = K.write_ass(tl["scenes"], os.path.join(work, "sub.ass"), max_hold=_max_hold, theme=theme)
    print("   总时长 %.2fs / %d 帧 / %d 段 / srt %d 条 / ass %d 条"
          % (tl["total"], tl["frames"], len(tl["scenes"]), n_srt, n_ass))
    # 安全区自查：字幕一旦越界，mux 前就能发现
    # 按**本片设计**的字幕参数量（draw_subtitle 用同一套）：只按模块默认 46px/2 行量，
    # 设计放大字号或把 max_lines 提到 3 时越界会被漏掉。
    safe_errs = K.qa_text_safe(tl["scenes"], **K.subtitle_kwargs(plan))
    if safe_errs:
        print("   [WARN] 字幕安全区:", safe_errs[:3])
    # 字形自查：缺字符会被画成方块
    glyph_errs = K.check_glyphs(script["lines"] + tl["scenes"])
    if glyph_errs:
        print("   [WARN] 缺字形（会显示为方块）:")
        for lid, fld, chars in glyph_errs[:8]:
            print("     %-6s %-7s %r" % (lid, fld, chars))
    for s in tl["scenes"]:
        print("   %-8s %7.2f-%7.2f  %s" % (s["id"], s["start"], s["end"], s["text"][:40]))
    # ---- 目标时长对账 ----
    # brief 里写的「2 分钟 / 60 秒」只影响 design.structure.segments 与 target_sec，
    # 而成片时长由 TTS 实测决定 —— 用户以为"我要求了时长"，实际拿到 23s。
    # 不改时长（截断旁白或拉长留白都是坏做法），但**必须当场说出来差多少**，
    # 并给出可执行的做法（加台词 / 调 hold / 减台词）。
    target = (plan or {}).get("target_sec")
    if target:
        try:
            target = float(target)
        except (TypeError, ValueError):
            target = None
    # 语义分两档（见 design.structure.target_mode）：
    #   exact    = 精确目标，双向都告警（用户写「2 分钟」的常规理解）；
    #   at_least = 下限，只有**不足**才告警——超出去是好事，不该报红。
    # 两档都不截断旁白：成片长度永远由 TTS 实测决定。
    mode = str((plan or {}).get("target_mode") or "exact")
    if target and target > 0:
        diff = float(tl["total"]) - target
        pct = diff / target * 100.0
        label = "下限" if mode == "at_least" else "目标"
        print("   %s时长 %.1fs / 实际 %.2fs（%+.1fs，%+.0f%%）"
              % (label, target, tl["total"], diff, pct))
        warn = (pct < -15.0) if mode == "at_least" else (abs(pct) > 15.0)
        if warn:
            head = ("没有达到下限（差 %.1fs）：成片时长由**实测旁白**决定，" % (-diff)
                    if mode == "at_least" else
                    "与目标时长差超过 15%：成片时长由**实测旁白**决定，不收口就要改文案。")
            print("   [WARN] " + head
                  + "\n          想变长：加台词或调大 film.json 的 hold / lead / tail；"
                  + "\n          想变短：删减台词（hold 只会加留白，不会缩短旁白）。")
    return tl


# ---------------------------------------------------------------- 竖屏逐类停留
# 为什么按构图类型再分配停留：chart 段要看清 6 根条与标签，hero 段只要认出标题，
# 统一 pace 只能兼顾平均，结果必然是"数据段没看清、金句段干等"。
# 只作用于竖屏：横屏恒不加（既有横屏片的时长与 golden_frames 都不许变）。
_PORTRAIT_TYPE_HOLD = {
    "chart": 0.45, "list": 0.30, "compare": 0.40, "process": 0.40,
    "stat": 0.25, "chapter": 0.15, "outro": 0.15,
    "hero": 0.0, "statement": 0.0, "quote": 0.0,
}


def _shift_scene(scene, delta):
    """把一个 scene 上所有**绝对时间**字段整体平移 delta（秒）。"""
    if not delta:
        return
    for key in ("start", "end", "voice_start", "voice_end"):
        v = scene.get(key)
        if v is not None:
            scene[key] = round(float(v) + delta, 4)
    was = scene.get("words_abs")
    if isinstance(was, list) and was:
        out = []
        for w in was:
            if not isinstance(w, dict):
                out.append(w)
                continue
            nw = dict(w)
            for key in ("start", "end"):
                if nw.get(key) is not None:
                    nw[key] = round(float(nw[key]) + delta, 4)
            out.append(nw)
        scene["words_abs"] = out


def _apply_type_hold(tl, script, plan):
    """竖屏：按 scene_type 追加段尾停留，并把后续段整体后移。横屏原样返回。

    为什么不是"给每段单独改 end 就完事"：段是首尾相接的时间轴，第 i 段变长后，
    第 i+1 段起的**所有**绝对时间（start/end/voice_start/voice_end/words_abs）
    都得跟着后移，否则段会互相重叠、旁白与画面直接错位。
    同时更新 total / frames —— 它们是 mux 与 QA 的时长基准。

    film.json 显式写了 hold 时**不加码**：用户定的停留就是他的意思，不该被悄悄改大。
    """
    from layoutkit import W as _W, H as _H        # noqa: PLC0415 —— 只读画布判断
    if int(_H) <= int(_W):
        return tl                                  # 横屏：零改动
    # 用户显式写的 hold 与逐类停留**叠加**：两者解决的不是同一件事——
    # hold 是「所有段都多停一会」，逐类停留是「数据与对照多停、金句不用」。
    # 叠加后总增量有上限（_MAX_TYPE_HOLD_EXTRA），避免把片子拖成等得着急。
    _ = script.get("hold")          # 记一笔：这里只是不再因它早退
    scenes = tl.get("scenes") or []
    if not scenes:
        return tl
    # 先按原始时长决定每段的逐类停留（必要时整体按比例缩到上限），再**单趟**统一平移
    # 所有绝对时间（start/end/voice_start/voice_end/words_abs）。上限：逐类停留总共不超过
    # 片长的 6%（也至少 3 秒），防止长片被拖成慢节奏。
    # 以前先平移完整 hold、再单独重排 start/end，没同步 voice_*/words_abs：竖屏 10 段
    # chart 触发上限时，后面几段的旁白/字幕会早于场景起点、最后两段 voice_end 越出场景。
    raw_holds = {}
    total_extra = 0.0
    for s in scenes:
        stype = str(s.get("scene_type") or "")
        extra = float(_PORTRAIT_TYPE_HOLD.get(stype) or 0.0)
        if extra > 0:
            raw_holds[s["id"]] = (stype, extra)
            total_extra += extra
    if not raw_holds:
        return tl
    _k = 1.0
    _base = float(tl.get("total") or 0.0)
    if _base > 0:
        _cap = max(3.0, _base * 0.06)
        if total_extra > _cap:
            _k = _cap / total_extra
    shift = 0.0
    applied = {}
    for s in scenes:
        # 本轮已经累计的停留必须平移**每一段**（不只是后面也有 hold 的段）：
        # 以前 _shift_scene 写在 `if s["id"] in raw_holds` 里，chart 之后紧跟的
        # hero/statement/quote 不进 raw_holds -> 它的 start/end 不动，与前一段
        # 延长后的 end 重叠；再后面那一段又只补上它自己的 hold，偏移越滚越少。
        if shift:
            _shift_scene(s, shift)
        if s["id"] in raw_holds:
            stype, extra = raw_holds[s["id"]]
            # 与旧实现同序的舍入：先 round(extra*_k, 3) 得 hold_type，再累计。
            h = round(extra * _k, 3) if _k < 1.0 else extra
            s["end"] = round(float(s["end"]) + h, 4)
            s["hold_type"] = round(h, 3)
            applied[s["id"]] = (stype, round(h, 3))
            shift += h
    tl["total"] = round(float(scenes[-1]["end"]), 4)
    fps = int(tl.get("fps") or 30)
    tl["frames"] = int(round(tl["total"] * fps))
    tl["type_hold"] = {"applied": len(applied), "extra_s": round(shift, 2),
                       "by_id": {k: v[1] for k, v in applied.items()}}
    print("   竖屏逐类停留: %d 段 +%.2fs（%s）"
          % (len(applied), shift,
             "/".join(sorted({v[0] for v in applied.values()}))))
    return tl


# ---------------------------------------------------------------- 节拍网格
def _music_path(script, work):
    """卡点分析对象：优先 film.json 指定的外部 BGM，其次 score 现场合成的 work/music.wav。

    为什么允许后者：本技能的配乐是参数化现场编排的，很多片子根本没有"源文件"——
    它由 --stage score 生成。只认 audio.music.file 会让卡点功能对自家配乐完全失效。
    """
    # music.mode=file 时以 music.file（film.json 顶层或 design 冻结进 script.music）为准；
    # 与 filmkit.music_plan 同源解析，避免音频阶段读的是外部文件、卡点阶段却去读 work/music.wav。
    external = K.music_file_path(script, work)
    if external:
        return external
    audio = script.get("audio") or {}
    music = audio.get("music") or {}
    cand = [music.get("file"), music.get("path"), audio.get("file"),
            os.path.join(work, "music.wav")]
    for c in cand:
        if c and os.path.exists(str(c)):
            return str(c)
    return ""


def _file_fp(path):
    """文件内容指纹（sha1 前 16 位）；缺文件返回 ""，不抛异常。

    用在「这份分析结果还配不配当前输入」的判定上（节拍网格 vs music.wav）。
    """
    if not path or not os.path.exists(str(path)):
        return ""
    try:
        h = hashlib.sha1()
        with open(str(path), "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def _beat_payload(script, work, *, verbose=True):
    """读/算 beat_data：有 work/beat_data.json 就读它，没有就用音乐现算并写盘。

    单真源：cues 与 beats stage 都走这里，所以"什么算节拍网格"只有一处定义。
    算不出来返回 ok=false 的占位（不抛异常），让下游报错说人话。

    网格必须**绑定它来自哪一份音乐**（musicFp）：换 BGM 而没重跑 beats 时，旧网格会让
    G14 拿上一首曲子的拍点去判这一版成片 —— 那种 pass 毫无意义（v3.0.0 就把它列在
    "已知未修"里；v3.1.0 补上）。旧文件没有该字段：只要当前有音乐就重算一次。
    """
    import beatgrid as BG
    out = os.path.join(work, "beat_data.json")
    music_path = _music_path(script, work)
    music_fp = _file_fp(music_path)
    if os.path.exists(out):
        try:
            with open(out, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and "beats" in data:
                if not music_fp or data.get("musicFp") == music_fp:
                    return data
                if verbose:
                    print("   [note] music.wav 换了（网格指纹对不上），重算节拍网格")
        except Exception:                                       # noqa: BLE001
            pass
    music = (script.get("audio") or {}).get("music") or {}
    fps = int(script.get("fps") or 30)
    path = music_path
    if not path:
        return dict(version=1, source="", sr=0, fps=fps, bpm=0.0, t0=0.0, T=0.0,
                    residualMs=0.0, confidence=0.0, beats=[], bars=[], hits=[],
                    rms=[], sections=[], ok=False,
                    why="没有音乐文件（audio.music.file 与 work/music.wav 都不存在）")
    hint = music.get("bpm")
    try:
        hint = float(hint) if hint else None
    except (TypeError, ValueError):
        hint = None
    data = BG.analyze_file(path, fps=fps, bpm_hint=hint)
    # 把来源指纹写进网格：G14 与下次读取都靠它判断「这份网格还配不配这首歌」。
    if isinstance(data, dict):
        data["musicFp"] = music_fp
        data["musicPath"] = os.path.basename(str(path or ""))
    try:
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
    except OSError:
        pass
    if verbose and not data.get("ok"):
        print("   [WARN] 没测出节拍：%s" % data.get("why"))
    return data


def st_beats(script, work):
    """音乐 -> work/beat_data.json（BPM / 网格 / 命中 / 能量段落）。

    只有卡点片需要它。没有音乐文件时**不报错**：写一份 ok=false 的占位，
    下游 beat:/bar: 锚点会因此报"先跑 --stage beats"，而不是静默错位。
    """
    print("== Beats")
    data = _beat_payload(script, work)
    if data.get("ok"):
        beat0 = (data.get("beats") or [0])[0]
        print("   %s BPM（T=%.4fs，首拍 %.3fs，残差 %.1fms，置信 %.2f，%d 拍 / %d 小节）"
              % (data["bpm"], data["T"], beat0, data["residualMs"],
                 data["confidence"], len(data["beats"]), len(data["bars"])))
        if data["residualMs"] > 15.0:
            print("   [WARN] 网格残差 %.1fms 偏大（>15ms）：可能不是等距节拍音乐，卡点会偏"
                  % data["residualMs"])
    return data


# ---------------------------------------------------------------- 提示点
def st_cues(script, work, tl, engine="pil", deterministic=False):
    """画面提示点 -> work/cues.json。

    三个来源按顺序合并（后写的覆盖同类型同时间的项不做去重，音效叠加是合理行为）：
      1. film.json 的 sfx.cues（与引擎无关，手写最直观）
      2. scenes.py 的可选钩子 cues(tl, script)（代码里登记：画面算到哪就响到哪）
      3. web 引擎：页面的 window.getCues()（提示点跟着动画代码走，改动画不用改 JSON）
    """
    print("== Cues")
    # 节拍网格（可选）：只有卡点片才需要。走 _beat_payload 而不是直接读文件：
    # --stage all 里 cues 排在 score 之前，那时 music.wav 还没生成；让 cues 自己触发
    # 一次分析，卡点片才能一条命令跑完。写不出网格就传 None，用 beat:/bar: 锚点的
    # 人会收到明确报错，而不是音效齐刷刷落在 0 秒。
    beat_data = _beat_payload(script, work, verbose=False)
    if beat_data.get("ok"):
        print("   节拍网格: %s BPM（%d 拍，首拍 %.2fs，残差 %.1fms）"
              % (beat_data.get("bpm"), len(beat_data.get("beats") or []),
                 float((beat_data.get("beats") or [0])[0]),
                 float(beat_data.get("residualMs") or 0)))
    else:
        beat_data = None
    bus = K.CueBus(tl["scenes"], tl["total"], beat_data=beat_data)
    # enabled=false 必须关掉全部提示点来源（film.json / scenes.py cues() / 页面导出），
    # 否则关开关只挡住 film.json 的 cues，钩子和旧 sfx.wav 仍会出声。
    if not isinstance(script.get("_style"), dict):
        resolve_style(script, work, verbose=False)
    sfx_cfg = script.get("sfx") or {}
    sfx_enabled = sfx_cfg.get("enabled", True) is not False
    skipped = []

    def _extend_safe(items, src):
        """逐条登记；某条写错了（场景 id 不存在）只跳过它并记下来，不炸掉整个 stage。

        全部跳过时报错——"提示点一个都没落上"和"少了两个提示点"是两回事，
        前者说明剧本/分段对不上，不能静默出无声片。
        """
        n = 0
        for it in items or []:
            try:
                bus.extend([it])
                n += 1
            except Exception as e:                          # noqa: BLE001
                skipped.append((src, it, str(e)))
        return n

    n_json = 0
    if sfx_cfg.get("enabled", True):
        n_json = _extend_safe(sfx_cfg.get("cues"), "film.json")

    # scenes.py 里的 cues() 钩子：允许直接返回 [{at,type,...}] 或调用 bus.add(...)
    n_hook = 0
    mod = None
    # scenes.py 的 cues() 常要读主题/视觉语言（assets 版就调 resolve_script_style）。
    # 单跑 `--stage cues` 时前面没有 stage 把 script["_style"] 挂好，钩子就会去解析"设计"
    # 并直接 raise —— 公开命令 100% 崩，报错还指向"先去提案"（其实设计已确认）。
    # 所以在调用钩子前解析一次（幂等，已挂 _style 时直接复用）。
    if script.get("_scenes") and os.path.exists(script["_scenes"]) and not isinstance(script.get("_style"), dict):
        try:
            script["_style"] = resolve_style(script, work)
        except SystemExit:
            pass                      # 没设计：cues 阶段不因它失败，钩子里真需要会自己报错
    if script.get("_scenes") and os.path.exists(script["_scenes"]):
        try:
            mod = load_module(script["_scenes"])
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] 加载 scenes.py 失败，跳过 cues 钩子:", e)
            mod = None
    if mod is not None and hasattr(mod, "cues"):
        try:
            got = mod.cues(tl, script) or []
        except Exception as e:                              # noqa: BLE001
            raise SystemExit("scenes.py 的 cues() 钩子报错：%s" % e) from e
        n_hook = _extend_safe(got, "scenes.py")
        # web 引擎下要提醒"两套时间基准混用"。
        # scenes.py 的 cues() 是按 **PIL 时间轴**（timeline.json 的段落与 visual_at）算的，
        # 页面动画则按 **页面自己的时间轴**（window.DURATION）。两者合并进同一份 cues.json 后：
        #   - 音效会按 PIL 时间响（页面画面此刻可能正在另一幕）；
        #   - 音画同步门禁能把这种配对识别为"跨基准"并跳过（qa_frames 的 src 过滤），不报假 FAIL，
        #     但**声音与画面对不上的事实仍然存在**。
        # 不静默：说清现象与两条改法，让用户自己选路线。
        if engine == "web" and n_hook:
            print("   [WARN] web 引擎下仍合并了 scenes.py 的 %d 条 cue —— 它们按 PIL 时间轴生成，"
                  "页面动画按页面时间轴播放，两者基准不同：音效可能响在错误的幕上。" % n_hook)
            print("          两种改法：① 走 PIL 路线（--engine pil）用 scenes.py 这套 cue；"
                  "② 走 web 路线就把 cue 写进页面（window.getCues()）或 film.json 的 sfx.cues，"
                  "并删除 scenes.py 的 cues() 钩子。")

    # web 引擎：从页面导出（需要浏览器）
    n_web = 0
    events = []
    if engine == "web":
        from_web = _st_cues_web(script, work, deterministic=deterministic)
        for it in from_web.get("cues") or []:
            row = dict(it)
            row["src"] = "web"
            bus.items.append(row)
            n_web += 1
        events = from_web.get("events") or []
        print("   页面导出 %d 个提示点 / %d 个视觉事件" % (n_web, len(events)))

    if not sfx_enabled:
        print("   音效已关闭（sfx.enabled=false）：跳过 film.json / scenes.py / 页面导出的全部提示点")
        payload = bus.write(os.path.join(work, "cues.json"), duration=tl["total"], events=events)
        return payload

    if skipped:
        print("   [WARN] %d 条提示点被跳过（场景 id 对不上，通常是改了剧本没同步 film.json）：" % len(skipped))
        for src, it, err in skipped[:6]:
            print("     %-10s %s  ->  %s" % (src, it, err.split("（")[0][:90]))
        if not bus.items and (sfx_cfg.get("cues") or n_hook):
            raise SystemExit("[cues] 所有提示点都落位失败：上面的 id 一个都没在 timeline 里。"
                             "先跑 --stage layout，再核对 film.json 的 sfx.cues 用的是当前场景 id。")

    payload = bus.write(os.path.join(work, "cues.json"), duration=tl["total"], events=events)
    print("   cues.json: %d 条（film.json %d / scenes.py %d / 页面 %d）"
          % (len(payload["cues"]), n_json, n_hook, n_web))
    kinds = {}
    for c in payload["cues"]:
        kinds[c["type"]] = kinds.get(c["type"], 0) + 1
    if kinds:
        print("   类型:", ", ".join("%s×%d" % (k, v) for k, v in sorted(kinds.items())))
    return payload


def _st_cues_web(script, work, deterministic=False):
    """调用 webengine.export_cues 导出页面提示点（engine=web 时）。"""
    we = _opt_module("webengine", "浏览器逐帧渲染需要 webengine.py；只用 PIL 路线可以不改 engine")
    entry = _web_entry(script)
    tl = {}
    try:
        tp = os.path.join(str(work), "timeline.json")
        if os.path.exists(tp):
            tl = json.load(open(tp, encoding="utf-8"))
    except Exception:                                       # noqa: BLE001
        tl = {}
    style = _web_style_payload(we, script, tl, work)
    vp = (tl.get("video") or {})
    # export_cues 也要跟着确定性开关走：cues 是从**同一份页面**导出的，
    # 非确定性光栅下拉出的时间点可能与帧渲染不一致（尤其着色器/粒子页面）。
    data = we.export_cues(entry, style=style, deterministic=deterministic,
                          width=int(vp.get("out_w") or K.W),
                          height=int(vp.get("out_h") or K.H),
                          fps=int(tl.get("fps") or K.FPS))
    return data or {}


# ---------------------------------------------------------------- 配乐 / 音效
def _score_with_musicgen(script, work, tl, plan_s, mus):
    """用参数化编排器出成片配乐（与 previewkit 的样音同一个引擎、同一组参数）。

    为什么必须走参数化编排：本技能不提供风格表/模板，配乐必须由设计里的参数现场生成。
    musicgen 的六个参数（progressions / motif / drums / voices / mood / sections）
    全部参与事件展开，实测参数相关性 seed 0.16 / mood 0.32 / voices 0.22，无一是死旋钮。
    """
    print("== Score（musicgen 参数化编排）")
    mg = _try_module("musicgen")
    mp = plan_s["music"]
    sections = mus.get("sections")
    if sections:
        fixed = []
        for s in sections:
            s2 = dict(s)
            if "at" in s2:
                s2["start"] = K.cue_time(s2.pop("at"), tl["scenes"])
            fixed.append(s2)
        sections = fixed
    kwargs = dict(
        bpm=float(mp["bpm"]),
        key=str(mp["key"] or "Dm"),
        scale=str(mp.get("scale") or "minor"),
        mood=str(mp.get("mood") or "steady"),
        # seed_effective 是"内容指纹掺进去之后"的 32 位大数；musicgen 内部按
        # sha1(seed) 派生，直接给大整数没问题，但统一夹到 2^31-1 内可以保证
        # 取模口径固定（既有 work/ 目录里的 score.json 能对上）。
        seed=int(mp.get("seed_effective") or mp.get("seed") or 0) % (2 ** 31 - 1),
        sections=sections,
    )
    # 设计里显式给出的编排参数原样透传（progressions/motif/drums/voices/energy_curve）。
    # 只在键存在时传：musicgen 对 None 与缺省的处理不同（缺省=自己按 seed 派生）。
    for key in ("progressions", "motif", "drums", "voices", "energy_curve"):
        if mp.get(key) is not None:
            kwargs[key] = mp[key]
    t0 = time.time()
    try:
        samples, report = mg.render(float(tl["total"]), **kwargs)
    except Exception as e:                                  # noqa: BLE001
        raise SystemExit(
            "[score] musicgen.render() 失败：%s\n"
            "  参数：bpm=%s key=%s scale=%s mood=%s seed=%s\n"
            "  这是配乐生成的真错误（不是签名不兼容）——先把参数改对，别改成静默跳过。"
            % (e, kwargs.get("bpm"), kwargs.get("key"), kwargs.get("scale"),
               kwargs.get("mood"), kwargs.get("seed"))) from e
    out = os.path.join(work, "music.wav")
    mg.save(out, samples)
    if report:
        json.dump(report, open(os.path.join(work, "score.json"), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
    print("   musicgen: %s %s / %s BPM / %s / mood %s / seed %s"
          % (report.get("key_name") or report.get("key"), report.get("scale"),
             report.get("bpm"), "", report.get("mood"), report.get("seed")))
    samples_read, _sr = K.wav_read(out)
    print("   music.wav %.2fs  峰值 %.3f  %.1fs" % (
        K.wav_dur(out), float(np.max(np.abs(samples_read))), time.time() - t0))
    return out


def st_score(script, work, tl):
    """参数化配乐 -> work/music.wav（musicgen 现场编排，没有模板可回退）。

    配乐来源由 K.music_plan 统一判定（与 st_audio 共用同一份语义）：
      - mode=off/none 或 enabled=false：不出配乐，也不删已存在的 music.wav
        （删文件会误删"外部提供的配乐"，而 off 的语义只是"本片不要配乐"）；
      - mode=bed：走和弦床，不生成 musicgen 产物；
      - mode=file：外部 work/music.wav，原样交给 audio 阶段；
      - 缺省：有 bpm 就生成，没有 bpm 沿用已有 music.wav / 和弦床。

    需要真的生成配乐时，**只有 musicgen 一条路**：legacy 计划或 musicgen.py 缺失都会
    明确报错并给迁移指引，不用 scorekit 的配乐模板兜底（零模板）。
    """
    print("== Score")
    # 先解析设计：music_plan 要读 script["_style"] 里由 design 落下来的
    # audio.music.* 覆盖（bpm/mode/gain_db）。以前这里先算 music_plan、后 resolve_style，
    # 于是单跑 --stage score 时设计里的 bpm / mode=off 全部不生效（--stage all 反而对）。
    plan_s_pre = resolve_style(script, work)
    mus = script.get("music") or {}
    music_path = os.path.join(work, "music.wav")
    plan, why = K.music_plan(script, has_music_file=os.path.exists(music_path))
    print("   " + why)
    if plan in ("off", "bed", "file", "none"):
        return None
    if plan in ("missing-file", "missing-bpm", "unknown-mode"):
        raise SystemExit("[score] " + why)
    # **配乐只有 musicgen 一条路**（参数化编排器，没有风格表）。
    #
    # 为什么必须同源：若 previewkit 用 musicgen 出 12 秒样音、而 st_score 用 scorekit
    # 出成片音乐，两者是**两个不同的作曲器**，实测同一设计下相关系数 -0.0057（就是两首
    # 不同的曲子）。用户看样音选方案，成片音乐完全不同，等于"确认"这个动作在音频上失效。
    #
    # scorekit 没有风格表（本技能不提供模板），它的 render() 只剩 legacy 逐样本兼容路径。
    # 所以这里**没有 scorekit 回退**：scorekit 一旦回来当兜底，成片音乐就又变成一套
    # 固定模板，与"每条视频都不一样"直接冲突。
    plan_s0 = plan_s_pre
    if plan_s0.get("legacy"):
        raise SystemExit(
            "[score] legacy 配乐路径已移除（零模板）：\n"
            "  scorekit 的 9 套配乐风格表已删除，legacy 回退会把成片配乐锁死成一套固定模板。\n"
            "  正确做法（两步）：\n"
            "    1) python propose.py --brief \"题材/要求\" --script film.json   # 出 3 个方案\n"
            "    2) python propose.py --confirm --candidate A                   # 冻结 work/design.json\n"
            "    3) python render.py --script film.json --stage score           # 用 musicgen 现场编排\n"
            "  （想手写配乐参数：film.json 的 music.bpm / key / mood / sections 仍然有效）")
    if _try_module("musicgen") is None:
        raise SystemExit(
            "[score] 找不到 musicgen.py，无法生成配乐：\n"
            "  配乐只有参数化编排器一条路（scorekit 的风格模板已删除，不再兜底）。\n"
            "  检查 <SKILL_DIR>/scripts/musicgen.py 是否存在（技能脚本就在技能目录里跑，不用拷）；\n"
            "  只需要旁白/音效时把 film.json 的 music.mode 设为 off 或 file。")
    return _score_with_musicgen(script, work, tl, plan_s0, mus)


def _sfx_seed_context(script, work=None):
    """算音效的内容派生上下文 (style, content_fp, key, enabled)。

    legacy（没写 style 字段）时返回全 None -> CueBus 走 seed_base + i 路径，
    逐样本与基线一致。参考 references/audio-variation.md §3.2 / §4。
    """
    plan = resolve_style(script, work)
    sfx_cfg = script.get("sfx") or {}
    want_content = bool(sfx_cfg.get("content_seed", True))
    if plan.get("legacy") or not want_content:
        return None, None, None
    fp = (plan.get("fingerprint") or {}).get("full")
    mus = plan.get("music") or {}
    return str(plan.get("style")), str(fp) if fp else None, str(mus.get("key") or "Dm")


def _duck_transition_sfx(samples, cues, scenes, sr=K.SR, depth_db=-3.0, window=2.2):
    """段落边界前的转场音效自动让位（契约 §4）。

    配乐在段落交界自己已经有一段过门（编排器写的 swell / riser / sub_boom），
    sfx 轨再在同一时刻放 whoosh / riser，同一频段叠两层就是"配乐和音效听起来像同一套"。
    做法：对位于 [边界-window, 边界] 内的转场类 cue，在它的时长内乘一个 dB 增益包络。
    只压转场类，不碰 impact / 提示音（那是"该响"的语义重音）。
    """
    if not scenes or samples is None or not len(samples):
        return samples
    try:
        import numpy as np
    except Exception:                                       # noqa: BLE001
        return samples
    x = np.array(samples, copy=True, dtype=np.float32)
    n = len(x)
    bounds = [float(s["start"]) for s in scenes if float(s.get("start", 0.0)) > 0.5]
    if not bounds:
        return x
    kinds = 0
    for c in cues or []:
        if str(c.get("type")) not in ("whoosh", "riser", "reverse_swell"):
            continue
        t = float(c.get("t", -1.0))
        if t < 0:
            continue
        near = any(abs(t - b) <= window for b in bounds)
        if not near:
            continue
        dur = float(c.get("dur") or 1.5)
        s = max(0, int(round(t * sr)))
        e = min(n, int(round((t + dur) * sr)))
        if e <= s:
            continue
        g = 10.0 ** (depth_db / 20.0)
        k = min(80, max(8, int(0.01 * sr)))
        ramp = min((e - s) // 2, k)
        seg = x[s:e]
        if ramp > 0:
            env = np.full(e - s, g, dtype=np.float32)
            env[:ramp] = np.linspace(1.0, g, ramp, dtype=np.float32)
            env[-ramp:] = np.linspace(g, 1.0, ramp, dtype=np.float32)
            seg = seg * env[:, None] if seg.ndim == 2 else seg * env
        else:
            seg = seg * g
        x[s:e] = seg
        kinds += 1
    if kinds:
        print("   过门避让: %d 条转场音效在段落边界前 %.1fs 内 -%.0f dB（避免和配乐过门撞车）"
              % (kinds, window, abs(depth_db)))
    return x


def st_sfx(script, work, tl):
    """按提示点合成音效轨 -> work/sfx.wav。没有 cues.json 就跳过。

    非 legacy 时走内容派生 seed（跨片同一位置不逐样本相同），
    并把配乐调性透传给提示音配方（不硬编码 Dm）；
    段落边界前的转场音效自动让位（不与配乐过门撞车）。
    """
    print("== SFX")
    if not isinstance(script.get("_style"), dict):
        resolve_style(script, work, verbose=False)
    if (script.get("sfx") or {}).get("enabled", True) is False:
        stale = os.path.join(work, "sfx.wav")
        if os.path.exists(stale):
            os.remove(stale)
        print("   音效已关闭（sfx.enabled=false）：不出音效轨，已清理旧 sfx.wav")
        return None
    cues_path = os.path.join(work, "cues.json")
    if not os.path.exists(cues_path):
        print("   没有 cues.json（先跑 --stage cues），本次不出音效轨")
        return None
    bus = K.CueBus.from_json(cues_path)
    bus.total = float(tl["total"])
    if not bus.items:
        print("   cues.json 里没有提示点，跳过")
        return None
    sfx_cfg = script.get("sfx") or {}
    style, content_fp, key = _sfx_seed_context(script, work)
    try:
        samples = bus.build_audio(total=tl["total"],
                                  base_db=sfx_cfg.get("base_db"),
                                  default_gain_db=float(sfx_cfg.get("gain_db", 0.0)),
                                  style=style, content_fp=content_fp, key=key)
    except Exception as e:                                  # noqa: BLE001
        # 音效轨是"增强"不是"必需"：sfxkit 缺失/配方不全时不要拖死整片，
        # 但必须把原因喊出来（静默降级比报错更危险）。
        print("   [WARN] 音效轨合成失败，本片只有一个旁白+配乐的混音：%s" % e)
        stale = os.path.join(work, "sfx.wav")
        if os.path.exists(stale):
            os.remove(stale)
        return None
    if not sfx_cfg.get("duck_transitions", True):
        pass
    else:
        samples = _duck_transition_sfx(samples, bus.resolved(), tl.get("scenes") or [])
    out = os.path.join(work, "sfx.wav")
    peak = K.wav_write(out, samples)
    print("   sfx.wav %.2fs  峰值 %.3f  声道 %d" % (
        K.wav_dur(out), peak, 2 if samples.ndim == 2 else 1))
    return out


def _voice_track(tl, script):
    """把逐句旁白铺成一条总线，返回 (n,) 单声道。

    全局增益只能在一处乘：voice_gain 若在这里和 mix_film 里**各乘一次**，
    净效果是 voice_gain^2（默认 1.0 时看不出来，改了才炸）。
    所以全局增益只在 mix_film 乘一次，这里只负责**逐句**增益
    （voicekit 的 gain_db，默认 0 dB -> 1.0）。
    """
    bus = K.AudioBus(tl["total"])
    for s in tl["scenes"]:
        pcm = K.decode_pcm(s["path"])
        gdb = float(s.get("gain_db", 0.0) or 0.0)
        bus.place(pcm, s["voice_start"], gain=10.0 ** (gdb / 20.0),
                  fade_in=0.02, fade_out=0.06)
    return bus.bus[: int(round(float(tl["total"]) * K.SR))].copy()


def _legacy_music(tl, script):
    """和弦床（没有 music.wav 时的兜底）。"""
    mus = script.get("music") or {}
    if not (mus.get("enabled", True) and mus.get("chords")):
        return None
    bus = K.AudioBus(tl["total"], channels=2)
    bus.music_bed(mus["chords"], seg=float(mus.get("seg", 4.0)),
                  gain=float(mus.get("gain", 0.9)),
                  amp=float(mus.get("amp", 0.055)),
                  xfade=float(mus.get("xfade", 1.2)))
    return bus.bus[: int(round(float(tl["total"]) * K.SR))].copy()


# ---------------------------------------------------------------- 混音
def st_audio(tl, work, script):
    """三总线混音：旁白 + 配乐 + 音效 -> audio.wav（立体声）。

    三条总线分开处理再合：
      - 旁白：单声道，居中（voice_gain 可调）
      - 配乐：来源由 K.music_plan 判定（score/file/bed/off），口径与 st_score 完全一致——
        music.mode=off 时一条配乐都不混，即使 work/music.wav 还在（外部配乐请用 mode=file）
      - 音效：work/sfx.wav（按 cues.json 合成）；没有 cues 时退回转场 whoosh
    音效响起时配乐自动让位（duck_db），避免重击被配乐吃掉。
    """
    print("== Audio")
    total = float(tl["total"])
    voice = _voice_track(tl, script)

    # 先解析设计再算 music_plan：design.audio.music.*（mode/gain_db/duck_db）要先进
    # script 的缺省位，否则单跑 --stage audio 会把"设计说不要配乐"判成"沿用旧 music.wav"。
    plan_s = resolve_style(script, work)
    mus = script.get("music") or {}
    music = None
    music_path = os.path.join(work, "music.wav")
    plan, why = K.music_plan(script, has_music_file=os.path.exists(music_path))
    if plan == "off":
        # 关键语义：mode=off = 不要配乐。无条件读 work/music.wav 的话，
        # "上一轮跑出来的配乐"仍会被混进新片（用户改了 mode 却听不出变化）。
        print("   配乐: " + why)
    elif plan == "bed":
        music = _legacy_music(tl, script)
        if music is not None:
            print("   配乐: 和弦床（%s）" % why)
        else:
            print("   配乐: %s，但没有 music.chords，跳过" % why)
    elif plan in ("missing-file", "missing-bpm", "unknown-mode"):
        raise SystemExit("[audio] " + why)
    elif plan in ("file", "score"):
        # 外部 file（design.audio.music.file / film.json music.file）优先于 work/music.wav
        _mp = (K.music_file_path(script, work) if plan == "file" else "") or music_path
        music, _ = K.wav_read(_mp)
        print("   配乐: %s（%s）" % (os.path.basename(_mp), why))
    elif plan == "none":
        print("   配乐: " + why)
    if plan == "score" and music is None:
        # 单独跑 --stage audio 时 score 还没跑过：不混配乐，但必须说清楚为什么
        print("   [WARN] music.mode=score 但 %s 不存在（先跑 --stage score）；本次无配乐"
              % music_path)

    sfx = None
    sfx_path = os.path.join(work, "sfx.wav")
    sfx_enabled = (script.get("sfx") or {}).get("enabled", True) is not False
    if not sfx_enabled:
        print("   音效: 已关闭（sfx.enabled=false），不混入 sfx.wav，也不启用旧版 whoosh")
    elif os.path.exists(sfx_path):
        sfx, _ = K.wav_read(sfx_path)
        print("   音效: sfx.wav（按 cues.json 合成）")
    elif script.get("whoosh", True) and not os.path.exists(os.path.join(work, "cues.json")):
        # 兼容路径：没有提示点时才用"每段开头一声 whoosh"的行为
        bus = K.AudioBus(total, channels=2)
        for s in tl["scenes"][1:]:
            if float(s["start"]) < 0.2:
                continue
            bus.place(K.whoosh(0.45, amp=float(script.get("whoosh_amp", 0.06))),
                      max(0.0, s["start"] - 0.12), gain=0.7)
        sfx = bus.bus[: int(round(total * K.SR))].copy()
        print("   音效: 旧版转场 whoosh（没有 cues.json）")

    # 风格化的 duck 深度：轻快/极简风格的配乐更"薄"，让位可以浅一点；
    # 电影/史诗要压得更狠。用户显式写 music.duck_db 时永远以用户为准。
    # 整体 +1 dB 的来由：更低的值（2.0/2.5/3.0/4.5）下配乐只比音效低 1.5 dB、duck 仅 3 dB，
    # 段落过门时两者在同一频段几乎等高，是"配乐和音效听起来像同一套"的混音侧成因。
    duck_default = 4.0
    if not plan_s["legacy"]:
        duck_default = {"mono": 3.0, "lo-fi": 3.5, "magazine": 3.5,
                        "cinema": 5.5, "epic": 5.5}.get(plan_s["style"], 4.0)
    samples = K.mix_film(voice, music, sfx, total=total,
                         voice_gain=float(script.get("voice_gain", 1.0)),
                         # 旁白优先：配乐基线 -12 dB。
                         # 视频以旁白为主，-1.5 dB 时背景与台词响度几乎等高，观众要费力分辨字；
                         # 12 dB 是"人声明显压住背景"的经验线（audio.md §2 的那条设计标准）。
                         music_gain_db=float(mus.get("gain_db", -12.0)),
                         sfx_gain_db=float((script.get("sfx") or {}).get("mix_gain_db", 0.0)),
                         duck_db=float(mus.get("duck_db", duck_default)),
                         # 旁白说话时再压背景（侧链）：配乐 6 dB、音效 3 dB；
                         # 间隙自动恢复，避免整片背景被闷住。显式写 0 可关掉。
                         voice_duck_db=float(mus.get("voice_duck_db", 6.0)),
                         voice_duck_sfx_db=float(mus.get("voice_duck_sfx_db", 3.0)),
                         voice_thresh_db=float(mus.get("voice_thresh_db", -42.0)),
                         voice_floor_db=float(mus.get("voice_floor_db", -60.0)),
                         # SNR 兜底：混音后实测人声活跃区的人声/背景差，不足 12 dB 自动补压背景。
                         # 这是"画面/素材电平再离谱也不许盖住旁白"的最后一道闸；0 = 关。
                         guard_snr_db=float(mus.get("guard_snr_db", 12.0)),
                         guard_cap_db=float(mus.get("guard_cap_db", 30.0)))
    # ---- 输出音轨偏移补偿（默认 0 = 一个采样都不动，既有成片零变化）----
    # AAC 编码器会在音轨头留 priming 帧，mux 出的 mp4 里音频相对视频墙钟有一个
    # 系统性偏移；不补这一项，"音画同步"门禁会稳定地偏向同一侧，然后被误判成
    # cues 打错。补偿量由探针实测（tools/audio_offset.py）给出，写进 film.json。
    # 语义：**正值 = 音频听起来晚了，把它整体提前**（人耳口径，与探针输出一致）。
    _off_s = 0.0
    try:
        import reviewkit as RK
        _off_s = float(RK.offset_seconds_from_script(script, tl.get("fps")))
        if _off_s:
            _n = RK.offset_samples(_off_s, K.SR)
            samples = RK.shift_signal(samples, -_n)
            print("   音轨偏移: 提前 %.0f ms（%d 采样点，抵消 AAC 编码延迟）"
                  % (_off_s * 1000.0, _n))
        else:
            print("   音轨偏移: 不补偿（film.json 没写 mux.audio_offset_ms；"
                  "怀疑音画不同步先跑 tools/audio_offset.py 实测）")
    except Exception as e:                              # noqa: BLE001
        print("   [WARN] 音轨偏移没生效（按 0 处理）：%s" % e)
    out = os.path.join(work, "audio.wav")
    peak = K.wav_write(out, samples)
    print("   audio.wav %.2fs  峰值 %.3f  声道 %d" % (K.wav_dur(out), peak, 2))
    return out


# ---------------------------------------------------------------- 预检闸门
def _run_preflight(script, work, engine, tl=None, skip=False):
    """渲染前资源闸门：缺字形 / 坏音频 / 缺字体，在渲第一帧之前就 fail。

    为什么值得单独立一道闸：这类问题若只在"片渲完、QA 才报"——870 帧白跑，
    而且 reports 里只有一句"缺字形"，说不清是哪个字段哪句台词。
    三档语义：没装 preflight.py -> skipped（写明原因）；有 error -> fail；
    只有 warning -> pass（warning 仍进账本，不静默）。
    """
    lg = _gate()
    pf = _try_module("preflight")
    if skip:
        if lg is not None:
            lg.bypass("渲染前资源预检（--no-preflight）", "本条不算通过，只记录")
        print("   [preflight] --no-preflight：跳过资源预检（QC 报告里会留痕）")
        return True
    if pf is None:
        if lg is not None:
            lg.skip("G0", "渲染前资源预检", "没有 preflight.py（老版本工作目录，拷一份进来才能查）")
        print("   [preflight] 没有 preflight.py，跳过资源预检（会记 skipped）")
        return True
    try:
        res = pf.check(script, work=work, engine=engine, timeline=tl)
    except Exception as e:                                  # noqa: BLE001
        if lg is not None:
            lg.fail("G0", "渲染前资源预检", "预检本身报错：%s" % e)
        print("   [FAIL][preflight] 预检自身出错：", e)
        return False
    for w in (res.get("warnings") or [])[:6]:
        print("   [WARN][preflight] %s" % (w.get("msg") if isinstance(w, dict) else w))
    errs = res.get("errors") or []
    st = (res.get("checks") or {})
    detail = " ".join("%s=%s" % (k, v.get("status")) for k, v in st.items()) or "-"
    # 预检自己也可能"没查"（tts 还没跑、字形范围不完整…）。只看 errors 会把它记成
    # pass——「没执行」被当成通过，--strict-gates 也抓不到。这里把 skipped 明说，
    # 并在账本里降级成 skipped（带原因），让报告如实反映"这一项没真查"。
    skip_items = [k for k, v in st.items()
                  if isinstance(v, dict) and str(v.get("status") or "") == "skipped"]
    # web_page 在 engine=pil 下恒为 skipped（preflight 的理由就写着「engine=pil，不适用」）。
    # 而 --strict-gates 把 skipped 当失败 —— 不区分的话，默认引擎（pil）的片**永远**
    # 不可能通过 strict 交付门禁，「交付前强制门禁」这个能力等于不存在（实测：默认
    # 路径的片跑到最后是 pass 15 / skipped 1，加 --strict-gates 直接退出码 1）。
    # 口径：不适用的项不算「没执行」，从 skipped 摘出去，并在 detail 里留下 n/a 痕迹。
    na_items = []
    if str(engine or "pil").strip().lower() != "web":
        for k in list(skip_items):
            why_k = str((st.get(k) or {}).get("detail") or "")
            if k == "web_page" or ("不适用" in why_k and "web" in why_k.lower()):
                na_items.append(k)
                skip_items.remove(k)
    if errs:
        if lg is not None:
            lg.fail("G0", "渲染前资源预检", "%d 处问题：%s" % (
                len(errs), "；".join((e.get("msg") if isinstance(e, dict) else str(e))
                                     for e in errs[:3])))
        print("   [FAIL][preflight] %d 处问题（下面是前几条）：" % len(errs))
        for e in errs[:8]:
            msg = e.get("msg") if isinstance(e, dict) else str(e)
            where = (e.get("where") if isinstance(e, dict) else "") or ""
            print("     - %s%s" % ((where + "：") if where else "", msg))
        return False
    if na_items:
        detail = "%s；%s=n/a（engine=%s，不适用）" % (
            detail, "、".join(na_items), str(engine or "pil").strip().lower())
    if skip_items:
        why = "%s 未执行（%s）" % ("、".join(skip_items[:4]), detail)
        if lg is not None:
            lg.skip("G0", "渲染前资源预检", why)
        print("   [WARN][preflight] %s —— skipped != 通过" % why)
        return True
    if lg is not None:
        lg.ok("G0", "渲染前资源预检", detail)
    print("   [preflight] %s" % detail)
    return True


# ---------------------------------------------------------------- 字幕样式
_SUB_CACHE = {}


def _sub_kw(script):
    """从已解析的 plan 里取字幕参数（缓存按 script 对象身份，连续帧不重复解析）。

    字幕样式由 design.json 的 visual.subtitle 决定；参考帧渲染路径
    （qavmaf._draw_ref_frame）必须调用同一个 filmkit.subtitle_kwargs(plan)，
    否则两帧字幕参数不同会把同源好片的 VMAF 拉低。
    """
    key = id(script)
    cached = _SUB_CACHE.get(key)
    if cached is not None:
        return cached
    plan = script.get("_style") if isinstance(script.get("_style"), dict) else None
    kw = K.subtitle_kwargs(plan)
    if len(_SUB_CACHE) > 8:            # 批量渲染会跨很多 script：别无限长
        _SUB_CACHE.clear()
    _SUB_CACHE[key] = kw
    return kw


# ---------------------------------------------------------------- 渲染
def _render_range(tl, mod, script, f0, f1, out_path, crf, preset, progress=True):
    """渲染 [f0, f1) 帧区间到 out_path。纯函数：同一帧号永远画出同一张图。"""
    scenes = tl["scenes"]
    total = tl["total"]
    _vp = K.video_plan(script)
    sink = K.FrameSink(out_path, fps=float(tl["fps"]), crf=crf, preset=preset,
                       out_w=_vp["out_w"], out_h=_vp["out_h"])
    idx = 0
    t_start = time.time()
    last_rep = 0
    for fi in range(f0, f1):
        t = fi / float(tl["fps"])
        while idx + 1 < len(scenes) and t >= scenes[idx + 1]["start"]:
            idx += 1
        s = scenes[idx]
        lt = t - s["start"]
        frame = mod.draw_frame(s, lt, s["dur"], t, script, fi)
        if frame is None:
            raise RuntimeError("场景 %s 在 t=%.2fs 返回 None" % (s.get("id"), t))
        th = _theme_for(script) if _THEME_CACHE.get("k") != id(script) else _THEME_CACHE.get("th")
        if id(script) != _THEME_CACHE.get("k"):
            _THEME_CACHE.update(k=id(script), th=th)
        _hold = script.get("sub_max_hold")
        # _no_subs：剪映导出要"干净画面"（烧进画面的字幕在剪辑软件里抠不掉）。
        # 用 script 上的内部标记而不是加参数：这条链上 _render_range 有 5 个调用方
        # （分块/续渲/单帧快照/QA 参考帧），加参数要改一圈；标记只改一处。
        if not script.get("_no_subs"):
            frame = K.draw_subtitle(frame, K.sub_at(scenes, t, _hold), theme=th,
                                    words=K.sub_words_at(scenes, t, _hold),
                                    **_sub_kw(script))
        fade = 1.0
        if t < 0.5:
            fade *= K.ease_out(t / 0.5)
        if t > total - 0.8:
            fade *= max(0.0, (total - t) / 0.8)
        if fade < 0.999:
            # 浅色主题淡入淡出到纯黑会出现"闪一下黑"，非常廉价。
            # transition=wash 时淡向主题底色，观感是"渐显"而不是"黑场"。
            wipe = (0, 0, 0)
            if th is not None and str(th.get("transition") or "black") == "wash":
                wipe = tuple(th["bg2"])
            frame = K.Image.blend(K.Image.new("RGB", (K.W, K.H), wipe), frame, fade)
        sink.write(frame)
        # 渲染锁心跳：单进程整片渲染一跑几分钟，而锁的 stale_s 只有 30s 量级。
        # 每帧调一次，函数内部按 min(stale_s/3, 10s) 节流；分块子进程没有持锁，
        # 这里是空操作（只多一次字典查找 + 时间比较）。
        _touch_render_lock()
        if progress and fi - last_rep >= 300:
            last_rep = fi
            el = max(1e-6, time.time() - t_start)
            fps = (fi - f0 + 1) / el
            print("   %d/%d  %.1f fps  eta %.0fs" % (fi + 1, tl["frames"], fps,
                                                     (f1 - fi - 1) / max(fps, 1e-6)), flush=True)
    return sink.close()


def _parse_segments(raw):
    """把 --segments 的原始字符串解析成 1-based 段号列表；空 = None（不启用）。

    为什么单独成函数：这段解析有四种失败模式（非整数 / 段号 <1 / 全空 / 重复段号），
    而且它是 selfcheck 能**不渲帧**就回归的那部分语义。留在 main() 里内联就只能靠
    手敲命令行验证，回归会慢慢失守。

    去重**保序**（3,1,3 -> [3,1]）：调用方按 plan 顺序遍历，"第几段先渲"由 plan 决定，
    用户写的顺序不该改变分块顺序（改了会让拼接顺序与时间轴不一致）。
    """
    raw = str(raw or "").strip()
    if not raw:
        return None
    out = []
    for tok in raw.replace("，", ",").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            n = int(tok)
        except ValueError:
            # from None：这里要的是"这句不是整数"，而不是把 int() 的原始回溯
            # 一起甩给用户（B904）。--segments 的报错必须一眼看懂该写什么。
            raise SystemExit(
                "[--segments] %r 不是整数：写成逗号分隔的段号，如 --segments 3,7"
                % tok) from None
        if n <= 0:
            raise SystemExit("[--segments] 段号从 1 开始（收到 %d）" % n)
        if n not in out:
            out.append(n)
    if not out:
        raise SystemExit("[--segments] 解析后没有任何段号：例如 --segments 3,7")
    return out


def _seg_usable(path, frames):
    """已有分块能不能复用：体积够 + 头部声明的帧数与计划一致。

    为什么不能只看 size>1024：Ctrl-C / 杀进程留下的半截 mp4 也 >1024，被当成
    "已存在"跳过后，拼接只在最后报一句"拼接后时长 0.07s != 预期 29.00s"。
    分块先写 .part 再 os.replace，正常中断不会留下半截正式文件；这里
    再补一道头部 nb_frames 比对，挡住"文件在/大小对但帧数不对"的异常（例如被
    外部工具截断过）。

    注意：**不做** -count_frames 逐帧核对。实测 390 帧的块要 3.5 s（只读头部
    0.2 s），长片几十个块会让每次 --resume 多花几分钟；被截断的 mp4 头部仍写着
    完整 nb_frames，逐帧核对才是唯一能查出来的手段，代价与收益不成比例——真遇到
    这种情况由拼接后的时长校验兜底，并在报错里指明怎么重来。
    """
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= 1024:
            return False
        info = K.probe(path) or {}
        for st in info.get("streams") or []:
            if st.get("codec_type") == "video" and st.get("nb_frames"):
                return int(st["nb_frames"]) == int(frames)
        # 读不出 nb_frames（老封装 / ffprobe 版本差异）：退回到"体积够就信"
        return True
    except Exception:                                       # noqa: BLE001
        return False


def _render_chunk_worker(args):
    """分块渲染工作单元（供 multiprocessing 调用；函数必须模块级可 pickle）。"""
    (tl_path, scenes_path, script_path, f0, f1, out_path, crf, preset, part_path) = args[:9]
    work = args[9] if len(args) > 9 else ""
    tl = json.load(open(tl_path, encoding="utf-8"))
    script = json.load(open(script_path, encoding="utf-8"))
    script["_total"] = tl["total"]
    # 不能直接用 JSON 快照里的计划：JSON 会把元组变成 list（主题色是 (r,g,b) 元组），
    # 子进程里 scenes._bg() 拿 th["bg"] 当缓存键 -> TypeError: unhashable type: "list"，
    # 于是 --jobs >1 整条并行路径直接崩。计划是**纯函数**，这里按剧本重新解一次，
    # 既拿回元组，也保证子进程的主题与父进程逐字段一致。
    #
    # 重解时**必须带上 work**。design 路径的身份在 work/design.json 里，
    # 不带 work 就只能走 fail-closed 报错 -> 画出一套完全不同的主题。
    # 实测后果：--jobs 4 的成片与 --jobs 1 / QA 参考帧 MAE 0.059、VMAF 直接掉到 1.49。
    # 这种"并行度不同就出不同片子"的 bug 最隐蔽——单线程跑一遍永远看不见。
    script.pop("_style", None)
    try:
        script["_style"] = resolve_style(script, work or None, verbose=False)
    except Exception as e:                                  # noqa: BLE001
        print("   [WARN] 子进程重解风格失败，回退到快照里的 _style：%s" % e)
        script["_style"] = json.load(open(script_path, encoding="utf-8")).get("_style")
    mod = load_module(scenes_path, "film_scenes_chunk_%d" % f0)
    # 先写 .part 再改名：中途被 Ctrl-C / 被杀时，目标文件名对应的永远是一段**完整**
    # 编码结果。否则半截 mp4 只要 >1024 字节就会被 --resume 当成"已存在"跳过，
    # 拼接后时长对不上才报错（实测：截断到 60 KB 的块 -> 拼接后 0.07s vs 预期 29.00s）。
    _render_range(tl, mod, script, f0, f1, part_path, crf, preset, progress=False)
    os.replace(part_path, out_path)
    return out_path


def st_frames(tl, work, scenes_mod, script, jobs=1, resume=True, engine="pil",
              deterministic=False, reset_segments=False,
              segments=None, only_stale=False):
    print("== Frames（engine=%s）" % engine)
    # 给了 --segments / --only-stale 就意味着"其余段要复用"，所以它们是隐含 --resume。
    # CLI 总是显式把 a.resume（默认 False）传进来；不归一化的话，--segments 3 没写 --resume
    # 会把其余段判成不可复用直接报错，--only-stale 会把全部段当 stale 全量重渲。
    if segments is not None or only_stale:
        resume = True
    # ---- 选择性重渲的前置条件 ----
    # 这两条都是"参数与执行模式不匹配"，要在干活之前报出来：跑到一半才发现
    # "单进程没有分块可挑" 等于白渲一遍。
    if (segments is not None or only_stale) and int(jobs) <= 1:
        raise SystemExit(
            "[--segments/--only-stale] 需要分块并行（--jobs N，N>1）：\n"
            "  单进程是整片一次性渲染，没有分块文件，谈不上\"只重渲某几段\"。\n"
            "  用法：--jobs 4 --segments 3,7")
    if (segments is not None or only_stale) and engine == "web":
        raise SystemExit(
            "[--segments/--only-stale] 暂不支持 web 引擎：\n"
            "  浏览器引擎的分块在 _st_frames_web 里，取舍逻辑与 PIL 版不同；\n"
            "  要用这个功能请先 --engine pil 出片。")
    # 给了 --segments / --only-stale 就意味着"其余段要复用"，所以它们是隐含 --resume。
    # 不这样归一化的话，用户写 --segments 3 却没写 --resume 会得到"其余段不可复用"的报错，
    # 而他的本意显然不是"全量重渲"。
    if reset_segments:
        import shutil as _shutil
        _sd = os.path.join(str(work), "segments")
        if os.path.isdir(_sd):
            _shutil.rmtree(_sd, ignore_errors=True)
            print("   [reset-segments] 已清空 %s（本次全量重渲）" % _sd)
    if engine == "web":
        return _st_frames_web(tl, work, script, jobs=jobs, resume=resume,
                              deterministic=deterministic)
    script = dict(script)
    script["_total"] = tl["total"]           # 场景算全局进度条要用
    # 分块 worker 是 spawn 出来的新进程：主题必须随快照走，否则子进程算出的
    # _theme_for 与父进程不一致 -> 拼接处出现"半部片换了配色"。
    script.setdefault("_style", resolve_style(script, work))
    crf = int(script.get("crf", 18))
    preset = script.get("preset", "medium")
    total_frames = tl["frames"]

    if int(jobs) <= 1:
        silent = os.path.join(work, "silent.mp4")
        # 断点续跑：顶层 single 渲染不做帧级续跑（用分块模式才有意义）
        if resume:
            print("   [提示] --jobs 1 是单进程整片渲染，--resume 不生效；要断点续跑请用 --jobs N（N>1）")
        _render_range(tl, scenes_mod, script, 0, total_frames, silent, crf, preset)
        return silent

    # ---- 分块并行：按绝对起始帧命名，便于缺口检测 ----
    seg_dir = os.path.join(work, "segments")
    os.makedirs(seg_dir, exist_ok=True)
    jobs = max(1, int(jobs))
    # 分块模式：
    #   scene（默认）—— 一段一文件，指纹只含本段输入，改一句只重渲那一段；
    #   chunk        —— 固定 N 帧一整块，块内任一句改动都要重渲整块（--frame-chunks 显式选）。
    # 想回到旧行为：--frame-chunks，或 film.json 写 "chunk_mode": "chunk"。
    chunk_mode = str(script.get("chunk_mode") or "").strip().lower()
    if chunk_mode not in ("scene", "chunk"):
        chunk_mode = "scene"
    if script.get("chunk_frames"):
        chunk_mode = "chunk"                       # 显式给 chunk_frames = 明确要固定块
    if chunk_mode == "scene":
        scene_bounds = _scene_frame_bounds(tl)
        plan = [(f0, f1) for (_i, f0, f1) in scene_bounds]
        chunk = 0
        print("   分块: scene 模式 %d 段（按场景边界，改一句只重渲该段），并行 %d"
              % (len(plan), jobs))
    else:
        scene_bounds = []
        chunk = int(script.get("chunk_frames") or 0) or \
            int(round(total_frames / float(jobs) / float(tl["fps"]) / 4.0)) * 4 * int(tl["fps"])
        chunk = max(int(tl["fps"]) * 2, int(round(chunk / int(tl["fps"]))) * int(tl["fps"]))
        plan = []
        f = 0
        while f < total_frames:
            f1 = min(total_frames, f + chunk)
            plan.append((f, f1))
            f = f1
        print("   分块: chunk 模式 %d 段 x 约 %d 帧，并行 %d" % (len(plan), chunk, jobs))

    script_path = os.path.join(work, "_script_snapshot.json")
    json.dump(script, open(script_path, "w", encoding="utf-8"), ensure_ascii=False)
    tl_path = os.path.join(work, "timeline.json")
    scenes_path = script.get("_scenes") or os.path.join(script["_dir"], "scenes.py")

    # --only-stale 的模式前置校验必须放在**断点续跑校验之前**：
    # chunk 模式下 1951 行会先抛"分块计划已变化"，用户看到的是"计划变了"，
    # 而不是真正的原因"chunk 模式没有逐段指纹、--only-stale 用不了"。
    # 报错顺序决定用户下一步做什么，所以模式错误要抢在计划错误前面说。
    if only_stale and chunk_mode != "scene":
        raise SystemExit(
            "[--only-stale] 证明不了哪些段过时：当前是 chunk 模式（固定帧块，没有逐段指纹）。\n"
            "  --only-stale 依赖 scene 模式逐段记的指纹（work/segments/_scene_stamps.json）。\n"
            "  想全量重渲用 --reset-segments；只想复用已存在的块用 --resume。")

    # ---- 断点续跑的前置校验 ----
    stamp_path = os.path.join(seg_dir, "_plan.json")
    old_stamp = None
    if os.path.exists(stamp_path):
        try:
            old_stamp = (json.load(open(stamp_path, encoding="utf-8")) or {}).get("stamp")
        except Exception:                                   # noqa: BLE001
            old_stamp = "unreadable"
    scene_stamps = {}
    if chunk_mode == "scene":
        # scene 模式：整体计划指纹只用来发现"分块模式/总长/fps 变了"，**逐段复用**由
        # _scene_stamps.json 决定（下面按段比对）。这样改一句台词不会掀翻整目录。
        stamp = _frames_plan_stamp(tl, script, scenes_path, total_frames)
        stamp_meta = dict(stamp=stamp, mode="scene", total=tl["total"],
                          frames=tl["frames"], fps=int(tl["fps"]))
        old_mode = ""
        try:
            with open(stamp_path, encoding="utf-8") as _fh:
                old_mode = str((json.load(_fh) or {}).get("mode") or "")
        except Exception:                                   # noqa: BLE001
            old_mode = ""
        if old_mode and old_mode != "scene" and not reset_segments and resume:
            print("   [分块] 检测到上一轮是 %r 模式的旧分块：本轮按 scene 模式全量重渲"
                  "（旧块不会被拼接）" % old_mode)
            resume = False
        sstamp_path = os.path.join(seg_dir, "_scene_stamps.json")
        try:
            with open(sstamp_path, encoding="utf-8") as _fh:
                scene_stamps = json.load(_fh) or {}
        except Exception:                                   # noqa: BLE001
            scene_stamps = {}
    else:
        stamp = _frames_plan_stamp(tl, script, scenes_path, chunk)
        stamp_meta = dict(stamp=stamp, mode="chunk", total=tl["total"],
                          frames=tl["frames"], chunk=chunk)
        if resume and old_stamp and old_stamp != stamp and not reset_segments:
            raise SystemExit(
                "[断点续跑] 分块计划已变化（timeline / scenes.py / 剧本 / 编码参数改过），\n"
                "  旧分块会画出与当前时间轴不符的画面，拒绝拼接。\n"
                "  确认要重渲：加 --reset-segments（等价于 rm -rf %s）" % seg_dir)
    with open(stamp_path, "w", encoding="utf-8") as fh:
        json.dump(stamp_meta, fh, ensure_ascii=False)

    # ---- 选择性重渲：--segments / --only-stale ----
    # 默认（两个都没给）= 既有行为：按指纹自动 skip 未变的段。
    #   --segments 3,7   只重渲这几段（1-based，按 plan 顺序）。**其余段必须可复用**，
    #                    不可复用就报错，而不是悄悄渲掉——用户说了"只动这几段"，
    #                    悄悄多渲会把"我以为只改了第 3 段"变成查不出来的意外。
    #   --only-stale     只重渲"已证明过时"的段；证明不出来的段（没有 _scene_stamps.json）
    #                    **拒绝继续**，而不是当成过时全渲一遍。这正是它与 --resume 的分工：
    #                    resume 无法证明就重渲，only-stale 无法证明就停。
    #   两个同时给 = 取交集，并说明交集之外的过时段本次不动。
    if segments is not None:
        _sel_want = set()
        for _s in segments:
            _i = int(_s) - 1
            if _i < 0 or _i >= len(plan):
                raise SystemExit(
                    "[--segments] 段号 %d 越界：当前计划共 %d 段（合法范围 1..%d）"
                    % (int(_s), len(plan), len(plan)))
            _sel_want.add(_i)
        print("   --segments 只重渲 %d 段（%s），其余 %d 段必须可复用"
              % (len(_sel_want), ",".join(str(int(x) + 1) for x in sorted(_sel_want)),
                 len(plan) - len(_sel_want)))
    else:
        _sel_want = None
    if only_stale:
        # chunk 模式已在上面拦过（报错顺序原因）；这里只剩"缺指纹记录"这一种。
        if scene_stamps == {}:
            raise SystemExit(
                "[--only-stale] 证明不了哪些段过时：还没有 _scene_stamps.json"
                "（上一轮没按 scene 模式跑过）。\n"
                "  --only-stale 依赖 scene 模式逐段记的指纹（work/segments/_scene_stamps.json）。\n"
                "  想全量重渲用 --reset-segments；只想复用已存在的块用 --resume。")
        print("   --only-stale 只重渲已证明过时的段；证明不出来的段会报错并停下")
    if segments is not None and only_stale:
        print("   [--segments + --only-stale] 取交集：交集之外的过时段本次不动")

    todo = []
    planned = set()
    # 上次被中断留下的半成品（编码中途的残片）：不算分块，直接清掉，别让它占盘。
    # 名字带 _part_ 前缀，既不会被 stale 检测当成"不属于当前计划的旧分块"，
    # 也不会被 _seg_usable 当成"已存在的分块"跳过。
    for n in os.listdir(seg_dir):
        if n.startswith("_part_"):
            try:
                os.remove(os.path.join(seg_dir, n))
            except OSError:
                pass
    new_scene_stamps = {}
    stale_idx = []
    for k, (f0, f1) in enumerate(plan):
        seg = os.path.join(seg_dir, "seg_%06d_%06d.mp4" % (f0, f1))
        planned.add(os.path.basename(seg))
        # ---- 先判断"这一段能不能原样复用"（两种模式口径不同）----
        # usable : 文件在、体积够、帧数对得上
        # same   : 复用之后画出来的东西还与当前输入一致（scene 模式靠逐段指纹）
        # known  : 有没有这个段的指纹记录（证明得了/证明不了）
        sst = None
        if chunk_mode == "scene":
            sidx = scene_bounds[k][0]
            sst = _scene_chunk_stamp(tl, script, scenes_path, sidx, f0, f1, crf, preset, engine)
            new_scene_stamps[os.path.basename(seg)] = sst
            usable = bool(resume) and _seg_usable(seg, int(f1) - int(f0))
            known = os.path.basename(seg) in scene_stamps
            same = usable and scene_stamps.get(os.path.basename(seg)) == sst
        else:
            usable = bool(resume) and _seg_usable(seg, int(f1) - int(f0))
            known = True
            same = usable
        if not same:
            stale_idx.append(k + 1)

        # ---- 这一轮到底渲不渲 ----
        if segments is not None and only_stale:
            want = (k in _sel_want) and (not same)
            why = "选中且过时" if want else ("选中但未过时" if k in _sel_want else "未选中")
        elif segments is not None:
            want = k in _sel_want
            why = "选中" if want else "未选中"
        elif only_stale:
            want = not same
            why = "过时" if want else "未过时"
        else:
            want = not same
            why = ""
        # --only-stale 的硬要求：证明不出来就停，别猜
        if only_stale and chunk_mode == "scene" and not known:
            raise SystemExit(
                "[--only-stale] 段 %d-%d（第 %d 段）没有指纹记录：\n"
                "  work/segments/_scene_stamps.json 里没有这一块，证明不了它是否过时。\n"
                "  要全量重渲用 --reset-segments；要按指纹自动跳过用 --resume。"
                % (f0, f1, k + 1))
        if not want:
            if segments is not None and not same:
                raise SystemExit(
                    "[--segments] 段 %d-%d（第 %d 段）本次不重渲，但它不可复用：\n"
                    "  %s\n"
                    "  三种改法：把它写进 --segments；去掉 --segments 让锚点自动判断；"
                    "或 --reset-segments 全量重来。"
                    % (f0, f1, k + 1,
                       "旧块不存在 / 帧数不符" if not usable else "本段输入变了（指纹不同）"))
            print("   skip 段 %d-%d（%s）" % (f0, f1, why or "本段输入未变"))
            continue
        if chunk_mode == "scene" and usable and sst is not None and why.startswith("选中"):
            print("   rerun 段 %d-%d（--segments 指定）" % (f0, f1))
        elif chunk_mode == "scene" and usable and sst is not None:
            print("   rerun 段 %d-%d（本段内容变了：%s -> %s）"
                  % (f0, f1, scene_stamps.get(os.path.basename(seg)), sst))
        if os.path.exists(seg):
            # 存在但本轮要重渲：删掉，别让它混进拼接。
            # 只有"不可用"才值得 WARN（半截/时长不符）；用户点名重渲是正常操作。
            if not usable:
                print("   [WARN] 段 %d-%d 已存在但帧数/时长对不上，重渲（%d 字节）"
                      % (f0, f1, os.path.getsize(seg)))
            try:
                os.remove(seg)
            except OSError:
                pass
        part = os.path.join(seg_dir, "_part_" + os.path.basename(seg))
        todo.append((tl_path, scenes_path, script_path, f0, f1, seg, crf, preset, part,
                     str(work)))
    if stale_idx and (segments is not None or only_stale):
        print("   过时段: %s" % ",".join(str(x) for x in stale_idx))
    if chunk_mode == "scene":
        try:
            with open(os.path.join(seg_dir, "_scene_stamps.json"), "w", encoding="utf-8") as fh:
                json.dump(new_scene_stamps, fh, ensure_ascii=False, indent=1)
        except OSError:
            pass

    # 旧计划留下的分块不会参与拼接，但会一直占盘：说出来，不静默
    stale = [n for n in os.listdir(seg_dir)
             if n.startswith("seg_") and n.endswith(".mp4") and n not in planned]
    if stale:
        print("   [WARN] 分块目录里有 %d 个不属于当前计划的旧文件（不会拼接，可手动删除）" % len(stale))

    if todo:
        import multiprocessing as mp
        from concurrent.futures import ProcessPoolExecutor
        ctx = mp.get_context("spawn")
        t0 = time.time()
        with ProcessPoolExecutor(max_workers=jobs, mp_context=ctx) as ex:
            futs = {ex.submit(_render_chunk_worker, a): a for a in todo}
            done = 0
            # 不能只「for fu in futs: fu.result()」：段平均耗时一旦超过锁的 stale_s，
            # 主线程在这段时间里完全阻塞、没有心跳，锁会被另一个进程判成陈旧并抢走。
            # 按心跳间隔轮询完成情况，每次醒来先续期再等。
            from concurrent.futures import FIRST_COMPLETED, wait as _cf_wait
            pending = set(futs)
            while pending:
                _touch_render_lock()
                finished, pending = _cf_wait(pending, timeout=_lock_heartbeat_s(),
                                             return_when=FIRST_COMPLETED)
                for fu in finished:
                    fu.result()
                    done += 1
                    print("   段完成 %d/%d  %.0fs" % (done, len(todo), time.time() - t0),
                          flush=True)

    # ---- 缺口检测 + 拼接 ----
    parts = []
    missing = []
    for (f0, f1) in plan:
        seg = os.path.join(seg_dir, "seg_%06d_%06d.mp4" % (f0, f1))
        if os.path.exists(seg) and os.path.getsize(seg) > 1024:
            parts.append(seg)
        else:
            missing.append((f0, f1))
    if missing:
        raise RuntimeError("分块缺口，不许拼接：%s" % missing[:5])
    silent = os.path.join(work, "silent.mp4")
    K.concat_segments(parts, silent, workdir=work)
    got = K.media_dur(silent)
    want = total_frames / float(tl["fps"])
    if abs(got - want) > 0.5:
        raise RuntimeError("拼接后时长 %.2fs != 预期 %.2fs" % (got, want))
    print("   silent.mp4 %.2fs（%.2f 帧当量）" % (got, got * float(tl["fps"])))
    return silent


def _web_style_payload(we, script, tl=None, work=None):
    """把风格包解析成 webengine 能吃的 __STYLE__ 载荷。

    style=None（legacy 项目 / 解析失败）时返回 None —— webengine 收到 None 连
    add_init_script 都不调，页面行为逐字节不变（这是兼容性硬要求）。
    """
    try:
        style_plan = resolve_style(script, work, verbose=False)
    # 必须连 SystemExit 一起接：resolve_style 在"没有设计/主题不过体检"时用 SystemExit
    # 报错（这是它向 CLI 报用法错误的方式），而 SystemExit 继承自 BaseException，
    # 只 catch Exception 接不住 —— web 页面会拿着半截载荷渲染，或者整个进程直接退出。
    except (Exception, SystemExit) as e:                    # noqa: BLE001
        print("   [WARN] web 风格包解析失败，页面用内置配色：%s" % e)
        return None
    if not style_plan or style_plan.get("legacy"):
        return None
    vp = (tl or {}).get("video") or {}
    try:
        return we.normalize_style(style_plan,
                                  width=int(vp.get("out_w") or K.W),
                                  height=int(vp.get("out_h") or K.H),
                                  fps=int((tl or {}).get("fps") or K.FPS))
    except Exception as e:                                  # noqa: BLE001
        # 载荷不合法要**说出来**：静默回落会让"换了风格但页面没变"变成一个谜。
        print("   [WARN] web 风格载荷不可用（%s），页面用内置配色" % e)
        return None


def _st_frames_web(tl, work, script, jobs=1, resume=True, deterministic=False):
    """浏览器逐帧渲染：交给 webengine.render_full（分块并行 + 断点续跑 + 缺口检测）。

    页面的 window.DURATION / window.FPS 是切块与校验的唯一真值来源：
    和 timeline.json 对不上就直接报错（十有八九是改了剧本没重新 layout）。
    把风格包与画幅/帧率一起注入页面（window.__STYLE__），页面颜色不再写死。
    """
    we = _opt_module("webengine",
                     "浏览器渲染需要 webengine.py（本技能 scripts/ 里自带；还需要 pip install playwright）")
    entry = _web_entry(script)
    silent = os.path.join(work, "silent.mp4")
    web = script.get("web") or {}
    style = _web_style_payload(we, script, tl, work)
    vp = tl.get("video") or {}
    canvas_w = int(vp.get("out_w") or K.W)
    canvas_h = int(vp.get("out_h") or K.H)
    if style is not None:
        print("   风格注入: %s（%dx%d @ %s fps）"
              % (style.get("style") or style.get("theme_id") or "custom",
                 canvas_w, canvas_h, tl.get("fps")))

    page_dur, page_fps = we.page_meta(entry, style=style,
                                      width=canvas_w, height=canvas_h,
                                      fps=int(tl["fps"]))
    if abs(float(page_fps) - float(tl["fps"])) > 1e-6:
        raise RuntimeError(
            "页面 FPS=%s 与 timeline fps=%s 不一致。浏览器逐帧渲染的帧号就是 f/FPS，"
            "两边必须同帧率：把页面里的 window.FPS 改成 %s（或重新 --stage layout 生成"
            "与页面一致的 timeline）。\n  %s"
            % (page_fps, tl["fps"], tl["fps"], _web_where(entry)))
    if abs(float(page_dur) - float(tl["total"])) > 0.05:
        raise RuntimeError(
            "页面 DURATION=%.3fs 与 timeline 总时长 %.3fs 不一致（差 %.3fs）。\n"
            "  页面里的时长必须等于 timeline.total；把页面里的 window.DURATION 改成 %.3f"
            "（跑过新的 --stage layout 之后，取 timeline.json 的 total）。\n  %s"
            % (float(page_dur), float(tl["total"]), abs(float(page_dur) - float(tl["total"])),
               float(tl["total"]), _web_where(entry)))

    try:
        out = we.render_full(entry, silent, float(tl["total"]),
                             workers=max(1, int(jobs)),
                             chunk_s=float(web.get("chunk_s", 30.0)),
                             resume=bool(resume),
                             crf=int(script.get("crf", 17)),
                             preset=str(script.get("preset", "slow")),
                             style=style, width=canvas_w, height=canvas_h,
                             fps=int(tl["fps"]),
                             # 页面的 random/时钟/光栅差异会让同一帧两次截图不同字节：
                             # 要跨会话字节级复现必须显式打开（同 WEBENGINE_DETERMINISTIC=1），
                             # 代价约 +22%/帧，所以不做默认。
                             deterministic=bool(deterministic),
                             # 长片渲染动辄几分钟：把渲染锁心跳注入 webengine 的
                             # 逐帧写循环，否则锁 mtime 超过 stale_s 会被第二个进程
                             # 判成陈旧锁抢走（两个 render 同时写同一个 work/）。
                             heartbeat=_touch_render_lock)
    except ValueError as e:
        # webengine 的断点续跑会比对块目录里的 _plan.json 指纹（页面/帧率/块长/crf/preset/画布），
        # 不一致就拒绝复用旧块。这里转成一行中文 + 可执行修法，别把 ValueError 的 traceback
        # 甩给用户（PIL 路线同类提示是 [断点续跑] …）。
        raise SystemExit(
            "[断点续跑] 浏览器渲染的分块计划已变化：%s\n"
            "  旧块是按上一版页面/参数渲的，直接复用会拼出错片。两种修法：\n"
            "    1) 删掉块目录后重渲：%s\n"
            "    2) 或加 --no-resume 重跑本阶段"
            % (e, os.path.join(str(work), "chunks"))) from e
    got = K.media_dur(str(out) if out else silent)
    want = float(tl["frames"]) / float(tl["fps"])
    if abs(got - want) > 0.5:
        raise RuntimeError("浏览器渲染时长 %.2fs != 预期 %.2fs（检查分块缺口/页面 DURATION）"
                           % (got, want))
    print("   silent.mp4 %.2fs（浏览器逐帧，%s→%s 分块）" % (got, page_dur, page_fps))
    return str(out) if out else silent


# ---------------------------------------------------------------- 合成 / 质检
def st_mux(silent, audio, out, script):
    print("== Mux")
    # 真峰目标可覆盖：默认 -1.5 dBTP 是**按横屏实测**定的（AAC 编码会再抬 ~0.9 dB）。
    # 竖屏/换配乐后叠加峰值会变：实测一部竖屏片 audio.wav 峰值 0.872（横屏 0.839），
    # 同样用 -1.5 目标，AAC 之后真峰报 -0.0 dBTP，G5 直接 fail。混音侧的 peak_guard
    # 只保证"不削波"，管不到编码后的真峰——这个参数就是给那条差距留的出口。
    # 只接受负数（>=0 没有物理意义，会把真峰目标推到满刻度）。
    tp = -1.5
    mux_cfg = script.get("mux") if isinstance(script.get("mux"), dict) else {}
    if mux_cfg.get("true_peak_db") is not None:
        try:
            tp = float(mux_cfg["true_peak_db"])
        except (TypeError, ValueError):
            raise SystemExit("[mux] film.json 的 mux.true_peak_db 必须是数字，收到 %r"
                             % (mux_cfg.get("true_peak_db"),)) from None
        if tp >= 0:
            raise SystemExit("[mux] mux.true_peak_db 必须 < 0（收到 %.2f）：真峰目标 >= 0 等于"
                             "放弃余量，AAC 编码后必然超标" % tp)
        print("   真峰目标: %.1f dBTP（film.json mux.true_peak_db）" % tp)
    K.mux(silent, audio, out, crf=int(script.get("crf", 18)),
          preset=script.get("preset", "medium"),
          target_tp=tp,
          reencode_video=bool(script.get("reencode_video", False)))
    print("   ->", out)
    return out


def _qa_gates(lg, rep, deep, tl, work):
    """把 qa_report / 深检的结论拆成逐条门禁记进账本（pass / fail / skipped）。

    为什么拆：只有一个"质检通过/失败"的总结论，读报告的人看不出"哪几项其实没执行"。
    这里每条都带实测值，skipped 必须写明"为什么没执行"。
    """
    pr = rep.get("probe") or {}
    streams = pr.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = pr.get("format") or {}
    # 容器门禁比对的是**交付规格**（timeline 里记的 video 块），不是引擎内部常量。
    # 没有 video 字段的 timeline -> 回落到 1920x1080。
    _vp = tl.get("video") or {}
    W = int(_vp.get("out_w") or K.W)
    H = int(_vp.get("out_h") or K.H)
    FPS = float(_vp.get("fps") or tl.get("fps") or K.FPS)

    # ---- G4 容器：分辨率 / 帧率 / 音轨 / 时长 ----
    try:
        rate = str(v.get("r_frame_rate") or "")
        num, _, den = rate.partition("/")
        got_fps = (float(num) / float(den or 1)) if num and den else 0.0
    except Exception:                                       # noqa: BLE001
        got_fps = 0.0
    dur = float(fmt.get("duration") or 0)
    want_dur = float(tl["frames"]) / float(tl["fps"])
    detail = "%sx%s@%.3g / %s%s / %.2fs" % (
        v.get("width"), v.get("height"), got_fps,
        ("h264" if v.get("codec_name") == "h264" else str(v.get("codec_name") or "?")),
        ("+aac" if a else "（无音轨）"),
        dur)
    ok4 = (v.get("width") == W and v.get("height") == H
           and abs(got_fps - float(FPS)) <= 0.05 and a is not None
           and abs(dur - want_dur) <= 0.5)
    (lg.ok if ok4 else lg.fail)("G4", "容器层（分辨率/帧率/音轨/时长）", detail)

    # ---- G5 响度 / 真峰 ----
    lo = rep.get("loudness") or {}
    if "I" in lo and "TP" in lo:
        i_l, tp = float(lo["I"]), float(lo["TP"])
        # 判据跟文档同口径：目标 -16 LUFS（references/audio.md「-16 LUFS ± 1」、
        # references/quality-gates.md「-16 ± 0.5」）。以前写的是 -19 ~ -12 —— 比文档宽 4 LU，
        # 于是 -18.6 与 -12.4 都记 pass，交付凭据上写「响度已达标」。而 -12.4 已经比目标高
        # 3.6 LU，人声发炸；-18.6 偏小 2.6 LU，整体偏闷。两档都属「没查到位却报通过」。
        # 分档：±1.0 是文档允许的外沿（fail 线）；±0.5 才是理想区（detail 里点名）。
        tp_ok = tp <= -1.0
        ok5 = (-17.0 <= i_l <= -15.0) and tp_ok
        _near = "" if abs(i_l + 16.0) <= 0.5 else "（目标 -16±0.5，偏 %.1f）" % (i_l + 16.0)
        (lg.ok if ok5 else lg.fail)("G5", "响度 / 真峰（-16 LUFS ± 1 / ≤ -1 dBTP）",
                                    "%.1f LUFS · %.1f dBTP%s" % (i_l, tp, _near))
    else:
        lg.skip("G5", "响度 / 真峰", "ebur128 没测到 %s" % ("I" if "I" not in lo else "TP"))

    # ---- G6 编码锐度比 ----
    q = rep.get("quality")
    if q and "ratio" in q:
        (lg.ok if q["ratio"] >= 0.85 else lg.fail)(
            "G6", "编码锐度比（文字发虚）", "%.3f（阈值 0.85）" % q["ratio"])
    else:
        why = "没装 cv2" if K._cv2() is None else "没有参考帧（scenes.py 缺失 / web 引擎）"
        lg.skip("G6", "编码锐度比（文字发虚）", why + "，本次没查")

    # ---- G7 字幕条数（静默丢字幕的唯一检查点）----
    srt = os.path.join(str(work), "sub.srt")
    got = 0
    if os.path.exists(srt):
        # with：读句柄必须显式关闭。Windows 上杀软扫描窗口里未关闭的句柄会短暂锁文件，
        # 紧接着 _finish_gates 里 gate 报告要写同一目录，偶发 PermissionError 会被记成
        # "QC 报告写入失败"，把一次成功的渲染说成交付失败。
        with open(srt, encoding="utf-8") as fh:
            got = len([b for b in fh.read().strip().split("\n\n") if b.strip()])
    want = len(tl["scenes"])
    if not os.path.exists(srt):
        # 文件根本没有：sub 阶段没跑过，记 skipped（skipped != 通过）。
        lg.skip("G7", "字幕条数 = 剧本句数", "没找到 sub.srt（sub 阶段没跑）")
    elif got == 0 and want > 0:
        # 文件在但是空的：这是"字幕全丢"，必须 fail。以前落到 else 记成 skipped，
        # 报告里写"没找到 sub.srt"——文件明明在，结论在撒谎。
        lg.fail("G7", "字幕条数 = 剧本句数", "sub.srt 存在但为空：0 / %d 条字幕" % want)
    else:
        (lg.ok if got == want else lg.fail)("G7", "字幕条数 = 剧本句数",
                                            "%d / %d" % (got, want))

    # ---- G8 黑帧 ----
    # G8 读结构化字段 black_segments（None=没执行 / >0=真检测到 / 0=干净）。
    # 以前靠 warnings 里有没有"黑帧"两个字来判断，于是"检测未执行"和"检测到 2 段"
    # 被同一个分支记成 skipped——真发现长黑帧也写不进 fail，门禁等于不存在。
    if "black_segments" not in rep:
        black_n = None
    else:
        black_n = rep.get("black_segments")
    # black_segments 是**读第三方产物**（qa_frames 报告）：旧版本/手改成 "0 段" 这类
    # 非数字值时，int() 会直接抛，让 st_qa 整个炸掉——而这里该记的是"判不了"。
    _bn = None
    if black_n is not None:
        try:
            _bn = int(black_n)
        except (TypeError, ValueError):
            _bn = None
    if black_n is None:
        lg.skip("G8", "首尾之外无长黑帧", "检测未执行（blackdetect 失败），本次没查")
    elif _bn is None:
        lg.skip("G8", "首尾之外无长黑帧",
                "black_segments 不是整数（%r）：本次判不了" % (black_n,))
    elif _bn > 0:
        lg.fail("G8", "首尾之外无长黑帧", "检测到 %d 段长黑帧" % _bn)
    else:
        lg.ok("G8", "首尾之外无长黑帧", "0 段")

    # ---- G10 词级时间戳：覆盖率 / 单调 / 末词偏差 ----
    _word_gate(lg, tl, work)

    # ---- G9 帧级深检（闪烁 / 空窗 / 音画同步）----
    if deep is None:
        lg.skip("G9", "帧级深检（闪烁/空窗/同步）", "没有 qa_frames.py，深检没执行")
    elif deep.get("_failed"):
        # 深检自身报错 = 没查成（不是通过）：如实记 skipped 并带上真实原因。
        lg.skip("G9", "帧级深检（闪烁/空窗/同步）", "深检没有执行：%s" % deep["_failed"])
    else:
        nf = len(deep.get("flicker") or [])
        nb = len(deep.get("black_windows") or [])
        ns = len(deep.get("sync") or [])
        si = deep.get("sync_info") if isinstance(deep.get("sync_info"), dict) else {}
        judged = si.get("judged")
        n_cues = int(si.get("cues") or 0)
        # qa_frames 在 cues 缺失/无 cue 时给出 judged=0 + blockers（为什么没判）；它比
        # “n_cues==0”优先：没有 cues 时旧逻辑落到 else 的「同步查了 0 条」并把 G9 记 pass。
        blockers = si.get("blockers") if isinstance(si.get("blockers"), list) else []
        # 子项状态要如实进 detail：同步一条都没判时绝不能写成「同步超差 0」冒充通过。
        if judged is None:
            sync_note = "同步未判（没有 sync_info）"
        elif blockers:
            sync_note = "同步未判（%s）" % blockers[0]
        elif n_cues > 0 and int(judged or 0) <= 0:
            sync_note = "同步未判（%d 条 cue 中 0 条可判定：缺 visual_at/events）" % n_cues
        else:
            sync_note = "同步实判 %s/%s 条" % (judged, n_cues) if n_cues else ("同步查了 %s 条" % judged)
        # 门禁要按 **deep.errors** 判（空窗/同步超差都在 errors 里）；flicker 候选按符号一致度降级。
        n_err = len([e for e in (deep.get("errors") or []) if e])
        w_list = [str(w) for w in (deep.get("warnings") or []) if w]
        warn_note = ""
        if w_list:
            # R-04 的教训：warnings 只 print 在终端、G9 detail / QC 报告不写 -> 交付凭据里看不到
            # 六段长静止与同步 0 条判定。这里把告警条数与摘要写进账本（完整清单见 deep.json）。
            brief = "；".join(w[:90] for w in w_list[:3])
            warn_note = "；deep 告警 %d 条（逐条见 work/qa/deep.json）：%s%s" % (
                len(w_list), brief, "…" if len(w_list) > 3 else "")
        ok9 = n_err == 0
        detail9 = "问题 %d 条（闪烁候选 %d 已按符号一致度分档）· 空窗 %d · 同步超差 %d（%s）" % (
            n_err, nf, nb, ns, sync_note) + warn_note
        sync_unjudged = bool(blockers) or (n_cues > 0 and int(judged or 0) <= 0) or judged is None
        if ok9 and sync_unjudged and os.environ.get("QA_REQUIRE_SYNC"):
            # 与 SKILL 的 QA_REQUIRE_SYNC 同义：要求"真的查过"，而不是"没报错"
            lg.fail("G9", "帧级深检（闪烁/空窗/同步超差）",
                    detail9 + "；QA_REQUIRE_SYNC=1 要求同步必须被判过")
        elif ok9 and sync_unjudged:
            # 没判不等于通过：深检的其余子项（闪烁/空窗）跑了，但同步没查 -> 整个 G9 记 skipped，
            # 不冒充 pass。要它 pass：给 cue 写数值 visual_at，或页面导出同名 events。
            lg.skip("G9", "帧级深检（闪烁/空窗/同步超差）",
                    detail9 + "；音画同步未判定 -> 本项按未查计（skipped != 通过）")
        else:
            (lg.ok if ok9 else lg.fail)("G9", "帧级深检（闪烁/空窗/同步超差）", detail9)


WORD_TAIL_MAX = 0.40          # 末词终点到句尾静音的上限（实测模板 0.07–0.12 s）
WORD_START_MAX = 0.20         # 句首到首词的上限（裁剪把开头静音切掉后通常 ≤ 0.05 s）
WORD_COVER_MIN = 0.45         # 词时长之和 / 句实测时长：中文有词间空隙，0.45 是"明显少了"的线


def _word_gate(lg, tl, work):
    """词级时间戳门禁。

    为什么值得单独一道闸：词级数据是"字幕按词折行 / cue 词锚点"的依据，
    但它来自一个**逆向接口**（edge-tts）。服务端一改，最可能的表现是"仍返回音频、
    但词事件为空或整体偏移"——不查就永远发现不了，而画面上只表现为字幕断行变丑。
    三档语义：没有启用 / 没有 words.json -> skipped（写明原因），不许冒充 pass。
    """
    wp = os.path.join(str(work), "words.json")
    if not tl.get("words"):
        lg.skip("G10", "词级时间戳（字幕断行/词锚点依据）",
                "本片未启用（film.json words=false 或 words.json 缺失）")
        return
    if not os.path.exists(wp):
        lg.skip("G10", "词级时间戳（字幕断行/词锚点依据）", "没有 words.json（跑 --stage tts 生成）")
        return
    try:
        wj = json.load(open(wp, encoding="utf-8"))
    except Exception as e:                                  # noqa: BLE001
        lg.fail("G10", "词级时间戳（字幕断行/词锚点依据）", "words.json 读不了：%s" % e)
        return
    lines = wj.get("lines") or {}
    empty = [lid for lid, r in lines.items() if not r.get("n")]
    n_words = sum(int(r.get("n") or 0) for r in lines.values())
    if not lines or n_words == 0:
        lg.skip("G10", "词级时间戳（字幕断行/词锚点依据）",
                "词事件为空（edge-tts 只回了音频；本次降级为等分/整句字幕）")
        return
    bad = []
    if empty:
        bad.append("%d 句没有词事件（%s）" % (len(empty), "、".join(empty[:4])))
    mono_bad = [lid for lid, r in lines.items() if not r.get("mono", True)]
    if mono_bad:
        bad.append("词偏移非单调：%s" % "、".join(mono_bad[:4]))
    tail_bad = [(lid, float(r.get("tail") or 0.0)) for lid, r in lines.items()
                if r.get("n") and float(r.get("tail") or 0.0) > WORD_TAIL_MAX]
    if tail_bad:
        bad.append("末词终点离句尾过远（>%.2fs）：%s"
                   % (WORD_TAIL_MAX, "、".join("%s %.2fs" % x for x in tail_bad[:3])))
    start_bad = [(lid, float(r.get("start") or 0.0)) for lid, r in lines.items()
                 if r.get("n") and float(r.get("start") or 0.0) > WORD_START_MAX]
    if start_bad:
        bad.append("首词起点离句首太远（>%.2fs）：%s"
                   % (WORD_START_MAX, "、".join("%s %.2fs" % x for x in start_bad[:3])))
    cover_bad = []
    for lid, r in lines.items():
        dur = float(r.get("dur") or 0.0)
        if not r.get("n") or dur <= 0:
            continue
        cov = float(r.get("covered") or 0.0) / dur
        if cov < WORD_COVER_MIN:
            cover_bad.append((lid, cov))
    if cover_bad:
        bad.append("词覆盖率过低（<%.0f%%）：%s"
                   % (WORD_COVER_MIN * 100,
                      "、".join("%s %.0f%%" % (l, c * 100) for l, c in cover_bad[:3])))
    tail_max = max([float(r.get("tail") or 0.0) for r in lines.values()] or [0.0])
    detail = "%d 句 / %d 词 · 末词偏差最大 %.2fs" % (len(lines), n_words, tail_max)
    if bad:
        lg.fail("G10", "词级时间戳（字幕断行/词锚点依据）", detail + "；" + "；".join(bad))
    else:
        lg.ok("G10", "词级时间戳（字幕断行/词锚点依据）", detail)


# ⚠ 阈值**只有一套**：权威定义在 qavmaf.py（VMAF_PASS=92 / VMAF_WARN=96，SSIM 仅诊断）。
# 这里刻意不设第二套常量——本仓库的规矩是"同一事实只能有一个权威值"。
# 真实标定（qavmaf 作者实测，参考帧含字幕与片头片尾淡入淡出）：
#   模板片 crf17 VMAF 97.24(pass) / crf30 95.74(pass+warning) / 二次编码坏片 29.45(fail)
# 想按片收紧或放宽就写 film.json 的 qa.vmaf.pass / qa.vmaf.warn，会透传给 qavmaf。
def _dump_text_layout(work, rep):
    """把 G13 的采集/判定结果落 qa/text_layout.json（PIL 与 web 两条分支共用）。"""
    if rep is None:
        return
    try:
        os.makedirs(os.path.join(str(work), "qa"), exist_ok=True)
        with open(os.path.join(str(work), "qa", "text_layout.json"), "w",
                  encoding="utf-8") as fh:
            json.dump(rep, fh, ensure_ascii=False, indent=1)
    except Exception:                                       # noqa: BLE001
        pass


# G13 的 web 分支采样步长（秒）。0.2 与 webengine CLI 的 textqa 默认一致：qa_text.js 的
# 「一闪而过」阈值是 0.6 s，步长必须明显小于它，否则每段文字最多被采到 1 个点，
# brief 判据永远不可能触发。长片按 0.5 s 采样（仍 < 0.6），避免上万个采样点把 QA 拖成小时。
QA_WEB_TEXT_STEP = 0.2
QA_WEB_TEXT_STEP_LONG = 0.5
QA_WEB_TEXT_LONG_S = 300.0


def _qa_text_layout_gate_web(lg, tl, work, script):
    """G13 的浏览器分支：调用 webengine.qa_text 对页面层文字做版式质检。

    为什么必须有这条分支：web 引擎的画面文字全在页面里，PIL 路线依赖的
    scenes.text_qa_start 采集钩子根本不存在。旧实现在 engine=web 时让 G13 恒
    skipped——交付报告里看起来像"没查"，实际是整条门禁对两条渲染路线中的一条完全
    失效。页面层已有 qa_text（重叠 / 出画 / 一闪而过 / 从没露面），这里直接复用，
    不另造第二套判据；映射口径：overlaps / offscreen -> fail；brief / never 记
    warning（与 webengine textqa 的 CLI 口径一致：四类都算缺陷，但 G13 的阻断只到
    前两类）。调用失败（缺 playwright / 浏览器起不来 / 页面没导出 qaText）-> skipped
    并写明原因——**不许**把"没查成"记成零缺陷的 pass。
    """
    gname = "版式文字冲突（压盖/越界）"
    we = _try_module("webengine")
    if we is None or not callable(getattr(we, "qa_text", None)):
        lg.skip("G13", gname,
                "web 引擎没有可调用的文字质检入口（缺 webengine.qa_text）：本片没查")
        print("   [WARN][G13] web 引擎没有可调用的文字质检入口——本片版式未检查（skipped != 通过）")
        return None
    try:
        entry = _web_entry(script)
    except SystemExit as e:                                 # noqa: BLE001
        lg.skip("G13", gname, "web 引擎找不到入口页面：%s" % e)
        return None
    vp = tl.get("video") or {}
    canvas_w = int(vp.get("out_w") or K.W)
    canvas_h = int(vp.get("out_h") or K.H)
    fps_v = float(vp.get("fps") or tl.get("fps") or K.FPS)
    total = float(tl.get("total") or 0.0)
    step = (QA_WEB_TEXT_STEP if total <= QA_WEB_TEXT_LONG_S
            else QA_WEB_TEXT_STEP_LONG)
    style = _web_style_payload(we, script, tl, work)
    try:
        rep_web = we.qa_text(entry, 0.0, total, step, style=style,
                             width=canvas_w, height=canvas_h, fps=fps_v)
    # 连 SystemExit 一起接：webengine 在"参数/页面契约不对"时用 SystemExit 报用法错，
    # 只 catch Exception 会让整个 qa 阶段直接退出，报告里连"这项没查成"都没有。
    except (Exception, SystemExit) as e:                    # noqa: BLE001
        lg.skip("G13", gname,
                "web 文字质检调用失败（%s: %s）：本片没查，skipped != 通过"
                % (type(e).__name__, str(e)[:200]))
        print("   [WARN][G13] web 文字质检调用失败（%s）：本片版式未检查" % type(e).__name__)
        return None
    overlaps = list(rep_web.get("overlaps") or [])
    offscreen = list(rep_web.get("offscreen") or [])
    brief = list(rep_web.get("brief") or [])
    never = list(rep_web.get("never") or [])
    detail = ("web 页面 %s 帧 / %s 段文字：重叠 %d / 出画 %d / 一闪而过 %d / 从没露面 %d"
              % (rep_web.get("frames"), rep_web.get("texts"), len(overlaps),
                 len(offscreen), len(brief), len(never)))
    for o in overlaps[:3]:
        print("   [FAIL][G13] 页面文字重叠 %.0f%%：%s @%.2fs" %
              (float(o.get("ratio") or 0) * 100, o.get("pair"), float(o.get("at") or 0)))
    for o in offscreen[:3]:
        print("   [FAIL][G13] 页面文字出画：%s 框=%s @%.2fs" %
              (o.get("el"), o.get("box"), float(o.get("at") or 0)))
    for w in brief[:5]:
        print("   [WARN][G13] 页面文字一闪而过 %.2fs：%s @%.2fs" %
              (float(w.get("dur") or 0), w.get("el"), float(w.get("at") or 0)))
    for w in never[:5]:
        print("   [WARN][G13] 页面文字从没露面：%s" % w)
    rep = dict(checked=int(rep_web.get("frames") or 0), boxes=int(rep_web.get("texts") or 0),
               errors=[], warnings=[], skipped=[], failed=[], web=rep_web)
    if overlaps or offscreen:
        rep["errors"] = (["文字重叠 %.0f%%：%s @%.2fs"
                          % (float(o.get("ratio") or 0) * 100, o.get("pair"),
                             float(o.get("at") or 0)) for o in overlaps[:10]]
                         + ["文字出画：%s 框=%s @%.2fs"
                            % (o.get("el"), o.get("box"), float(o.get("at") or 0))
                            for o in offscreen[:10]])
        lg.fail("G13", gname, detail + "；" + "；".join(rep["errors"][:3]))
    else:
        lg.ok("G13", gname, detail)
    rep["warnings"] = (["一闪而过 %.2fs：%s @%.2fs"
                        % (float(w.get("dur") or 0), w.get("el"), float(w.get("at") or 0))
                        for w in brief[:10]]
                       + ["从没露面：%s" % w for w in never[:10]])
    return rep


def _qa_text_layout_gate(lg, tl, work, scenes_mod, script, engine="pil"):
    """G13 版式文字冲突：任意两行字的落笔矩形是否相交 / 是否越出安全区。

    为什么这是一个**独立**门禁而不是塞进 G9：G9 看的是成片帧上的亮度/位移异常，
    "两行字叠在一起"在帧上只是"有一块更黑的字"，既不是闪烁也不是空窗——实测整片压字，
    G4..G12 全绿。这条与 qa_text_safe（只看字幕）互补：那个量字幕，这个量版式。

    engine=web 时走 _qa_text_layout_gate_web（页面层 webengine.qa_text）；PIL 路线才
    用 qatext.scan 重渲关键帧。两条分支都落 qa/text_layout.json，交付报告里同一条 G13。
    """
    if str(engine or "").lower() == "web":
        rep = _qa_text_layout_gate_web(lg, tl, work, script)
        _dump_text_layout(work, rep)
        return rep
    qx = _try_module("qatext")
    if qx is None:
        lg.skip("G13", "版式文字冲突（压盖/越界）", "没有 qatext.py（拷一份进来才能查版式）")
        return None
    if scenes_mod is None:
        lg.skip("G13", "版式文字冲突（压盖/越界）",
                "缺 scenes.py：没有文字框可采集（engine=%s）" % engine)
        return None
    if not hasattr(scenes_mod, "text_qa_start"):
        lg.skip("G13", "版式文字冲突（压盖/越界）",
                "scenes.py 是旧版（没有 text_qa_start 采集钩子），本片没查")
        return None
    # 门禁自身出错必须记 fail（G11/G12 都是这个口径）：裸抛会让 --stage qa 在写报告
    # 之前整个崩掉，报告里连"这项没查成"都没有。
    try:
        rep = qx.scan(tl, scenes_mod, script, safe=K.SAFE, sub_band=K.SUB_BAND)
        res = qx.gate_result(rep)
    except Exception as e:                                  # noqa: BLE001
        lg.fail("G13", "版式文字冲突（压盖/越界）", "门禁自身失败：%s" % e)
        print("   [FAIL][G13]", e)
        return None
    st, detail = res["status"], res["detail"]
    if st == "fail":
        lg.fail("G13", "版式文字冲突（压盖/越界）", detail)
        for e in (res.get("values") or {}).get("errors") or []:
            print("   [FAIL][G13]", e)
    elif st == "skipped":
        lg.skip("G13", "版式文字冲突（压盖/越界）", detail)
        # skipped 在交付报告里和 pass 长得像，这里必须额外喊一声：本片**没查**版式。
        print("   [WARN][G13] 版式冲突本次未检查（%s）——skipped != 通过" % detail)
        print("             想查：--scenes 指向新版 scenes.py（含 text_qa_start 采集钩子）")
    else:
        lg.ok("G13", "版式文字冲突（压盖/越界）", detail)
    for w in rep.get("warnings") or []:
        print("   [WARN][G13]", w)
    _dump_text_layout(work, rep)
    # ---- G21 屏幕文字真实性与可读性（advisory：数字可追溯/对比度/手机等效字号/遮挡）----
    # 与 G13 同一批关键帧，不重复渲染：直接把 audit 叠加进本次 scan 的输出。
    try:
        if callable(getattr(qx, "audit_scan", None)):
            _brief = _read_json_quiet(os.path.join(str(work), "intake.json")) or None
            # 没有 design/style 的调用方（故障注入、旧脚本、自写渲染器）会让 _theme_for 抛
            # SystemExit（BaseException 子类）；G21 是 advisory 体检，不能把 G13 一起拖崩。
            # 拿不到主题时退化为 theme=None（按默认墨色/黑背板判对比度），或由 audit 标 skipped。
            try:
                _theme = _theme_for(script, work)
            except SystemExit:
                _theme = None
            except Exception:                                   # noqa: BLE001
                _theme = None
            _a = qx.audit_scan(tl, scenes_mod, script, safe=K.SAFE, sub_band=K.SUB_BAND,
                               work=str(work), brief=_brief, theme=_theme)
            _ag = _a.get("gate") or {}
            _ast = str(_ag.get("status") or "skipped")
            _adetail = str(_ag.get("detail") or "")
            if _ast == "fail":
                lg.fail("G21", "屏幕文字真实性与可读性", _adetail,
                        extra={"remedy": "按 work/qa/text_audit.json 修数字出处/对比度/字号/遮挡；advisory 不阻断成片"})
            elif _ast == "skipped":
                lg.skip("G21", "屏幕文字真实性与可读性", _adetail or "未检查")
            else:
                lg.ok("G21", "屏幕文字真实性与可读性", _adetail)
            for _w in ((_a.get("audit") or {}).get("warnings") or [])[:6]:
                print("   [WARN][G21]", _w)
    except Exception as _e:                                  # noqa: BLE001
        lg.skip("G21", "屏幕文字真实性与可读性", "体检自身出错，本次没查成：%s" % _e)
        print("   [WARN][G21] 文字体检失败（advisory，不影响 G13）：", _e)
    return rep


def _qa_vmaf_gate(lg, film, tl, work, scenes_mod, script, mode=""):
    """全片 VMAF/SSIM 门禁：参考帧由场景函数实时渲染，与成片逐帧比较。

    为什么值得全片跑（用户明确要求"全片 + 阻断"）：锐度比只在 4 个时刻采样，
    能发现"整体发虚"，但发现不了"某 30 秒里字幕糊了 / 某段梯度出现色带"。
    VMAF 是唯一能覆盖整条时间轴的客观指标。

    三档语义：
      * 没有 qavmaf.py / 没有 scenes.py（web 引擎）/ 显式 mode=off -> skipped，写明原因；
      * 分数低于 pass 阈值 -> fail（阻断交付）；
      * 介于 pass 与 warn 之间 -> pass + warning（能出片，但建议降 CRF）。
    """
    qv = _try_module("qavmaf")
    if mode == "off":
        lg.skip("G11", "全片 VMAF / SSIM 画质", "本次显式关闭（--vmaf off 或 qa.vmaf.mode=off）")
        return None
    if qv is None:
        lg.skip("G11", "全片 VMAF / SSIM 画质", "没有 qavmaf.py（拷一份进来才能做全片画质门禁）")
        return None
    if scenes_mod is None:
        lg.skip("G11", "全片 VMAF / SSIM 画质",
                "web 引擎/缺 scenes.py：没有可重渲的参考帧（VMAF 参考帧必须来自场景函数）")
        return None
    cfg = ((script or {}).get("qa") or {}).get("vmaf") if isinstance((script or {}).get("qa"), dict) else {}
    cfg = cfg if isinstance(cfg, dict) else {}
    m = str(mode or cfg.get("mode") or "full")
    kw = {}
    for key, ckey in (("vmaf_pass", "pass"), ("vmaf_warn", "warn"),
                      ("ssim_pass", "ssim_pass"), ("ssim_warn", "ssim_warn")):
        if cfg.get(ckey) is not None:
            kw[key] = float(cfg[ckey])
    # 抽样步长：qavmaf.report 的正式参数名是 sample_step（schema 里也是这个名字）。
    # 不传的话 mode=sample 永远按 qavmaf 内部默认步长 5 抽样——用户写了 sample_step
    # 也毫无效果（"配置存在但没人读"正是最容易被忽略的那类静默缺陷）。
    if cfg.get("sample_step") is not None:
        kw["sample_step"] = max(1, int(cfg["sample_step"]))
    # 逐镜头的失败策略：warn（默认）/ fail / off。写错值不静默——qavmaf 会把它降级成
    # warn 并在 warnings 里说一句，但这里先提示，省得用户对着报告找原因。
    if cfg.get("per_shot") is not None:
        _sp = str(cfg["per_shot"]).strip().lower()
        if _sp not in ("warn", "fail", "off"):
            print("   [WARN][vmaf] qa.vmaf.per_shot=%r 不认识，按 warn 处理（可选 warn/fail/off）"
                  % (cfg["per_shot"],))
        kw["shot_policy"] = _sp
    if cfg.get("ssim") and isinstance(cfg["ssim"], dict):
        for key, ckey in (("ssim_pass", "pass"), ("ssim_warn", "warn")):
            if cfg["ssim"].get(ckey) is not None:
                kw[key] = float(cfg["ssim"][ckey])
    print("   [vmaf] 模式=%s（参考帧=场景函数实时渲染，不是成片抽帧）" % m)
    # qavmaf 是独立解析（它拿不到本进程的 script["_style"]），所以这里把
    # **冻结设计**一起传下去：参考帧必须与成片同源，否则 VMAF 会掉到个位数。
    # 实测未修前：design 片被解析成 tech-deep，VMAF 1.50、同源抽查 MAE=0.0384。
    script_for_vmaf = dict(script or {})
    dpath = os.path.join(str(work), "design.json")
    if "design" not in script_for_vmaf and os.path.exists(dpath):
        try:
            with open(dpath, encoding="utf-8") as fh:
                script_for_vmaf["design"] = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:        # noqa: BLE001
            print("   [WARN][vmaf] design.json 读不出来，参考帧可能不同源：%s" % e)
    try:
        res = qv.report(film, tl, scenes_mod, script_for_vmaf, mode=m,
                        out_json=os.path.join(str(work), "qa", "vmaf.json"), **kw)
    except Exception as e:                                  # noqa: BLE001
        lg.fail("G11", "全片 VMAF / SSIM 画质", "门禁自身失败：%s" % e)
        print("   [FAIL][vmaf]", e)
        return None
    gate = (res or {}).get("gate") or {}
    v = (res or {}).get("vmaf") or {}
    s = (res or {}).get("ssim") or {}
    bits = []
    if v.get("score") is not None:
        bits.append("VMAF %.2f" % float(v["score"]))
    if s.get("score") is not None:
        bits.append("SSIM %.4f" % float(s["score"]))
    bits.append("%s 帧" % ((res or {}).get("frames_compared") or 0))
    # 逐镜头结论进 detail：只有"全片 97.08"的交付摘要看不出某个镜头糊了。
    _ps = (res or {}).get("per_shot") or {}
    if _ps.get("worst"):
        bits.append("最差段 %s VMAF %.2f" % (str(_ps["worst"].get("id")),
                                            float(_ps["worst"].get("vmaf") or 0)))
    detail = " · ".join(bits)
    if (res or {}).get("elapsed_s") is not None:
        detail += " · 用时 %.1fs" % float(res["elapsed_s"])
    st = str(gate.get("status") or "skipped")
    _ps = (res or {}).get("per_shot") or {}
    if _ps.get("worst"):
        print("   [vmaf] 逐镜头（policy=%s）：%s"
              % (_ps.get("policy") or "warn", _ps.get("detail") or ""))
        for _s in _ps.get("shots") or []:
            if str(_s.get("status")) in ("fail", "warn"):
                print("   [%s][vmaf] 第 %d 段 %s（%.2f–%.2fs）：VMAF %.2f"
                      % ("FAIL" if _s.get("status") == "fail" else "WARN",
                         int(_s.get("i") or 0), _s.get("id"),
                         float(_s.get("start") or 0), float(_s.get("end") or 0),
                         float(_s.get("vmaf") or 0)))
    for w in (res or {}).get("warnings") or []:
        print("   [WARN][vmaf] %s" % w)
    for e in (res or {}).get("errors") or []:
        print("   [FAIL][vmaf] %s" % e)
    if st == "fail":
        lg.fail("G11", "全片 VMAF / SSIM 画质", detail + "；" + str(gate.get("detail") or ""))
    elif st == "skipped":
        lg.skip("G11", "全片 VMAF / SSIM 画质", str(gate.get("detail") or "本次没跑"))
    else:
        lg.ok("G11", "全片 VMAF / SSIM 画质", detail)
    print("   [vmaf] %s %s" % (st, detail))
    return res


# 实测标定（同一部模板片，29 s，faster-whisper small / CPU int8）：
#   干净成片：字符召回 0.828（专有名词 "DeepSeek 4.1 Flash" 被听成 DIXX/DeepSeek 变体，
#            4 段全对上、缺句 0）—— 这不是流水线坏了，是 ASR 对中英混排专名的正常误差。
#   所以默认线取 0.85 / 0.72：**低于 0.72 才说明"整句丢了/音轨跟剧本不是一套"**，
#   0.72–0.85 之间给 warning（仍然出片，但提示可能串了缓存）。
# 想更严就按片覆盖 film.json 的 qa.asr.recall_pass / recall_warn。
QA_ASR_RECALL_PASS = 0.85
QA_ASR_RECALL_WARN = 0.72


def _qa_asr_gate(lg, film, work, script, tl=None, cfg=None, skip=False):
    """ASR 回读门禁：把成片音轨转回文字，和剧本逐句对账。

    为什么值得：容器/响度/帧级质检都默认"音轨里念的就是剧本那几句"。TTS 缓存串了、
    换声线漏句、混音压没了、音轨是旧的——这些从波形和容器上都看不出来，只有转回
    文字对账才能发现。代价是每片多 4–6 s（small 模型，CPU），可关。
    """
    qa = cfg if isinstance(cfg, dict) else {}
    a = qa.get("asr") if isinstance(qa.get("asr"), dict) else {}
    if skip:
        # --qa-quick / --no-asr：迭代期跳过。**必须记 skipped 并写明原因**——
        # "没执行"不等于"通过"，交付前的完整 qa 才是凭据。
        lg.skip("G12", "ASR 回读（原稿 vs 成片旁白）",
                "本次显式跳过（--qa-quick / --no-asr）：迭代期快速 QA 不跑 ASR，交付前请重跑完整 qa")
        return None
    if a.get("enabled") is False:
        lg.skip("G12", "ASR 回读（原稿 vs 成片旁白）",
                "本次显式关闭（qa.asr.enabled=false）")
        return None
    qa_mod = _try_module("qaasr")
    if qa_mod is None:
        lg.skip("G12", "ASR 回读（原稿 vs 成片旁白）", "没有 qaasr.py（拷一份进来才能做回读）")
        return None
    kw = dict(recall_pass=QA_ASR_RECALL_PASS, recall_warn=QA_ASR_RECALL_WARN)
    if a.get("recall_pass") is not None:
        kw["recall_pass"] = float(a["recall_pass"])
    if a.get("recall_warn") is not None:
        kw["recall_warn"] = float(a["recall_warn"])
    if a.get("model"):
        kw["model_size"] = str(a["model"])
    print("   [asr] 回读成片音轨（模型 %s，CPU）" % (kw.get("model_size") or "small"))
    try:
        # 偏移判据的期望开口时刻由 qaasr 从 timeline.scenes[].words_abs 直接读（那是
        # TTS 自己报的首词绝对时刻）。这里**不**再传 work/words.json：它的 words[] 是
        # 段内相对时间，当绝对秒用会得到荒谬结论（实测过 -202s）。
        res = qa_mod.report(film, tl, script,
                            out_json=os.path.join(str(work), "qa", "asr.json"), **kw)
    except Exception as e:                                  # noqa: BLE001
        lg.fail("G12", "ASR 回读（原稿 vs 成片旁白）", "门禁自身失败：%s" % e)
        print("   [FAIL][asr]", e)
        return None
    gate = (res or {}).get("gate") or {}
    detail = "字符召回 %.3f（%s）" % (float((res or {}).get("recall") or 0.0),
                                  (res or {}).get("engine") or "-")
    if (res or {}).get("elapsed_s") is not None:
        detail += " · %.1fs" % float(res["elapsed_s"])
    for w in (res or {}).get("warnings") or []:
        print("   [WARN][asr] %s" % w)
    for e in (res or {}).get("errors") or []:
        print("   [FAIL][asr] %s" % e)
    st = str(gate.get("status") or "skipped")
    if st == "fail":
        lg.fail("G12", "ASR 回读（原稿 vs 成片旁白）", detail + "；" + str(gate.get("detail") or ""))
    elif st == "skipped":
        lg.skip("G12", "ASR 回读（原稿 vs 成片旁白）", str(gate.get("detail") or "本次没跑"))
    else:
        lg.ok("G12", "ASR 回读（原稿 vs 成片旁白）", detail)
    print("   [asr] %s %s" % (st, detail))
    return res


def st_qa(film, tl, work, scenes_mod=None, script=None, vmaf_mode="", asr_skip=False,
          engine="pil", platform=""):
    print("== QA")
    th = _theme_for(script, work) if script is not None else None
    shots, refs = [], []             # refs: [(frac 下标, PIL 原图)]
    fracs = (0.08, 0.3, 0.55, 0.78)
    ref_script = dict(script) if script is not None else None
    if ref_script is not None:
        # 参考帧必须和 frames 阶段用同一份 script（含 _total），否则 HUD 进度条等
        # 依赖 _total 的元素画得不一样，锐度比会把"渲染差异"当成"编码损失"。
        ref_script["_total"] = float(tl["total"])
    for k, frac in enumerate(fracs):
        sec = tl["total"] * frac
        p = os.path.join(work, "qa", "snap_%02d.png" % int(frac * 100))
        K.snap(film, sec, p)
        shots.append(p)
        # 参考帧：用场景函数重新渲染同一时刻，而不是拿成片自己抽的帧
        if scenes_mod is not None and ref_script is not None:
            idx = 0
            for i, s in enumerate(tl["scenes"]):
                if sec >= s["start"]:
                    idx = i
            s = tl["scenes"][idx]
            try:
                fr = scenes_mod.draw_frame(s, sec - s["start"], s["dur"], sec, ref_script,
                                           int(round(sec * tl["fps"])))
                _hold = ref_script.get("sub_max_hold")
                # 与 _render_range 同一判据：plate 模式下参考帧也不能画字幕，
                # 否则锐度比是拿「有字幕的参考帧」比「无字幕的成片」，会被字幕边缘拉偏。
                if not ref_script.get("_no_subs"):
                    fr = K.draw_subtitle(fr, K.sub_at(tl["scenes"], sec, _hold), theme=th,
                                         words=K.sub_words_at(tl["scenes"], sec, _hold),
                                         **_sub_kw(ref_script))
                refs.append((k, fr))
            except Exception as e:      # noqa: BLE001
                print("   [WARN] 参考帧渲染失败:", e)

    # 锐度比只跟"同一时刻"的参考帧比：某几张参考帧渲染失败时，不能拿别的时刻顶替
    ref_img, ref_sec = None, None
    if refs:
        k_ref = min(refs, key=lambda kn: abs(kn[0] - 2))[0]
        ref_img = dict(refs)[k_ref]
        ref_sec = tl["total"] * fracs[k_ref]
        print("   锐度参考帧: 场景函数重渲染 t=%.2fs（第 %d 张）" % (ref_sec, k_ref + 1))
    elif scenes_mod is None:
        print("   [WARN] 没有场景函数参考帧（web 引擎或 scenes.py 缺失），锐度比门禁本次跳过")
    _vq = tl.get("video") or {}
    rep = K.qa_report(film, expect_frames=tl["frames"], ref_img=ref_img,
                      ref_sec=ref_sec, expected_subtitles=len(tl["scenes"]),
                      notes=os.path.join(work, "sub.srt"), theme=th,
                      expect_w=int(_vq.get("out_w") or K.W),
                      expect_h=int(_vq.get("out_h") or K.H),
                      expect_fps=float(_vq.get("fps") or tl.get("fps") or K.FPS))
    pr = rep["probe"]
    f = pr.get("format", {})
    print("   时长 %.2fs  大小 %.1f MB  码率 %.2f Mbps" % (
        float(f.get("duration", 0)), int(f.get("size", 0)) / 1048576,
        int(f.get("bit_rate", 0)) / 1e6))
    print("   响度", rep["loudness"])
    q = rep.get("quality")
    if q:
        print("   锐度比 %.2f（参考帧=场景函数重渲染，不是成片抽帧）" % q["ratio"])
    elif ref_img is None and scenes_mod is None:
        print("   [WARN] 锐度比门禁未执行（没有参考帧）")
    # st_qa 是独立函数（也可被 --stage qa 单独调用），plan 从 script["_style"] 取；
    # 没挂上时按空 dict（= 模块默认字幕参数，与旧行为逐像素一致）。
    _plan = script.get("_style") if isinstance(script, dict) and isinstance(script.get("_style"), dict) else {}
    safe = K.qa_text_safe(tl["scenes"], **K.subtitle_kwargs(_plan))
    print("   字幕安全区:", "OK" if not safe else safe[:2])
    # 字幕安全区 / 缺字形若只 print、不进 qa_report 的 warnings，
    # CI、前端、任何只读 JSON 的人都**看不到**这两条（"门禁可以保守，但不能静默"）。
    # 所以它们进 warnings（仍是 warning 级，不阻断，但能被程序读到）。
    for _m in (safe or [])[:4]:
        rep["warnings"].append("字幕安全区: %s" % _m)
    _glyph = K.check_glyphs((script or {}).get("lines") or [])
    for _lid, _fld, _chars in (_glyph or [])[:4]:
        rep["warnings"].append("缺字形 %s.%s: %r（会显示为方块，改用矢量线条画）"
                               % (_lid, _fld, _chars))
    sheet = K.contact_sheet(shots, os.path.join(work, "qa", "sheet.png"))
    if sheet:
        print("   联系表:", sheet, "  <- 必须亲眼看")
    # ---- 帧级深检：单帧闪烁 / 画面空窗 / 音画同步 / 响度曲线 ----
    # 转场边界由设计决定：plan 里有 transition.dur 才生成窗口，拿不到就老行为。
    deep = _qa_deep(film, work, tl, script, theme=_theme_for(script, work),
                    transition_windows=_qa_transition_windows(tl, _plan))
    if deep:
        for w in deep.get("warnings") or []:
            print("   [WARN][deep]", w)
        for e in deep.get("errors") or []:
            print("   [FAIL][deep]", e)

    for w in rep["warnings"]:
        print("   [WARN]", w)
    errors = list(rep["errors"])
    if deep:
        errors += list(deep.get("errors") or [])
    if errors:
        print("   [FAIL]")
        for e in errors:
            print("     -", e)
    else:
        print("   [PASS] 质检通过")
    lg = _gate()
    if lg is not None:
        _qa_gates(lg, rep, deep, tl, work)
        # G19/G20：首帧/钩子 + 运动健康/冻结×有声（P0-3，advisory：只告警不阻断）
        _qa_motion_gates(lg, deep, tl)
        # G18：声明式变更校验（P0-5）——只有调用方显式给了 --expect-* 才执行，
        # 否则记 skipped 并写明“未声明变更”；产物 work/qa/changecheck.json。
        _qa_change_gate(lg, tl, work, script)
        # G22：切缝丢词 advisory（对照 TTS 词级时间戳与 ASR 片段文本）；无词级数据记 skipped。
        _qa_seam_word_gate(lg, tl, work)
        # 全片 VMAF/SSIM 放在最后跑：它最贵（约 1.2× 实时），前面有 fail 时可省下这十分钟。

        _qa_text_layout_gate(lg, tl, work, scenes_mod, script, engine=engine)
        _qa_beat_gate(lg, tl, work, script)
        _qa_duration_gate(lg, tl, script)
        _qa_vmaf_gate(lg, film, tl, work, scenes_mod, script, mode=vmaf_mode)
        _qa_llm_cost_gate(lg, work, tl, script,
                          routing_path=getattr(st_qa, "_llm_routing", ""),
                          cache_min=getattr(st_qa, "_llm_cache_min", None),
                          output_budget=getattr(st_qa, "_llm_output_budget", None))
        # G17 平台交付规格：读取显式 --platform / film.json.platform / work/intake.json 的推断平台，
        # 用 probe 实测宽高与时长真正执行 platforms.check_delivery；无平台/未确认项记 skipped。
        _qa_platform_gate(lg, rep, tl, script, work, platform=platform)
        # ASR 回读最便宜（模板片 6 s），放最后跑：前面已经 fail 的片没必要再花这 6 秒。
        _qa_asr_gate(lg, film, work, script, tl, cfg=((script or {}).get("qa") or {}),
                     skip=bool(asr_skip))
    return errors


def _read_json_quiet(path):
    """读 JSON，读不到/坏文件返回 None（用于"有没有上次的记录"这类不影响主流程的判断）。"""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:                                       # noqa: BLE001
        return None


def _qa_llm_cost_gate(lg, work, tl, script=None, routing_path="", cache_min=None,
                      output_budget=None):
    """G16 LLM 成本门禁：按 work/llm-cost.jsonl 判"便宜是不是真的"。

    为什么放在这里、而不是脚本里自动记账：这条产线的代码**不调用 LLM**，真正的
    推理发生在会话里的 agent 回合。所以账本只能由 agent 自己写（llmroute.py --record），
    本函数负责**审计**：可缓存前缀占比、加权命中率、本可规则却调模型、输出预算、
    旧内容记录。判据与阈值都在 llmroute.py 里（唯一真源），这里只做接线与记账。

    三档语义照抄其它门禁：pass / fail / skipped（没账本 = 没查，**不是通过**）。
    fail 是 advisory：不阻断成片（见 gates.ADVISORY_GATES），但报告里必须给修复建议。
    """
    lr = _try_module("llmroute")
    if lr is None:
        lg.skip("G16", "LLM 成本（能力档位 / 缓存命中 / 输出预算）",
                "没有 llmroute.py（拷一份进 scripts/ 才能判成本）")
        return None
    content_hash = str(getattr(lg, "content_hash", "") or "")
    try:
        routing = lr.load_routing(routing_path or "")
        res = lr.gate(str(work), content_hash,
                      duration_s=(float(tl.get("total") or 0) if isinstance(tl, dict) else None),
                      routing=routing,
                      overrides={"cacheHitMin": cache_min, "outputBudgetBase": output_budget})
    except Exception as e:                                  # noqa: BLE001
        # 门禁自身出错必须记 fail（G11/G12 同一口径）：裸抛会让 --stage qa 连报告都写不出，
        # 而"成本检查崩了"被静默当成通过，正是本模块最该防的那类假绿。
        lg.fail("G16", "LLM 成本（能力档位 / 缓存命中 / 输出预算）", "门禁自身失败：%s" % e)
        print("   [FAIL][G16]", e)
        return None
    status = res.get("status")
    title = "LLM 成本（能力档位 / 缓存命中 / 输出预算）"
    detail = str(res.get("detail") or "")
    if status == "pass":
        lg.ok("G16", title, detail)
    elif status == "fail":
        lg.fail("G16", title, detail)
        print("   [WARN][G16] 成本门禁未达标（advisory：不阻断成片，但交付前该修）：", detail)
        for f in res.get("fixes") or []:
            print("       修复建议:", f)
    else:
        lg.skip("G16", title, detail)
    # 摘要给 QC 报告渲染"成本修复建议"小节（gates.render_report 读 gates.json 的 llmCost）
    lg.llm_cost = dict(status=status, detail=detail, metrics=res.get("metrics") or {},
                       fixes=res.get("fixes") or [],
                       thresholds=res.get("thresholds") or {},
                       durationSec=res.get("durationSec"), records=res.get("records"))
    return res


def _qa_platform_gate(lg, rep, tl, script, work, platform=""):
    """G17 平台交付规格：按实测成片执行 platforms.check_delivery（单一真源）。

    平台来源：显式 --platform > film.json.platform > work/intake.json 的推断值。
    三档口径：fail（尺寸/比例/时长超限或未知平台）-> lg.fail；有未确认项（时长未知 /
    时长上限未核对 / 尺寸未知）或无平台（n/a）-> lg.skip；否则 lg.ok（规格来源与安全区
    提醒仍写进 detail 与 work/platform.json / gates.json 的 platform 块）。
    """
    title = "平台交付规格（画幅 / 比例 / 时长 / 安全区经验值）"
    pc = _try_module("platformcheck")
    if pc is None:
        lg.skip("G17", title, "没有 platformcheck.py（平台交付规格没查，skipped != 通过）")
        return None
    pr = (rep or {}).get("probe") or {}
    streams = pr.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {}) or {}
    fmt = pr.get("format") or {}
    width, height = v.get("width"), v.get("height")
    dur_raw = fmt.get("duration")
    try:
        duration = float(dur_raw) if dur_raw is not None else None
    except (TypeError, ValueError):
        duration = None
    if duration is not None and duration <= 0:
        duration = None
    try:
        intake = pc.load_intake(work)
    except Exception:                                   # noqa: BLE001
        intake = None
    try:
        resolved = pc.resolve_platform(explicit=platform, film=script, intake=intake)
    except ValueError as e:
        _film_raw = str((script or {}).get("platform") or "").strip() if isinstance(script, dict) else ""
        _raw = str(platform or "").strip() or _film_raw
        _origin = (pc.ORIGIN_EXPLICIT if str(platform or "").strip() else
                   (pc.ORIGIN_FILM if _film_raw else pc.ORIGIN_INTAKE))
        block = pc.invalid_block(str(e), raw=_raw, origin=_origin)
    else:
        if resolved.get("id") is None:
            block = pc.no_platform_block(resolved)
        else:
            safe, sub, lsize = (tuple(getattr(K, "SAFE", ())) or None,
                                tuple(getattr(K, "SUB_BAND", ())) or None,
                                (int(getattr(K, "W", 0)), int(getattr(K, "H", 0))))
            try:
                block = pc.check(resolved["id"], resolved=resolved,
                                 width=width, height=height, duration_s=duration,
                                 duration_source=("probe" if duration is not None else "unknown"),
                                 size_source="probe",
                                 layout_safe=safe, layout_sub_band=sub, layout_size=lsize)
            except Exception as e:                      # noqa: BLE001
                lg.fail("G17", title, "门禁自身失败：%s" % e)
                print("   [FAIL][G17]", e)
                return None
    lg.platform = dict(block)
    try:
        pc.write_artifact(work, block)
    except Exception as e:                              # noqa: BLE001
        print("   [WARN] work/platform.json 没写成（报告仍由 gates.json 承载）：%s" % e)
    status = block.get("status")
    detail = str(block.get("detail") or "")
    if status == "fail":
        lg.fail("G17", title, detail)
        print("   [FAIL][G17] " + detail)
    elif status == "pass":
        lg.ok("G17", title, detail)
        print("   [platform] " + detail)
    else:
        lg.skip("G17", title, detail)
        print("   [WARN][G17] %s（skipped != 通过）" % detail)
    return block


def _qa_transition_windows(tl, plan):
    """设计里的转场窗口 [(t0, t1), ...]；拿不到返回 None（= 不降级，旧行为）。

    为什么窗口在 render.py 算而不是让 qa_frames 自己推：只有这里同时握着
    "每个场景的起点" 和 "设计里 transition.dur"。qa_frames 只看成片像素，
    它不知道场景从哪开始；让它去猜时间轴等于在门禁里复制一份时间轴逻辑，
    两份一旦不同步就是下一条假红/假绿。窗口只覆盖转场本身（start -> start+dur），
    不额外放宽：放宽会把转场之后真正的单帧闪烁一起吞进"结构"里。
    """
    if not isinstance(plan, dict):
        return None
    lang = plan.get("language")
    tr = lang.get("transition") if isinstance(lang, dict) else None
    if not isinstance(tr, dict):
        return None
    try:
        dur = float(tr.get("dur") or 0.0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(dur) or dur <= 0.0:
        return None                     # 硬切（dur=0）没有过渡带，不降级任何候选
    out = []
    for s in (tl or {}).get("scenes") or []:
        try:
            st0 = float(s.get("start") or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(st0):
            continue
        out.append((st0, st0 + dur))
    return out or None


def _qa_theme_luma_max(theme):
    """从主题里取空窗阈值（0–1）；取不到/非法返回 None（交给 qa_frames 的默认值）。

    为什么必须传：designkit 对暗色主题推导 luma_max=0.030 并写进 theme，QC 报告也照它
    打印"空窗阈值 luma_max=0.030"，但 qa_frames 内部写死 0.045。同一份报告两个口径，
    暗底片（逐帧均值 0.039–0.053）会被判"画面空窗"，逼着人把整片提亮重渲。这里是
    唯一该决定阈值的地方——报告里印的和判据用的必须是同一个数。
    """
    try:
        v = float(((theme or {}).get("qa") or {}).get("luma_max"))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _qa_deep(film, work, tl, script, theme=None, transition_windows=None):
    """调用 qa_frames.py 做帧级/时间轴级深检；没有这个模块就跳过（不阻断）。"""
    qf = _try_module("qa_frames")
    if qf is None:
        print("   [deep] 没有 qa_frames.py，跳过帧级深检")
        return None
    qa_dir = os.path.join(work, "qa")
    os.makedirs(qa_dir, exist_ok=True)
    cues_path = os.path.join(work, "cues.json")
    luma_max = _qa_theme_luma_max(theme)
    if luma_max is not None:
        print("   [deep] 空窗阈值取自主题：luma_max=%.3f" % luma_max)
    # 成片渲染器无条件在片头 0.5s 淡入、片尾 0.8s 淡出（见 _render_range 里的 fade 逻辑）：
    # 连续淡变本身会触发闪烁二阶差分候选，但它是结构不是缺陷。qa_frames 的黑帧检测
    # 已跳过 HEAD_SKIP/TAIL_SKIP，闪烁检测却只认设计转场窗口；这里把这两个已知窗口一起
    # 交给转场降级。窗口内仍受 agree 门槛约束，且只降级为 warning（记 flicker_transition），
    # 不修改 FLICKER_THRESH；代价是片头/片尾窗口内真实单帧闪也会被降级，需要人工复核 warning。
    _fade_windows = [(0.0, 0.5)]
    try:
        _total = float(tl.get("total") or 0.0)
    except (TypeError, ValueError):
        _total = 0.0
    if _total > 0.8:
        _fade_windows.append((max(0.0, _total - 0.8), _total))
    transition_windows = list(transition_windows or []) + _fade_windows
    # 旧版 qa_frames 不认 transition_windows：盲传会抛 TypeError，被下面的通用 except
    # 记成 _failed，G9 就从"降级了 N 条"退化成"深检没执行"——比误报更糟。
    _tw_kw = {}
    try:
        _params = inspect.signature(qf.report).parameters
    except (TypeError, ValueError):
        _params = {}
    if transition_windows:
        if "transition_windows" in _params:
            _tw_kw["transition_windows"] = transition_windows
        else:
            print("   [deep] qa_frames.py 不认 transition_windows（旧版），转场边界不参与降级")
    # 镜头切点（硬切/过渡起点 = timeline 各场景 start）：切点前后两帧结构不同，
    # 8x8 块的二阶差分必然产生孤立尖峰。素材线会把 shot_cuts.json 传给 --shots，
    # 但 PIL 线此前没传，导致 15.005s 这类硬切边界被 G9 判成“单帧闪烁”而整集失败
    # （2026-12-28 真实 3 集 bilibili 渲染 ep01 暴露）。这里把 timeline 切点交给
    # qa_frames 的既有降级通道：只降级为 warning 并单独记 flicker_shot_cut，
    # 不改阈值、不掩盖真正的单帧闪烁。
    _shots = []
    for _s in (tl or {}).get("scenes") or []:
        try:
            _st = float(_s.get("start") or 0.0)
        except (TypeError, ValueError):
            continue
        if math.isfinite(_st) and _st > 0.0:
            _shots.append(round(_st, 3))
    if _shots and "shots_json" in _params:
        _tw_kw["shots_json"] = {"shots": sorted(set(_shots))}
    try:
        deep = qf.report(film, cues_json=cues_path if os.path.exists(cues_path) else None,
                         expect_duration=float(tl["total"]),
                         out_json=os.path.join(qa_dir, "deep.json"),
                         out_png=os.path.join(qa_dir, "deep.png"),
                         luma_max=luma_max, **_tw_kw)
    except Exception as e:                                  # noqa: BLE001
        # 不能只打印就 return None：G9 的 skipped 文案会把"qa_frames 缺失"与"深检自己炸了"
        # 混成同一句，报告里看不出真实的失败原因（例如 0 帧解码、坏文件）。
        print("   [WARN][deep] 帧级深检失败（不影响成片）:", e)
        return {"_failed": "%s: %s" % (type(e).__name__, e)}
    print("   [deep] 闪烁 %d / 空窗 %d / 同步超差 %d  -> %s"
          % (len(deep.get("flicker") or []), len(deep.get("black_windows") or []),
             len(deep.get("sync") or []), os.path.join(qa_dir, "deep.json")))
    return deep


# ---------------------------------------------------------------- 母版预览
def _lint_srt(work, tl):
    """字幕可读性 lint（sublint.py）：行宽 / 字每秒 / 时长 / 重叠。

    为什么放在 sub 阶段而不是 qa：这是**零帧成本**的判据（只读 sub.srt），在渲染前就能
    拦住"16 个字只有 0.9 秒"这类成片里根本来不及读的问题；等 QA 才发现时已经花了整片
    渲染时间。结果同时落 work/sub-lint.json，供 QC 报告与独立评审引用。
    """
    path = os.path.join(work, "sub.srt")
    if not os.path.exists(path):
        return []
    try:
        import sublint as SL
        with open(path, encoding="utf-8", errors="replace") as fh:
            cues = SL.parse_srt(fh.read())
        # 竖屏一行放不下 16 字：按 timeline 的画布高宽判，与 layoutkit profile 同源。
        portrait = int(tl.get("h") or 0) > int(tl.get("w") or 0)
        rows = SL.lint_cues(cues, max_chars=(12 if portrait else 16))
    except Exception as e:                                  # noqa: BLE001
        print("   [WARN] 字幕可读性 lint 没跑成：%s" % e)
        return []
    out = os.path.join(work, "sub-lint.json")
    try:
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(dict(cues=len(cues), issues=rows), fh, ensure_ascii=False, indent=1)
    except OSError:
        pass
    errs = [r for r in rows if r.get("level") == "error"]
    warns = [r for r in rows if r.get("level") == "warn"]
    if errs:
        print("   [WARN] 字幕可读性 %d error / %d warn（改 sub 文本或时长；详见 %s）"
              % (len(errs), len(warns), out))
        for r in errs[:5]:
            print("      #%s %s：%s" % (r.get("cue"), r.get("code"), r.get("message")))
    elif warns:
        print("   [note] 字幕可读性 %d warn -> %s" % (len(warns), out))
    return rows


def _warn_answers_note(warn_payload):
    """reviewscore.check_warn_answers 的结果 -> 一句人读结论（三档：pass/skip/fail）。

    为什么单独抽出来：旧代码用「if warn_payload.get("ok"):」两分法，而 reviewscore
    的三档里 skip 的 ok 是 None（"没查"，见 _verdict_ok），会掉进 else 打成
    "未答复 0 条 / 无效 0 条"——把"没查"伪装成"查了没问题"。这里按 verdict 显式分支，
    并把 skip 原因 / 上游失败数 / 未答复数一起写出来。
    条数一律取 payload 里的去重 counts（warnings / unanswered / invalid / source）；
    **不读** warns_doc：它可能是裸数组（老格式），warns_doc.get("warnings") 会
    AttributeError，把"清单格式不同"误报成"答复校验失败"。
    """
    if not isinstance(warn_payload, dict):
        return "告警答复校验没有结果（payload=%r）" % (warn_payload,)
    wc = warn_payload.get("counts") or {}
    checked = int(wc.get("warnings", warn_payload.get("checked_warnings") or 0))
    unanswered = int(wc.get("unanswered", 0))
    invalid = int(wc.get("invalid", 0))
    source = int(wc.get("source", 0))
    verdict = str(warn_payload.get("verdict") or "").strip().lower()
    if verdict == "pass":
        return "warning 已逐条答复（%d 条）" % checked
    if verdict == "skip":
        note = ("warning 答复本次**没查**：%s"
                % (warn_payload.get("skip_reason") or "没有可答复对象"))
        print("   [note]", note)
        return note
    # verdict 不是 pass/skip：按 fail 处理并给出可分项的数字；未答复的具体条目也打印
    # （最多 5 条），别只给一个总数。不认识的 verdict 不能当 pass，也不能当 skip。
    if verdict and verdict != "fail":
        print("   [WARN] 未知 verdict=%r，按失败口径处理" % (verdict,))
    note = ("warning 收口失败：上游清单失败 %d 项 / 未答复 %d 条 / 无效 %d 条"
            % (source, unanswered, invalid))
    for it in (warn_payload.get("unanswered_details")
               or warn_payload.get("unanswered") or [])[:5]:
        print("   [WARN] 未答复:", it.get("code") if isinstance(it, dict) else it)
    return note


def st_review(tl, work, script, out_mp4, report_path=""):
    """独立终检评审包：--stage review -> work/review/（PACKET.md / packet.json / 帧 / 联系表）。

    为什么从**成片**抽帧而不是重渲：重渲出来的是"引擎还能画成这样"，评审要看的是
    "交付出去的那一版长什么样"。两者在缩放（lanczos）、编码、混合音频上都可能不同。
    所以只有在成片缺失时才降级，并在包里明确标 frameSource=render（或直接拒绝）。

    产物：
      work/review/frames/<段号>_<enter|settle>.png   逐镜两张
      work/review/_sheet.png                          联系表（每行一段，左 enter 右 settle）
      work/review/packet.json                         机器可读清单（含指纹、门禁摘要）
      work/review/PACKET.md                           评审者入口（清单 + 输出格式）
    """
    print("== Review packet")
    import reviewkit as RK
    import reviewpacket as RP
    fps = int(tl.get("fps") or 30)
    if not os.path.exists(out_mp4):
        raise SystemExit("[review] 没有成片 %s：评审包必须对着**交付的那一版**生成。\n"
                         "  先跑 --stage mux --out %s（review 读的就是同一个 --out）。"
                         % (out_mp4, out_mp4))
    marks = ((tl.get("review") or {}).get("marks") if isinstance(tl.get("review"), dict) else None)
    if not marks:
        marks = RK.review_marks(tl)["marks"]
        print("   [note] timeline 里没有 review 块（旧时间轴），本次按 scenes 现算；"
              "重跑 --stage layout 会把它写进 timeline.json")

    outdir = os.path.join(work, "review")
    fdir = os.path.join(outdir, "frames")
    os.makedirs(fdir, exist_ok=True)
    # ---- 来源指纹：成片换了就整目录作废重新抽帧（P0）----
    # 帧名 = 段号_id_enter/settle_秒数。改章节号、改卡片文案都不改秒数 -> 文件名不变，
    # 旧实现只判 os.path.exists 就直接复用，于是评审包整包是上一版的画面，评审者照着
    # 错帧写结论（实测发生：帧 mtime 09:23，被评审的 mp4 已经是 10:17 的那一版）。
    src_meta = dict(mp4=os.path.abspath(str(out_mp4)),
                    size=int(os.path.getsize(out_mp4)),
                    mtime=round(float(os.path.getmtime(out_mp4)), 3),
                    frames=len(marks) * 2)
    src_path = os.path.join(outdir, "_source.json")
    prev_src = _read_json_quiet(src_path)
    reuse = bool(prev_src) and all(prev_src.get(k) == src_meta[k] for k in ("mp4", "size", "mtime"))
    if not reuse:
        if prev_src:
            print("   [review] 成片变了（size/mtime 与上次不同），作废旧验收帧重抽")
        try:
            for name in os.listdir(fdir):
                if name.endswith(".png"):
                    os.remove(os.path.join(fdir, name))
        except OSError:
            pass
        try:
            with open(src_path, "w", encoding="utf-8") as fh:
                json.dump(src_meta, fh, ensure_ascii=False, indent=1)
        except OSError:
            pass
    else:
        print("   [review] 复用验收帧（成片未变）")
    made, missing = [], []
    for i, m in enumerate(marks):
        sid = str(m.get("id") or ("s%02d" % i))
        sid_safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in sid)
        for kind in ("enter", "settle"):
            sec = float(m.get(kind + "_s") if m.get(kind + "_s") is not None
                        else (m.get(kind, 0) / float(fps)))
            p = os.path.join(fdir, "%02d_%s_%s_%05.2fs.png" % (i, sid_safe, kind, sec))
            if os.path.exists(p):
                made.append(p)
                continue
            # -ss 放在 -i 之前 = 快速定位（关键帧 + 解码到目标帧），比解码全片快得多。
            # -frames:v 1 只要一帧；-y 覆盖旧图（帧号变了要重出）。
            cmd = [K.FFMPEG, "-y", "-v", "error", "-ss", "%.4f" % sec, "-i", str(out_mp4),
                   "-frames:v", "1", p]
            try:
                # 与 K._run 同口径：抽一帧不该无限等（坏成片会让 review 阶段挂死）
                r = subprocess.run(cmd, capture_output=True, timeout=FRAME_EXTRACT_TIMEOUT_S)
            except Exception as e:                          # noqa: BLE001
                missing.append("%s %s: %s" % (sid, kind, e))
                continue
            if r.returncode != 0 or not os.path.exists(p):
                err = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
                missing.append("%s %s: %s" % (sid, kind, (err[-1] if err else "ffmpeg 失败")))
                continue
            made.append(p)
    total_want = len(marks) * 2
    print("   逐镜验收帧: %d/%d 张 -> %s" % (len(made), total_want, fdir))
    # ---- P0-6：附加证据帧（beat：场景起点后 0.3s；seam：切点 ±0.2/±0.1/0s 接缝条）----
    # 旧 enter/settle 口径不变（total_want/ready 判定仍只看它们）；附加帧供证据包挂
    # scenes[].beat 与 visual.seams.cuts[].frames，缺帧时 evidencepack 如实标 exists=false。
    _extra_secs = []
    try:
        for bm in (RK.beat_marks(tl).get("marks") or []):
            _extra_secs.append(("%02d_%s_beat_%05.2fs.png" % (
                int(bm.get("index") or 0),
                "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(bm.get("id") or "s")),
                float(bm.get("beat_s") or 0.0)), float(bm.get("beat_s") or 0.0)))
        _sm = RK.seam_marks(tl)
        for _cut in (_sm.get("cuts") or [])[:6]:
            for _fr in (_cut.get("frames") or []):
                _sec = float(_fr.get("sec") or 0.0)
                _extra_secs.append(("seam_%02d_%05.2fs.png" % (int(_cut.get("cut") or 0), _sec), _sec))
    except Exception as _e:                                  # noqa: BLE001
        print("   [WARN] 附加证据帧计划失败（不影响 enter/settle）：%s" % _e)
    _extra_n = 0
    for _name, _sec in _extra_secs:
        if _sec < 0 or _sec > float(tl.get("total") or 0.0):
            continue
        _p = os.path.join(fdir, _name)
        if os.path.exists(_p):
            continue
        try:
            _r = subprocess.run([K.FFMPEG, "-y", "-v", "error", "-ss", "%.4f" % _sec,
                                 "-i", str(out_mp4), "-frames:v", "1", _p],
                                capture_output=True, timeout=FRAME_EXTRACT_TIMEOUT_S)
            if _r.returncode == 0 and os.path.exists(_p):
                _extra_n += 1
        except Exception:                                   # noqa: BLE001
            continue
    if _extra_secs:
        print("   附加证据帧（beat/seam）: +%d 张（计划 %d）-> %s" % (_extra_n, len(_extra_secs), fdir))
    if missing:
        print("   [WARN] 这些帧没抽出来（评审包里会少证据）：")
        for x in missing[:6]:
            print("      -", x)

    sheet = None
    if made:
        cols = 2 if len(made) <= 8 else 4
        sheet = K.contact_sheet(made, os.path.join(outdir, "_sheet.png"),
                                cols=cols, thumb_w=420)
        print("   联系表:", sheet)

    # ---- 门禁摘要：从 work/gates.json 读，而不是让评审去猜 ----
    gsum = {}
    gj = os.path.join(work, "gates.json")
    try:
        gjd = json.load(open(gj, encoding="utf-8")) if os.path.exists(gj) else {}
    except Exception as e:                                  # noqa: BLE001
        gjd = {}
        print("   [WARN] gates.json 读不了（门禁摘要会缺）：%s" % e)
    # 评审包的门禁摘要只列**机器质检门禁**：R1 由本回执的评分结果派生、signoff 是后续
    # 人工签核、stale/proposal 随阶段重跑变化，把它们写进包的快照会在刷新 R1 后自相矛盾
    # （PACKET 记「R1 fail 83.0」而权威 QC 已 pass 85.6），也会让包内容随签核漂移使回执过期。
    items = [x for x in (gjd.get("items") or [])
             if isinstance(x, dict) and str(x.get("id") or "") not in ("R1", "signoff", "stale", "proposal")]
    if items:
        cnt = {"pass": 0, "fail": 0, "skipped": 0}
        for x in items:
            st = str(x.get("status") or "")
            if st in cnt:
                cnt[st] += 1
        gsum = {"pass": cnt["pass"], "fail": cnt["fail"], "skipped": cnt["skipped"],
                "failItems": ["%s %s" % (x.get("id"), x.get("detail") or "")
                              for x in items if x.get("status") == "fail"],
                "skipItems": ["%s %s" % (x.get("id"), x.get("detail") or "")
                              for x in items if x.get("status") == "skipped"]}
    else:
        print("   [note] 没有 gates.json：评审包里的门禁摘要会缺（先跑 --stage qa）")

    # 报告路径由调用方用 _report_path() 算好传进来：那个函数是**唯一**的落点来源，
    # 这里再拼一次就让"报告落在 --out 旁边"这条承诺有两个实现（selfcheck 第 40 条盯着）。
    rep = report_path or ""
    _ev_extra = None
    try:
        import evidencepack as _EP0
        _ev_extra = _EP0.build(work=work)
    except Exception as _e:                              # noqa: BLE001
        print("   [WARN] 证据包生成失败（不影响评审包）：%s" % _e)
    manifest = RP.packet_manifest(
        title=str(script.get("title") or ""),
        content_hash=(_LEDGER.content_hash if _LEDGER is not None else ""),
        duration_s=float(tl.get("total") or 0.0),
        fps=fps, frames=int(tl.get("frames") or 0),
        frame_source="mp4", marks=marks, gates_summary=gsum,
        artifacts=[os.path.relpath(x, outdir) if os.path.isabs(x) else x for x in made][:40],
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        budget_limit=getattr(RP, "DEFAULT_BUDGET", None),
        unverified=[],
        evidence=_ev_extra,
    )
    pj = os.path.join(outdir, "packet.json")
    md = os.path.join(outdir, "PACKET.md")
    brief = os.path.join(outdir, "REVIEWER-BRIEF.md")
    # 幂等：同一份成片 + 同一机器门禁状态重跑 review 阶段（例如评分通过后刷新 R1）时，
    # 不再重写 packet/PACKET/BRIEF（否则仅一个 generatedAt 时间戳就让评审回执的
    # bundleSha256 失效，刚通过的回执又变 stale，被迫多评一轮）。已有包与本次内容一致
    # 就沿用旧的 generatedAt/字节。
    prev_packet = _read_json_quiet(pj) or {}
    same_core = False
    if isinstance(prev_packet, dict):
        _a = dict(manifest); _b = dict(prev_packet)
        _a.pop("generatedAt", None); _b.pop("generatedAt", None)
        same_core = (_a == _b)
    if same_core:
        manifest = prev_packet
        print("   [review] 评审包内容未变：复用 packet.json / PACKET.md（不重写时间戳）")
    else:
        with open(pj, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=1)
        with open(md, "w", encoding="utf-8") as fh:
            fh.write(RP.packet_markdown(
                manifest,
                report_path=(os.path.relpath(rep, outdir) if os.path.exists(rep) else ""),
                sheet_path=(os.path.relpath(sheet, outdir) if sheet else ""),
                frames_dir="frames"))
        try:
            import reviewbrief as RB
            with open(brief, "w", encoding="utf-8") as fh:
                fh.write(RB.brief_markdown(manifest))
            print("   任务单:", brief, "（评审范围 + 5 问 + 时限，派评审时直接发它）")
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] REVIEWER-BRIEF.md 写不出来：%s" % e)
    print("   评审包:", md)
    print("   清单  :", pj)
    # 结构化审片证据包（只读收集原产物，仅新增 work/review/EVIDENCE.json/.md）；失败不阻断评审包生成。
    try:
        import evidencepack as _EP
        _ev = _EP.build(work=work)
        print("   证据包:", os.path.join(outdir, "EVIDENCE.json"), "（state=%s）" % _ev.get("state"))
    except Exception as _e:                              # noqa: BLE001
        print("   [WARN] 证据包生成失败（不影响评审包）：%s" % _e)
    # ---- 评审回执复算（reviewscore.py）----
    # 独立评审最容易腐化的地方是"模型自己给的分数/结论直接当真"。这里只做一件事：
    # 如果评审已经把回执写成 work/review/REVIEW.json，就按固定权重**复算**一遍，
    # 并把它自填的 weighted_score / passed / blocking_issue_count 与复算值逐项比对。
    # 不一致就报出来（REVIEW_*_MISMATCH），并在 gates 里说明"评审自证不一致"。
    # 没有回执时明确打印 skipped——没评审 ≠ 评审通过。
    score_json = os.path.join(outdir, "SCORE.json")
    receipt = os.path.join(outdir, "REVIEW.json")
    score_note = "未评审（没有 work/review/REVIEW.json）：复算本次 skipped"
    score_payload = None
    auto_prepared = False
    if not os.path.exists(receipt):
        # 评审包刚生成/刷新完就顺手发放带 loop 绑定的回执模板：以前要人工补跑 reviewloop prepare，
        # 漏掉后各个只读入口只能看到 no-receipt。prepare 只写模板与证据包，不评分。
        try:
            import reviewloop as RL
            _prep = RL.prepare(work=work, out=out_mp4)
            auto_prepared = bool(_prep.get("ok"))
            if auto_prepared:
                score_note = ("第 %s 轮回执模板已发放（%s）：待独立评审填写后运行 reviewloop.py score"
                              % (_prep.get("round"), os.path.join(work, "review", "REVIEW.json")))
                print("   回执模板:", os.path.join(work, "review", "REVIEW.json"),
                      "（round %s，待评审填写）" % _prep.get("round"))
            else:
                score_note = "回执模板发放失败：%s" % _prep.get("message")
                print("   [WARN]", score_note)
        except Exception as e:                              # noqa: BLE001
            score_note = "回执模板发放失败：%s" % e
            print("   [WARN]", score_note)
    if (not auto_prepared) and os.path.exists(receipt):
        try:
            import reviewscore as RS
            with open(receipt, encoding="utf-8") as fh:
                payload = json.load(fh)
            # 模板判据与 reviewloop.score 同口径（空模板守卫）：读**解包后的 body**，且只把
            # carried is True 的种子 issues 视为“还没作答”——第 2 轮模板自带种子问题，
            # 旧判据 `issues 非空 = 已填写` 会把它送进 RL.score → RECEIPT_TEMPLATE_UNSCORED
            # → 被当成评分不通过记 R1 fail。
            _body0 = payload
            if isinstance(payload, dict) and "dimensions" not in payload and isinstance(payload.get("review"), dict):
                _body0 = payload["review"]
            _dims0 = _body0.get("dimensions") if isinstance(_body0, dict) and isinstance(_body0.get("dimensions"), dict) else {}
            _issues0 = _body0.get("issues") if isinstance(_body0, dict) and isinstance(_body0.get("issues"), list) else []
            _seeded_only0 = all(isinstance(it, dict) and it.get("carried") is True for it in _issues0)
            _is_template = (isinstance(_body0, dict) and not isinstance(_body0.get("claimed"), dict)
                            and _seeded_only0
                            and all((not isinstance(v, dict)) or v.get("score") is None for v in _dims0.values()))
            use_loop = os.path.exists(os.path.join(outdir, "LOOP.json")) \
                or (isinstance(payload, dict) and isinstance(payload.get("loop"), dict))
            if _is_template:
                score_note = "回执模板已发放、尚未评分（评审者填写 dimensions/claimed 后再运行 score）"
                print("   [note]", score_note)
                score_payload = None
            elif use_loop:
                # 闭环回执经由 reviewloop 复算/归档/更新台账；SCORE.json 也由它写，防止这里用裸分数覆盖。
                # 若它拒绝（过期/未发放/已评后篡改），返回 passed=false；status 会提示 prepare 新一轮。
                import reviewloop as RL
                score_payload = RL.score(work=work)
                codes = score_payload.get("codes") or []
                if "RECEIPT_TEMPLATE_UNSCORED" in codes:
                    # 与 reviewloop 单一口径：未填写的模板（含第 2 轮的 carried 种子模板）不是
                    # “评分不通过”。RL.score 本身不写盘/不归档/不消耗轮次；这里也不改 R1、
                    # 不打印“不通过”、不覆盖 SCORE.json，只按模板待填提示。
                    score_payload = None
                    score_note = "回执模板已发放、尚未评分（评审者填写 dimensions/claimed 后再运行 score）"
                    print("   [note]", score_note)
                elif not score_payload.get("passed"):
                    score_note = "闭环复算不通过（%s 分，阻断 %s，codes=%s）-> %s" % (
                        score_payload.get("weighted_score"),
                        (score_payload.get("blocking") or ["无"])[:3], codes[:4], score_json)
                else:
                    score_note = "闭环复算通过（%s 分，轮 %s）-> %s" % (
                        score_payload.get("weighted_score"), score_payload.get("round"), score_json)
            else:
                score_payload = RS.evaluate(payload)
                with open(score_json, "w", encoding="utf-8") as fh:
                    json.dump(score_payload, fh, ensure_ascii=False, indent=1)
            if score_payload is not None:
                if score_payload.get("passed"):
                    score_note = "复算通过（%s 分，阻断 %d 条）-> %s" % (
                        score_payload.get("weighted_score"), len(score_payload.get("blocking") or []),
                        score_json)
                else:
                    score_note = "复算**不通过**（%s 分，阻断 %s）-> %s" % (
                        score_payload.get("weighted_score"),
                        (score_payload.get("blocking") or ["无"])[:3], score_json)
                print("   评审复算:", score_note)
        except Exception as e:                              # noqa: BLE001
            score_note = "评审回执读不了/复算失败：%s" % e
            print("   [WARN]", score_note)
    else:
        print("   [note]", score_note)
    # ---- warning 答复完整性（reviewscore.check_warn_answers）----
    # precheck/filmcheck 的 warning 过去没有任何机制强制回应，"已知风险没人处理"于是静默带进
    # 交付。这里要求：precheck --out 落盘的每条 warning，评审回执里都要有一条答复
    # （ACCEPTED_WITH_REASON / REVISED + evidence）。没有答复就明说"未答复 N 条"，
    # 而不是让 review 阶段看起来一切正常。
    warn_note = ""
    warn_payload = None
    pcheck = os.path.join(os.path.dirname(os.path.abspath(str(work))), "precheck.json")
    if not os.path.exists(pcheck):
        pcheck = os.path.join(str(work), "..", "precheck.json")
    answers = os.path.join(outdir, "ANSWERS.json")
    if os.path.exists(pcheck) and os.path.exists(answers):
        try:
            import reviewscore as RS
            with open(pcheck, encoding="utf-8") as fh:
                warns_doc = json.load(fh)
            with open(answers, encoding="utf-8") as fh:
                ans_doc = json.load(fh)
            warn_payload = RS.check_warn_answers(warns_doc, ans_doc)
            warn_note = _warn_answers_note(warn_payload)
            print("   告警答复:", warn_note)
        except Exception as e:                              # noqa: BLE001
            warn_note = "告警答复校验失败：%s" % e
            print("   [WARN]", warn_note)
    elif os.path.exists(pcheck):
        warn_note = ("precheck 有 warning 但缺 %s：本次**未答复**（没查 != 通过）"
                     % os.path.relpath(answers, outdir))
        print("   [note]", warn_note)
    else:
        warn_note = "没有 work/precheck.json：告警答复校验本次 skipped"
        print("   [note]", warn_note)
    # 这里不能用 ✓/✗：Windows 控制台代码页是 GBK，print 会 UnicodeEncodeError 直接把
    # 整个 stage 打崩（帧和清单都写好了，退出码却是异常）。终端输出只用 ASCII 安全字符。
    print("   下一步: 派一个**干净上下文**的 subagent，只给它 %s 与上面的清单；"
          "要求逐条给 通过/不通过/无法验证 + 帧号证据。" % outdir)

    # ---- 记账：R1 = 评审包是否完整生成（缺帧就是 fail，不是 warning）----
    lg = _gate()
    if lg is not None:
        if not made:
            lg.fail("R1", "独立终检评审包", "0 张逐镜帧抽出来（成片可能损坏或不是视频）")
        elif len(made) < total_want:
            lg.fail("R1", "独立终检评审包",
                    "%d/%d 张（缺 %d 张，评审会缺证据）" % (len(made), total_want,
                                                          total_want - len(made)))
        else:
            extra = ""
            if score_payload is not None:
                extra = "；评审回执已复算：%s（%s 分）" % (
                    "通过" if score_payload.get("passed") else "不通过",
                    score_payload.get("weighted_score"))
            if warn_note:
                extra += "；" + warn_note
            # 告警答复的结论要**跟着 R1 的记账走**：verdict=fail 时 R1 仍记 pass 的话，
            # "warning 没答复/答复不合规"就只留在 stdout 里，交付报告（gates.json /
            # QC-REPORT.md）看不到——那正是这条门禁要防的静默。skipped 同理：
            # 没查不等于通过，按仓库口径记 skipped（--strict-gates 能把它变成失败）。
            _wv = str((warn_payload or {}).get("verdict") or "").strip().lower() \
                if warn_payload is not None else ""
            if _wv == "fail":
                lg.fail("R1", "独立终检评审包",
                        "%d 段 x2 帧已产出，但 warning 收口失败：%s" % (len(marks), warn_note))
            elif _wv == "skip":
                lg.skip("R1", "独立终检评审包",
                        "%d 段 x2 帧已产出；warning 答复本次没查（skipped != 通过）：%s"
                        % (len(marks), warn_note))
            elif score_payload is not None and not score_payload.get("passed"):
                # 评审回执存在且**复算不通过**时，R1 必须记 fail。
                # 以前这里无条件 lg.ok，于是 R1 的 detail 写着"评审回执已复算：不通过（74 分）"、
                # 状态却是 pass：QC 报告结论行仍是"通过"，exit_errors 也没有它，
                # --strict-gates 同样不升级（它不是 skipped）。同一份交付凭据里
                # "通过"与"不通过"并存，机器可读的门禁矩阵把评审否决当通过。
                lg.fail("R1", "独立终检评审包",
                        "%d 段 x2 帧已产出，但评审复算**不通过**（%s 分）：按评审结论修，别签核"
                        % (len(marks), score_payload.get("weighted_score")))
            else:
                lg.ok("R1", "独立终检评审包",
                      "%d 段 x2 帧 + 清单 + 门禁摘要已产出（**要人/评审 agent 看过才算过**）%s"
                      % (len(marks), extra))
    return md


def _changecheck_cli(a):
    """把 render CLI 的 --expect-* / --changecheck-* 汇成 _qa_change_gate 可用的 dict（全空返回 None）。"""
    d = {}
    for k, src in (("expect_changed", "expect_changed"), ("expect_audio_changed", "expect_audio_changed"),
                   ("expect_removed", "expect_removed"), ("before", "changecheck_before"),
                   ("after", "changecheck_after")):
        v = getattr(a, src, "")
        if v:
            d[k] = v
    return d or None


def _qa_motion_gates(lg, deep, tl):
    """G19 首帧/钩子、G20 运动健康与冻结×有声（P0-3，advisory）。

    qa_frames.report 新字段缺失（旧模块/--no-motion/没有 deep）= skipped 并写明原因，
    不冒充通过。fail 只进报告（ADVISORY_GATES），不改变成片退出码。"""
    if not isinstance(deep, dict) or deep.get("_failed"):
        why = "帧级深检没执行：%s" % ((deep or {}).get("_failed") if isinstance(deep, dict) else "没有 deep 结果")
        lg.skip("G19", "首帧 / 前 2 秒钩子", why)
        lg.skip("G20", "运动健康 / 冻结×有声", why)
        return
    ff = deep.get("first_frame") or {}
    hk = deep.get("hook") or {}
    mh = deep.get("motion_health") or {}
    if isinstance(ff, dict) and isinstance(hk, dict) and (ff.get("judged") or hk.get("judged")):
        _ffs = str(ff.get("status") or "pass")
        _hks = str(hk.get("status") or "pass")
        _bad = _ffs in ("empty", "dark_open", "fail") or _hks in ("weak", "fail")
        _detail = "首帧 %s（%s）；钩子 %s（%s）" % (
            _ffs, ff.get("detail") or "-", _hks, hk.get("detail") or "-")
        if _bad:
            lg.fail("G19", "首帧 / 前 2 秒钩子", _detail,
                    extra={"remedy": "首帧不要空白/近黑，前 2 秒安排可见动作或信息钩子（见 references/frame-qa.md）"})
            print("   [WARN][G19]", _detail)
        elif _ffs == "skipped" or _hks == "skipped":
            lg.skip("G19", "首帧 / 前 2 秒钩子", _detail)
        else:
            lg.ok("G19", "首帧 / 前 2 秒钩子", _detail)
    else:
        lg.skip("G19", "首帧 / 前 2 秒钩子",
                "qa_frames 未返回 first_frame/hook（旧版或 --no-motion），本次没查")
    fa = deep.get("freeze_audio") or {}
    if isinstance(mh, dict) and mh.get("judged"):
        _strong = (fa or {}).get("strong") if isinstance(fa, dict) else None
        _allw = [str(x) for x in (deep.get("warnings") or [])]
        _mw = [w for w in _allw if ("运动健康" in w or "冻结" in w or "纯色闪" in w
                                    or "背景周期闪动" in w)]
        _md = ("均值 %.3f / 前5s峰 %.2f / 最长静止 %.2fs / 死时间 %.2fs / 硬切 %.1f/min%s"
               % (float(mh.get("mean_activity") or 0), float(mh.get("first_5s_peak") or 0),
                  float(mh.get("max_static_s") or 0), float(mh.get("dead_time_s") or 0),
                  float(mh.get("hard_cut_density_per_min") or 0),
                  " / flatFilm" if mh.get("flat_film") else ""))
        _bad = bool(mh.get("flat_film") or _strong or _mw)
        if _bad:
            if _mw:
                _md += "；" + "；".join(_mw[:3])
            lg.fail("G20", "运动健康 / 冻结×有声", _md,
                    extra={"remedy": "按 work/qa/deep.json 的 motion_health / freeze_audio / bg_cycle "
                                     "补运动、调 hold 或收敛整屏扫光层；advisory 不阻断成片"})
            for _w in _mw[:6]:
                print("   [WARN][G20]", _w)
            for _s in (_strong or [])[:4]:
                print("   [WARN][G20]", _s if isinstance(_s, str) else str(_s))
        else:
            lg.ok("G20", "运动健康 / 冻结×有声", _md)
    else:
        lg.skip("G20", "运动健康 / 冻结×有声",
                "qa_frames 未返回 motion_health（旧版或 --no-motion），本次没查")


def _qa_seam_word_gate(lg, tl, work):
    """G22 切缝丢词 advisory（P1-4/P1-10）：对照 TTS 词级时间戳与 ASR 片段文本。

    数据来源：timeline scenes[].words_abs + work/qa/asr.json 的 asr_segments；
    缺任何一方记 skipped 并写明原因（没查 != 通过）。fail 只进报告（advisory）。"""
    qa = _try_module("qaasr")
    if qa is None or not callable(getattr(qa, "cut_word_loss_at_seams", None)):
        lg.skip("G22", "切缝丢词（词级时间戳×ASR 片段）", "没有可用的 qaasr.cut_word_loss_at_seams")
        return
    ap = os.path.join(str(work), "qa", "asr.json")
    if not os.path.exists(ap):
        lg.skip("G22", "切缝丢词（词级时间戳×ASR 片段）", "没有 work/qa/asr.json（G12 ASR 回读未执行或关闭），本次没查")
        return
    try:
        with open(ap, encoding="utf-8") as fh:
            ar = json.load(fh)
        _res = qa.cut_word_loss_at_seams((tl or {}).get("scenes") or [], ar.get("asr_segments") or [])
    except Exception as e:                                  # noqa: BLE001
        lg.skip("G22", "切缝丢词（词级时间戳×ASR 片段）", "没查成（%s），skipped != 通过" % e)
        return
    if not _res.get("judged"):
        lg.skip("G22", "切缝丢词（词级时间戳×ASR 片段）", _res.get("reason") or "缺少词级/ASR 数据")
        return
    _ws = _res.get("warnings") or []
    _detail = ("%d 个切缝 / %d 条告警%s" % (len(_res.get("seams") or []), len(_ws),
               ("；" + "；".join(_ws[:2])) if _ws else ""))
    if _ws:
        lg.fail("G22", "切缝丢词（词级时间戳×ASR 片段）", _detail,
                extra={"remedy": "切缝落在词中间/切缝窗口召回低：调镜头边界或重排该句；advisory 不阻断成片"})
        for _w in _ws[:5]:
            print("   [WARN][G22]", _w)
    else:
        lg.ok("G22", "切缝丢词（词级时间戳×ASR 片段）", _detail)


def _qa_change_gate(lg, tl, work, script):
    """G18 声明式变更校验（P0-5）：验证“声明的改动确实发生、未声明区域没变”。

    配置来源：film.json 的 qa.changecheck：{before, expect_changed, expect_audio_changed,
    expect_removed, ssim_changed_max, ssim_unchanged_min, ...}；相对路径按剧本/工作目录解析。
    未声明（或没有 before）时记 skipped（未声明变更，不是通过）。"""
    cc = _try_module("changecheck")
    cfg = ((script or {}).get("qa") or {}).get("changecheck") if isinstance(script, dict) else None
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    _cli = getattr(st_qa, "_changecheck", None)
    if isinstance(_cli, dict):
        for _k, _v in _cli.items():
            if _v is not None and _v != "":
                cfg[_k] = _v
    if not isinstance(cfg, dict) or not cfg.get("before"):
        lg.skip("G18", "声明式变更校验（该变处变了/未声明处没变）",
                "未声明变更基线（qa.changecheck.before / --expect-*），本次没查")
        return None
    if cc is None:
        lg.skip("G18", "声明式变更校验", "没有 changecheck.py，本次没查")
        return None
    _base = os.path.dirname(os.path.abspath(script.get("_path") or "film.json")) if isinstance(script, dict) else "."
    def _p(x):
        return x if os.path.isabs(str(x)) else os.path.join(_base, str(x))
    _before = _p(cfg["before"])
    _after = _p(cfg.get("after") or os.path.join(str(work), "..", "out", "film.mp4"))
    if not os.path.exists(_after):
        _after = os.path.join(str(work), "film.mp4")
    try:
        res = cc.report(_before, _after,
                        expect_changed=cfg.get("expect_changed"),
                        expect_audio_changed=cfg.get("expect_audio_changed"),
                        expect_removed=cfg.get("expect_removed"),
                        out_json=os.path.join(str(work), "qa", "changecheck.json"))
    except Exception as _e:                                  # noqa: BLE001
        lg.skip("G18", "声明式变更校验", "校验没跑成（%s），skipped != 通过" % _e)
        return None
    _st = str(res.get("status") or "skipped")
    _detail = "；".join((res.get("errors") or [])[:3]) or ("声明项 %d 条" % len(res.get("checks") or []))
    if _st == "fail":
        lg.fail("G18", "声明式变更校验（该变处变了/未声明处没变）", _detail,
                extra={"remedy": "查看 work/qa/changecheck.json：改声明区间或重渲对应段落；advisory 不阻断成片"})
    elif _st == "skipped":
        lg.skip("G18", "声明式变更校验", _detail or "未执行")
    else:
        lg.ok("G18", "声明式变更校验（该变处变了/未声明处没变）", _detail)
    return res


def _qa_duration_gate(lg, tl, script):
    """G15 时长下限：成片实测时长有没有达到定稿时要求的「不少于 N 秒」。

    为什么必须是门禁而不是一行提示：intake 里用户明确回答过「不少于 3 分钟」，
    但这句话过去只在 layout 阶段 print 一行，删掉几句台词让成片掉到 2 分钟时，
    没有任何门禁会红 —— 交付凭据里也查不到这条要求（v3.1.0 补上）。

    三档口径：design 里没写 target_sec -> skipped（没提要求就不判）；
    达到了 -> pass（写明实测/下限）；不足 -> fail（差的秒数写进 detail，
    因为「差多少」决定是补一句还是重写整段）。
    容差 3%：TTS 时长本身有抖动，不让 1-2 秒的舍入把人卡死。
    """
    plan = (script or {}).get("_style")
    target = (plan or {}).get("target_sec") if isinstance(plan, dict) else None
    if target is None:
        # 没有下限要求 ≠ 没执行：记 pass 并在 detail 里写明 n/a。
        # 记 skipped 的话 --strict-gates 会把它当失败，于是「本来就没设下限」的片
        # 永远过不了强制门禁——与 G0 的 web_page 是同一类语义错误（v3.1.0 统一）。
        lg.ok("G15", "时长下限（brief 的「不少于」）",
              "n/a：design.structure.target_sec 未设，本片没有声明时长下限")
        return
    try:
        target = float(target)
    except (TypeError, ValueError):
        # 写了个非数字是**配置错误**，不是"没要求"：这条必须红，不能 n/a 掉。
        lg.fail("G15", "时长下限（brief 的「不少于」）",
                "design.structure.target_sec 不是数字：%r（改掉它或删掉这个字段）"
                % (target,))
        return
    total = float((tl or {}).get("total") or 0.0)
    floor = target * 0.97
    if total + 1e-6 < floor:
        lg.fail("G15", "时长下限（brief 的「不少于」）",
                "实测 %.2fs < 下限 %.2fs（要求不少于 %.0fs，差 %.1fs）：加内容，别拉白"
                % (total, floor, target, target - total))
        return
    lg.ok("G15", "时长下限（brief 的「不少于」）",
          "实测 %.2fs ≥ 下限 %.0fs（余量 %.1fs）" % (total, target, total - target))


def _qa_beat_gate(lg, tl, work, script):
    """G14 节拍网格：卡点片的 BPM 稳定度与 cue 落点是否真的贴在拍上。

    为什么单独一条：卡点错位不会让画面糊、也不会让响度不对——它只是"看着不对"，
    任何既有门禁都量不到。而它恰恰是卡点片最容易翻车的点：BGM 换了、剪辑重排了、
    bpm 手改过，beat_data.json 还是上一版，音效就整片偏半拍。

    三档口径（判的是**锚点**，不是"有没有音乐"）：
      * 没有 beat:/bar: 锚点         -> skipped（本片不做卡点，没有判定对象）
      * 有锚点但没有网格 / ok=false  -> fail（卡点片定不了拍，落点必然漂）
      * 网格有、但残差 > 30ms        -> fail（"等距"不成立，卡点必然漂）
      * 网格有、锚点对不上           -> fail（按声明值精确复算，容差 1 帧）
    """
    has_music = bool((_music_path(script or {}, work)))
    data = None
    bp = os.path.join(work, "beat_data.json")
    if os.path.exists(bp):
        try:
            with open(bp, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:                                       # noqa: BLE001
            data = None
    # 先读"本片到底有没有卡点锚点"。旧逻辑只看 has_music：score 路线也有 work/music.wav，
    # 没写任何 beat:/bar: 锚点时 G14 本来没有判定对象，却被往下判成 fail（把"没查"写成
    # "查了没过"）；单跑 --stage qa 时 beat_data.json 还不存在，同样会踩。
    anchors, cues_err = [], ""
    cues_p = os.path.join(work, "cues.json")
    if os.path.exists(cues_p):
        try:
            with open(cues_p, encoding="utf-8") as fh:
                cj = json.load(fh)
            anchors = [c for c in (cj.get("cues") or [])
                       if str(c.get("at") or "").startswith(("beat:", "bar:"))]
        except Exception as e:                                  # noqa: BLE001
            cues_err = str(e)
    if cues_err:
        lg.fail("G14", "节拍网格（卡点片 BPM/落点）",
                "cues.json 读不了（%s）：无法判断本片有没有卡点锚点" % cues_err)
        return
    if not anchors:
        why = "本片没有 beat:/bar: 锚点"
        if not has_music and not (data or {}).get("beats"):
            why = "没有音乐、也没有节拍网格"
        lg.skip("G14", "节拍网格（卡点片 BPM/落点）",
                why + "：G14 没有判定对象（非卡点片）")
        return
    if not data:
        lg.fail("G14", "节拍网格（卡点片 BPM/落点）",
                "有 %d 条卡点锚点但 work/beat_data.json 不存在（先跑 --stage beats）"
                % len(anchors))
        return
    if not data.get("ok"):
        lg.fail("G14", "节拍网格（卡点片 BPM/落点）",
                "没测出等距节拍：%s" % (data.get("why") or "未知"))
        return
    # 网格是不是当前这一版音乐的：旧网格判 pass 等于没判。
    music_fp = _file_fp(_music_path(script or {}, work))
    grid_fp = str(data.get("musicFp") or "")
    if music_fp and grid_fp != music_fp:
        lg.fail("G14", "节拍网格（卡点片 BPM/落点）",
                "work/beat_data.json 不是当前 music.wav 的网格（%s != %s）：先跑 --stage beats"
                % (grid_fp or "缺指纹", music_fp))
        return
    fps = float(tl.get("fps") or 30)
    resid = float(data.get("residualMs") or 0.0)
    if resid > 30.0:
        lg.fail("G14", "节拍网格（卡点片 BPM/落点）",
                "网格残差 %.1fms > 30ms（等距不成立，卡点会漂）" % resid)
        return
    # 锚点落点复算：与写入端**共用同一个函数**（filmkit.cue_time），不再各写一份解析。
    # 旧实现给 bar: 锚点留了 8.0 秒容差（beat: 却按 1 帧判），而写入端 cue_time 会把声明
    # 里的偏移（如 bar:3+0.1）算进落点：漏掉偏移只会差 0.1s，永远落不进 8s 容差；
    # 反过来，真的偏 5 秒也照样放过——这条判据当时基本不生效。
    bad = []
    try:
        beats = [float(b) for b in (data.get("beats") or [])]
    except (TypeError, ValueError):
        beats = []
    for c in anchors:
        at = str(c.get("at") or "")
        try:
            t = float(c.get("t") or 0.0)
        except (TypeError, ValueError):
            bad.append("%s 的落点 t 不是数字（%r）" % (at, c.get("t")))
            continue
        try:
            want = float(K.cue_time(at, beat_data=data))
        except (ValueError, TypeError) as e:
            bad.append("%s 解析不了（%s）" % (at, e))
            continue
        if abs(t - want) > 1.0 / fps:
            bad.append("%s 声明 %.3fs / 落点 %.3fs（差 %.0fms）"
                       % (at, want, t, (t - want) * 1000))
    if bad:
        lg.fail("G14", "节拍网格（卡点片 BPM/落点）",
                "%d 条卡点锚点对不上声明落点：%s" % (len(bad), "、".join(bad[:4])))
        return
    lg.ok("G14", "节拍网格（卡点片 BPM/落点）",
          "%.2f BPM，%d 拍，残差 %.1fms；%d 条卡点锚点全部在 1 帧内"
          % (float(data.get("bpm") or 0), len(beats), resid, len(anchors)))

def st_editlist(script, work, out_mp4=""):
    """剪辑交接清单 -> work/editlist.json + work/EDITLIST.md。

    只读 timeline/cues，不重渲。给要进剪辑软件再改一轮的人用：照表一刀刀剪，
    顺序与成片逐帧一致；对不上是表错了而不是成片错了（所以它也进交付证据）。
    """
    print("== Editlist")
    import editlist as EL
    jp, mp = EL.write(work, out_mp4=out_mp4,
                      title=str((script or {}).get("title") or ""))
    try:
        with open(jp, encoding="utf-8") as fh:
            n = len(json.load(fh).get("shots") or [])
    except Exception:                                      # noqa: BLE001
        n = 0
    print("   镜头 %d 个 -> %s" % (n, mp))
    return jp


def st_publish(film_path, work, out_mp4=""):
    """默认生成 B 站发布物料（封面 2 尺寸 PNG/JPG + 标题/简介/章节）-> <out_dir>/publish/。

    在 --stage all 出片并通过 QA 后调用；只读 film/timeline/design，不改成片。
    失败不阻断成片（返回 False 并打印 WARN），但状态机会提示补齐。
    """
    print("== Publish kit (Bilibili)")
    try:
        import publishkit as PK
        out_dir = os.path.join(os.path.dirname(os.path.abspath(out_mp4 or "")), "publish")
        cov = PK.make_cover(film_path, work, out_dir)
        kit = PK.make_kit(film_path, work, out_dir)
        print("   封面 %d 个文件；发布文案 %s（标题/要点/章节）"
              % (len(cov.get("files") or []), os.path.join(out_dir, "bilibili-publish.md")))
        print("   字体：" + " / ".join("%s=%s" % (k, os.path.basename(str(v))) for k, v in (cov.get("fonts") or {}).items()))
        try:
            with open(os.path.join(work, "publish.json"), "w", encoding="utf-8") as fh:
                json.dump({"ok": True, "output": out_dir, "cover": cov.get("files") or [],
                           "kit": kit.get("files") or [], "highlights": kit.get("highlights") or []},
                          fh, ensure_ascii=False, indent=2)
        except OSError:
            pass
        return True
    except Exception as exc:                                   # noqa: BLE001
        print("   [WARN] B 站发布物料生成失败（不影响成片）：%s: %s" % (type(exc).__name__, str(exc)[:200]))
        return False


def st_jianying(work, plate="", outdir=""):
    """剪映草稿导出（依赖可选；缺依赖降级为 draft_plan.json，并明确说明）。

    不收 script：草稿内容全由 timeline + design.json 的字号决定，剧本不参与；
    收一个用不到的参数会让调用方以为改剧本能影响草稿。
    """
    print("== JianYing")
    import jianying as JY
    tl_p = os.path.join(work, "timeline.json")
    with open(tl_p, encoding="utf-8") as fh:
        tl = json.load(fh)
    size = 46
    dp = os.path.join(work, "design.json")
    try:
        with open(dp, encoding="utf-8") as fh:
            size = int((((json.load(fh).get("visual") or {}).get("subtitle") or {})
                        .get("size")) or 46)
    except Exception:                                      # noqa: BLE001
        pass
    vq = tl.get("video") or {}
    canvas = (int(vq.get("out_w") or 1920), int(vq.get("out_h") or 1080))
    plan = JY.build_plan(tl, plate_path=plate, subtitle_size=size,
                         canvas=canvas, fps=int(tl.get("fps") or 30))
    target = outdir or os.path.join(work, "jianying")
    pj = JY.write_plan(plan, target)
    ok, msg = JY.export_draft(plan, target)
    print("   计划 %s（字幕 %d 条，%dpx -> %.4f 画布高）"
          % (pj, len(plan["texts"]), size, plan["subtitle_size_ratio"]))
    if ok:
        print("   剪映草稿:", msg)
    else:
        print("   [降级] 没写草稿：%s" % msg)
        print("          中间产物照出（draft_plan.json），装上依赖重跑即可：pip install pyJianYingDraft")
    return pj

def st_stills(tl, work, scenes_mod, script, specs=None):
    """只渲染若干关键帧 -> out/stills/*.png + 联系表。母版阶段必跑。

    specs: ["l01:3.0", ...] 或 [[id, t_local], ...]；缺省为每段中点各一张。
    """
    print("== Stills")
    script = dict(script)
    script["_total"] = tl["total"]
    script.setdefault("_style", resolve_style(script, work))
    # 手挑的帧落 adhoc/ 子目录：默认「每段中点一张」与 --stills 手挑的帧混在一起时，
    # 文件名只差一个时间戳（l08_003.0 vs l08_008.3），人工核对极易拿错版本 ——
    # 实测发生过两次「对着上上轮的旧图改画面」。
    adhoc = bool(specs)
    outdir = os.path.join(work, "stills", "adhoc") if adhoc else os.path.join(work, "stills")
    os.makedirs(outdir, exist_ok=True)
    if adhoc:
        print("   手挑静帧 -> %s（与每段中点的母版静帧分开，别混着看）" % outdir)
    by_id = {s["id"]: s for s in tl["scenes"]}
    if not specs:
        specs = [[s["id"], s["dur"] * 0.55] for s in tl["scenes"]]
    made = []
    for spec in specs:
        if isinstance(spec, str):
            sid, _, lt = spec.partition(":")
            lt = float(lt or 0.0)
        else:
            sid, lt = spec[0], float(spec[1])
        s = by_id.get(sid)
        if not s:
            print("   [skip] 没有这个场景:", sid)
            continue
        tg = s["start"] + float(lt)
        fr = scenes_mod.draw_frame(s, float(lt), s["dur"], tg, script,
                                   int(round(tg * tl["fps"])))
        if fr is None:
            raise RuntimeError("场景 %s 在 t=%.2fs 返回 None（draw_frame 必须返回 PIL.Image）"
                               % (sid, tg))
        if tuple(fr.size) != (K.W, K.H):
            raise RuntimeError("场景 %s 在 t=%.2fs 返回 %dx%d，期望 %dx%d（stills 与 FrameSink 一样严格）"
                               % (sid, tg, fr.size[0], fr.size[1], K.W, K.H))
        _hold = script.get("sub_max_hold")
        if not script.get("_no_subs"):
            fr = K.draw_subtitle(fr, K.sub_at(tl["scenes"], tg, _hold),
                                 theme=_theme_for(script),
                                 words=K.sub_words_at(tl["scenes"], tg, _hold),
                                 **_sub_kw(script))
        p = os.path.join(outdir, "%s_%05.1f.png" % (sid, float(lt)))
        fr.save(p)
        made.append(p)
    if made:
        cols = 6 if len(made) >= 6 else len(made)
        sheet = K.contact_sheet(made, os.path.join(outdir, "_sheet.png"), cols=cols, thumb_w=420)
        print("   %d 张静帧 -> %s" % (len(made), outdir))
        print("   联系表:", sheet, "  <- 必须亲眼看")
    return made


def _reload_ledger_from_disk(work, ledger):
    """把 work/gates.json 里已有的门禁条目搬回内存账本（accept 这类独立进程用）。

    只搬**内容指纹一致**的条目：指纹不同说明剧本/场景/引擎已经变过，那些结论属于
    上一版内容，搬进来等于拿旧结论冒充本版（比丢条目更糟）。搬不回来时明确说一句，
    让用户知道报告里的门禁矩阵为什么是空的（该重跑 --stage all）。
    """
    p = os.path.join(str(work), "gates.json")
    if not os.path.exists(p):
        return 0
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        print("   [WARN] 旧账本读不了（%s）：报告里只会有本次的条目" % e)
        return 0
    if not isinstance(d, dict):
        return 0
    if str(d.get("contentHash") or "") != str(getattr(ledger, "content_hash", "") or ""):
        print("   [WARN] 旧账本的内容指纹与当前不一致（剧本/场景/引擎改过），"
              "不搬旧门禁结论：交付前请重跑 --stage qa")
        return 0
    n = 0
    for it in d.get("items") or []:
        if not isinstance(it, dict) or not it.get("id"):
            continue
        try:
            ledger.add(str(it["id"]), str(it.get("title") or ""),
                       str(it.get("status") or ""), str(it.get("detail") or ""),
                       at=it.get("at"))
            n += 1
        except (ValueError, TypeError) as e:
            print("   [WARN] 旧账本条目 %r 搬不回来：%s" % (it.get("id"), e))
    for b in d.get("bypassed") or []:
        if isinstance(b, dict) and b.get("what"):
            ledger.bypassed.append(dict(what=str(b["what"]), why=str(b.get("why") or ""),
                                        at=float(b.get("at") or time.time())))
    # 非条目摘要（G17 平台块 / G16 成本摘要）也要随旧账本一起恢复：accept 等独立命令不跑 qa，
    # 只搬 items 会让报告里的平台专节与成本修复建议消失。仅在同指纹时走到这里。
    for attr, key in (("platform", "platform"), ("llm_cost", "llmCost")):
        old = d.get(key)
        if getattr(ledger, attr, None) is None and isinstance(old, dict):
            setattr(ledger, attr, dict(old))
    return n


def _report_path(a):
    """QC 报告的唯一落点：**站在成片旁边**（--out 的目录），不猜 work 的兄弟目录。

    accept 与 all/mux/qa 必须用同一个函数算路径：若前者用 dirname(abspath(work))/out/、
    后者用 dirname(abspath(out))，--out 指到任何非 out/ 的目录（deliver/、中文工作区/成品/…）
    时，签核更新的是另一份没人交付的文件，交付出去的那份仍是"未签核"——正好打穿
    "报告是交付凭据"这条承诺。
    """
    return os.path.join(os.path.dirname(os.path.abspath(str(a.out))), "QC-REPORT.md")


# 会写交付账本（work/gates.json + QC-REPORT.md）的阶段。中间产物阶段
# （tts/layout/cues/score/sfx/audio）只做自己的事，不去覆盖上一轮完整跑出来的
# 交付报告——否则 `--stage layout` 一次就会把「全片通过」的报告改写成「未判定」。
_PERSIST_STAGES = ("style", "frames", "mux", "qa", "stills", "review", "all", "accept")


def _finish_gates(a, persist=True):
    """一次运行收尾：落 gates.json + 写 QC-REPORT.md（在成片旁边）+ 统一退出码。

    persist=False：只打印本次门禁汇总与退出码，不动磁盘上的交付账本（中间阶段用）。
    """
    lg = _LEDGER
    if lg is None:
        return 0
    # 独立 stage（--stage style/frames/mux/stills）只带自己那几条门禁，直接落盘会把
    # 上一轮 --stage qa/all 的交付结论（G4–G13）整份覆盖成「本次只查了 1 项」——
    # 报告还在，但内容变成半成品，交付凭据被打穿。写盘前先把磁盘上**内容指纹一致**
    # 的旧条目搬回来，本阶段同名条目照旧后写覆盖（GateLedger.add 的语义）。
    # accept 分支自己调过 _reload_ledger_from_disk，all/qa 一轮里 lg 已含本轮全部条目，
    # 重复调用是幂等的（同名同内容再 add 一次）。
    if persist:
        # 合并方向必须是「旧账本打底、本轮条目最后写」：_reload 走的是 add()，
        # 同名后写覆盖。若先 reload 再不动，本轮刚记的 style 结论会被上一轮的旧
        # style 条目盖掉（实测：报告里的 style 又变回上一轮的 detail）。
        mine = [dict(it) for it in lg.items]
        mine_bypassed = [dict(b) for b in lg.bypassed]
        try:
            _rel = _reload_ledger_from_disk(a.work, lg)
            if getattr(lg, "llm_cost", None) is None:
                # 本轮没跑 qa（mux/accept 等）时把上一轮的 G16 摘要搬过来：
                # 报告是交付凭据，不能越签越少（成本修复建议被擦掉等于没给法）。
                try:
                    _gj = json.load(open(os.path.join(a.work, "gates.json"),
                                         encoding="utf-8"))
                    if isinstance(_gj.get("llmCost"), dict):
                        lg.llm_cost = dict(_gj["llmCost"])
                except (OSError, json.JSONDecodeError, AttributeError):
                    pass
        except Exception as e:                              # noqa: BLE001
            _rel = 0
            print("   [WARN] 旧门禁账本没能合并（%s）：本次报告只含本轮条目" % e)
        for it in mine:
            lg.add(it["id"], it.get("title"), it.get("status"), it.get("detail"),
                   at=it.get("at"))
        if mine_bypassed:
            lg.bypassed = mine_bypassed + [b for b in lg.bypassed if b not in mine_bypassed]
        if _rel:
            print("   [ledger] 已合并上一轮 %d 条同指纹门禁结论（本轮同名项覆盖）" % _rel)
    errs = list(lg.exit_errors(strict=bool(getattr(a, "strict_gates", False))))
    gj = rep = ""
    if persist:
        # 交付账本只在交付阶段写；中间阶段（layout 等）写一次就会把上一轮
        # 「pass 8 / skipped 1」的完整报告换成「只有本阶段一条」的半成品。
        # 交付凭据写不出去 = 没有交付凭据。以前只打一行 WARN 就继续，退出码仍是 0，
        # 于是"QC-REPORT.md 根本没生成"这件事在机器眼里等于通过。这里把它记成 fail：
        # 账本里有一条明确失败，退出码随之非零（--strict-gates 之外也一样）。
        try:
            gj = lg.write_json()
        except Exception as e:                              # noqa: BLE001
            print("[ERROR] gates.json 写入失败:", e)
            lg.fail("deliver", "交付凭据落盘（gates.json）", "写入失败：%s" % e)
            errs.append("gates.json 写入失败：%s" % e)
        try:
            rep = GT.write_report(a.work, _report_path(a))
        except Exception as e:                              # noqa: BLE001
            print("[ERROR] QC 报告写入失败:", e)
            lg.fail("deliver", "交付凭据落盘（QC-REPORT.md）", "写入失败：%s" % e)
            errs.append("QC-REPORT.md 写入失败：%s" % e)
    c = lg.counts()
    print("")
    print("== 门禁汇总：pass %d · fail %d · skipped %d%s"
          % (c[GT.OK], c[GT.FAIL], c[GT.SKIP],
             "（--strict-gates：skipped 也算失败）" if getattr(a, "strict_gates", False) else ""))
    if gj:
        print("   账本:", gj)
    if rep:
        print("   报告:", rep, " <- 交付时把这个文件一起给出")
        try:
            _run_dir, _err = GT.archive_run(a.work, lg, report_path=rep,
                                            artifacts=[str(a.out) if getattr(a, "out", "") else ""])
            if _run_dir:
                print("   归档:", _run_dir, "(work/runs/%s/)" % lg.run_id)
            elif _err:
                print("   [WARN] 归档失败:", _err)
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] 归档失败:", e)
    if c[GT.SKIP]:
        print("   注意：有 %d 项本次**没有执行**（skipped != 通过）" % c[GT.SKIP])
    if errs:
        print("   [FAIL]")
        for e in errs:
            print("     -", e)
        return 1
    return 0


# ---------------------------------------------------------------- 批量
BATCH_MAX_FILMS = 100
BATCH_MAX_BYTES = 1 << 20            # 1 MiB：清单文件本身不该是个大 JSON


def _load_batch(path):
    """读批量清单 -> [job]。支持两种写法（都接受）：

        ["a/film.json", "b/film.json"]                       # 简写：只给剧本
        {"films": [{"script": "a/film.json", "work": "a/work",
                    "scenes": "a/scenes.py", "out": "out/a.mp4"}]}

    批量最容易死在"第 7 条跑一半才发现清单写错"，所以数量/体积先卡死，
    并且在**开跑之前**全部预检一遍。
    """
    p = str(path)
    if not os.path.exists(p):
        raise SystemExit("[batch] 清单不存在：%s" % p)
    if os.path.getsize(p) > BATCH_MAX_BYTES:
        raise SystemExit("[batch] 清单 %.1f KB 超过 %d KB 上限：拆成几份跑"
                         % (os.path.getsize(p) / 1024.0, BATCH_MAX_BYTES // 1024))
    try:
        data = json.load(open(p, encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit("[batch] 清单不是合法 JSON：%s" % e) from e
    rows = data.get("films") if isinstance(data, dict) else data
    if not isinstance(rows, list) or not rows:
        raise SystemExit("[batch] 清单必须是数组，或 {\"films\": [...]} 且非空")
    if len(rows) > BATCH_MAX_FILMS:
        raise SystemExit("[batch] %d 条超过 %d 条上限：拆成几份跑"
                         % (len(rows), BATCH_MAX_FILMS))
    base = os.path.dirname(os.path.abspath(p))
    jobs = []
    for i, row in enumerate(rows):
        if isinstance(row, str):
            row = {"script": row}
        if not isinstance(row, dict) or not row.get("script"):
            raise SystemExit("[batch] 第 %d 条缺少 script 字段：%r" % (i + 1, row))

        def _abs(v, default=""):
            if not v:
                return default
            v = str(v)
            return v if os.path.isabs(v) else os.path.normpath(os.path.join(base, v))

        script = _abs(row["script"])
        stem = os.path.splitext(os.path.basename(script))[0]
        scenes = _abs(row.get("scenes"))
        if not scenes:
            # 缺省只在剧本目录**真的有** scenes.py 时才传：无条件传一个不存在的路径，
            # 会让批量里"靠技能内置渲染器出片"的片子全部报「--scenes 不存在」，
            # 而同样的剧本单跑是能出片的（_resolve_scenes 的第三档回退）。
            default_scenes = os.path.join(os.path.dirname(script), "scenes.py")
            scenes = default_scenes if os.path.exists(default_scenes) else ""
        jobs.append(dict(
            script=script,
            scenes=scenes,
            work=_abs(row.get("work"), os.path.join(base, "work_" + stem)),
            out=_abs(row.get("out"), os.path.join(base, "out", stem + ".mp4")),
            label=str(row.get("label") or stem),
        ))
    # 不同目录下的同名剧本会解析出同一个 work/out：后一条把前一条的成片覆盖掉，
    # 但两条都报 OK——"批量成功"里少了一部片，交付时才发现。撞车一律在开跑前拒绝。
    for _key in ("work", "out"):
        _seen = {}
        for j in jobs:
            _k = os.path.normcase(os.path.abspath(j[_key]))
            if _k in _seen:
                raise SystemExit(
                    "[batch] %s 撞车：%r 与 %r 都解析到 %s。批量里同名剧本必须逐条显式写 "
                    "work / out（清单条目给全 {script, work, out}）"
                    % (_key, _seen[_k], j["label"], j[_key]))
            _seen[_k] = j["label"]
    return jobs


def run_batch(a):
    """批量渲染：先全量预检 -> 逐条隔离执行 -> JSON 汇总 + 退出码。

    失败隔离是这套流程的全部价值：一条剧本写错，不该让另外 9 条都不出片。
    但也**不静默**：预检阶段就失败的条目会在开跑前一次性报全，跑的过程中失败的
    条目会带着退出码与日志尾进汇总。
    """
    jobs = _load_batch(a.batch)
    print("== Batch（%d 条）" % len(jobs))
    here = os.path.dirname(os.path.abspath(__file__))
    fc = os.path.join(here, "filmcheck.py")
    checks = []
    bad = 0
    for j in jobs:
        row = dict(label=j["label"], script=j["script"], ok=False, errors=[], warnings=[])
        if not os.path.exists(j["script"]):
            row["errors"].append("剧本不存在：%s" % j["script"])
        elif os.path.exists(fc):
            p = subprocess.run([sys.executable, fc, j["script"], "--json"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            try:
                d = json.loads((p.stdout or "").strip() or "{}")
            except json.JSONDecodeError:
                d = {}
            row["ok"] = bool(d.get("ok", p.returncode == 0))
            row["errors"] = [e.get("msg") if isinstance(e, dict) else str(e)
                             for e in (d.get("errors") or [])][:8]
            row["warnings"] = len(d.get("warnings") or [])
        else:
            row["ok"] = True                     # 没装校验器：不阻断，但汇总里会说
            row["warnings"] = -1
        if not row["ok"]:
            bad += 1
        checks.append(row)
    for r in checks:
        print("   %s %-12s %s" % ("OK  " if r["ok"] else "FAIL", r["label"],
                                  "；".join(r["errors"][:3]) if r["errors"] else ""))
    if bad:
        rep_p = os.path.join(os.path.dirname(os.path.abspath(jobs[0]["work"])), "batch-report.json")
        # 预检阶段 work/ 目录通常还不存在（子进程要跑起来才会建），这里必须先建父目录：
        # 否则"清单里有一条写错"这个**本来只想报错退出**的路径，会先抛 FileNotFoundError，
        # 用户看到的是"[ERROR] 文件/目录操作失败"，既丢了"一条都没跑"的说明，也没有台账。
        os.makedirs(os.path.dirname(rep_p), exist_ok=True)
        json.dump(dict(phase="preflight", films=checks), open(rep_p, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
        raise SystemExit("[batch] 预检有 %d 条不通过，**一条都没跑**（清单/剧本先修好）：%s\n"
                         "  明细：%s" % (bad, "、".join(r["label"] for r in checks if not r["ok"]),
                                        rep_p))
    print("   预检全部通过，开始逐条渲染（单条失败不阻断其余）")

    results = []
    for j in jobs:
        print("\n---- [batch] %s ----" % j["label"])
        cmd = [sys.executable, os.path.join(here, "render.py"),
               "--script", j["script"],
               "--work", j["work"], "--out", j["out"], "--stage", "all"]
        # --scenes 只在清单显式给了、或剧本目录真的有 scenes.py 时才传（见 _load_batch）。
        if j.get("scenes"):
            cmd += ["--scenes", j["scenes"]]
        cmd += ["--engine", a.engine] if a.engine else []
        cmd += ["--no-cost"] if not a.cost else []
        cmd += ["--strict-gates"] if a.strict_gates else []
        # --layout 必须透传：父进程的 _early_layout 只作用于父进程，子进程是独立进程，
        # argv 里没有 --layout 就按横屏渲——批量出竖屏片会静默全变横屏。
        cmd += ["--layout", a.layout] if a.layout else []
        cmd += ["--platform", a.platform] if a.platform else []
        # 逐条也成立的开关必须透传：父进程解析完就丢，等于用户写了 --jobs 4 却按单进程
        # 跑、写了 --force-tts 却复用旧旁白。
        # 必须始终透传：a.jobs 在 main() 里已归一化（0→自动并行度），显式 --jobs 1 若被
        # 条件过滤掉，子进程会按自动并行跑，批量串行语义静默丢失。
        cmd += ["--jobs", str(a.jobs)]
        # --segments / --only-stale 是"帧阶段"的选择器：批量时不能让父进程解析完就丢，
        # 否则 --batch 下集体会退回全量重渲（用户以为只动了某几段）。
        if getattr(a, "segments", None):
            cmd += ["--segments", ",".join(str(int(x)) for x in a.segments)]
        if getattr(a, "segments", None) or getattr(a, "only_stale", False):
            cmd.append("--resume")
        # 逐条也成立的开关必须全部透传（CLI 写了什么，子进程就该收到什么）：
        # 以前 --qa-quick/--no-asr/--no-publish/--deterministic/--llm-*/--reset-segments/
        # --frame-chunks/--no-subs/--only-stale 只被父进程解析，批量下静默失效。
        for _flag, _on in (("--resume", a.resume),
                           ("--no-subs", getattr(a, "no_subs", False)),
                           ("--frame-chunks", getattr(a, "frame_chunks", False)),
                           ("--reset-segments", getattr(a, "reset_segments", False)),
                           ("--only-stale", getattr(a, "only_stale", False)),
                           ("--force-tts", a.force_tts),
                           ("--force-music", a.force_music),
                           ("--strict-stale", a.strict_stale),
                           ("--allow-stale", a.allow_stale),
                           ("--no-gate", a.no_gate),
                           ("--require-proposal", a.require_proposal),
                           ("--strict-scenes", a.strict_scenes),
                           ("--qa-quick", getattr(a, "qa_quick", False)),
                           ("--no-asr", getattr(a, "no_asr", False)),
                           ("--no-publish", getattr(a, "no_publish", False)),
                           ("--deterministic", getattr(a, "deterministic", False))):
            if _on:
                cmd.append(_flag)
        # 带数值的路由参数：0 是合法覆盖值（--llm-cache-min 0 / --llm-output-budget 0），
        # 不能用真假值判断，否则显式 0 会被悄悄丢掉、子进程按默认值跑。
        if getattr(a, "llm_routing", ""):
            cmd += ["--llm-routing", str(a.llm_routing)]
        if getattr(a, "llm_cache_min", None) is not None:
            cmd += ["--llm-cache-min", str(a.llm_cache_min)]
        if getattr(a, "llm_output_budget", None) is not None:
            cmd += ["--llm-output-budget", str(a.llm_output_budget)]
        t0 = time.time()
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        wall = time.time() - t0
        tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()[-6:]
        results.append(dict(label=j["label"], script=j["script"], out=j["out"],
                            work=j["work"], exit=p.returncode, ok=(p.returncode == 0),
                            wall_s=round(wall, 1), tail=tail))
        print("   %s 用时 %.1fs  -> %s" % ("OK" if p.returncode == 0 else "FAIL", wall, j["out"]))
        if p.returncode != 0:
            for ln in tail:
                print("     | " + ln)

    okn = sum(1 for r in results if r["ok"])
    rep_p = os.path.join(os.path.dirname(os.path.abspath(jobs[0]["work"])), "batch-report.json")
    os.makedirs(os.path.dirname(rep_p), exist_ok=True)
    json.dump(dict(phase="render", films=checks, results=results,
                   summary=dict(total=len(results), ok=okn, failed=len(results) - okn)),
              open(rep_p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n== Batch 汇总：%d/%d 成功，%d 失败" % (okn, len(results), len(results) - okn))
    print("   台账：%s" % rep_p)
    for r in results:
        if not r["ok"]:
            print("   FAIL %-12s exit=%s" % (r["label"], r["exit"]))
    return 0 if okn == len(results) else 1


# ---------------------------------------------------------------- 提案闸
def _proposal_gate(a):
    """提案闸：frames 之前必须先有"已确认的设计"。

    本项目的主路径是"先提案、再出片"，所以这条闸是语义要求，不是可选装饰。
    但它默认只警告（0 退出码），加 --require-proposal 才失败——原因只有一条：
    --stage frames 是开发期高频命令（改一帧看一帧），硬拦会让调试变得没法用。

    判定（propose.proposal_state 的几档）：
      absent    -> 没有任何提案
      draft     -> 有提案但没确认
      confirmed -> 已确认且 design.json 指纹与确认时一致（唯一放行态）
      stale     -> 确认过但 design.json 被改过（等于没确认）
    """
    try:
        import propose as PP
    except ImportError:
        print("[proposal] 没有 propose.py，跳过提案检查（只警告）")
        return True
    try:
        status, detail = PP.proposal_state(a.work)
    except SystemExit as e:
        status, detail = "broken", str(e)
    except Exception as e:                                  # noqa: BLE001
        status, detail = "broken", "%s: %s" % (type(e).__name__, e)

    if status == "confirmed":
        print("[proposal] OK  %s" % detail)
        _LEDGER.ok("proposal", "提案已确认", detail)
        return True

    msg = "提案闸未通过（%s）：%s" % (status, detail)
    print("[proposal] WARN  %s" % msg)
    if status in ("absent", "draft"):
        print("           先跑：python propose.py --brief \"题材/要求\" --script %s --n 3" % a.script)
        print("           确认：python propose.py --confirm --candidate A")
    if bool(getattr(a, "require_proposal", False)):
        _LEDGER.fail("proposal", "提案未确认", msg)
        print("\n[提案闸] --require-proposal 下这是失败项：先提案并确认，或去掉该参数")
        return False
    _LEDGER.skip("proposal", "提案闸", msg + "（默认只警告；--require-proposal 才失败）")
    return True


# ---------------------------------------------------------------- 场景模块定位
def _builtin_scenes() -> str:
    """本技能内置的场景绘制模块路径（技能目录下的 assets/scenes.py）。"""
    cand = (Path(__file__).resolve().parent.parent / "assets" / "scenes.py")
    return str(cand) if cand.exists() else ""


def _resolve_scenes(scenes_arg, script_path) -> str:
    """定位场景模块，按优先级：显式 --scenes > 剧本同目录 scenes.py > 技能内置 scenes.py。

    为什么要这条回退链：要求用户把 assets/scenes.py 拷进工作目录，
    即「提供一份模板代码」——与「不提供任何模板」直接冲突，而且用户每部片都得
    重拷一份 98KB 的绘制代码。所以把内置渲染器当**默认能力**：工作目录里没有 scenes.py
    时直接用它出片；需要改画面再写自己的 scenes.py（显式指定或用同目录约定）。
    """
    if scenes_arg:
        p = Path(scenes_arg).resolve()
        if p.exists():
            return str(p)
        raise SystemExit(
            "[缺少场景模块] --scenes 指向的 %s 不存在。\n"
            "  不写 --scenes 时会自动用剧本同目录的 scenes.py 或技能内置渲染器；"

            "只想用内置的就去掉 --scenes。" % p)
    cand = Path(script_path).resolve().parent / "scenes.py"
    if cand.exists():
        return str(cand)
    builtin = _builtin_scenes()
    if builtin:
        return builtin
    raise SystemExit(
        "[缺少场景模块] 找不到 %s，也找不到技能内置渲染器（%s）。\n"
        "  内置渲染器应在 <SKILL_DIR>/assets/scenes.py；"

        "请检查技能目录是否完整，或显式传 --scenes 指向你自己的 scenes.py。" % (cand, _builtin_scenes() or "missing"))


# ---------------------------------------------------------------- main
# 本次进程持有的渲染锁（work/.render-lock）；atexit 时按 token 释放。
# stale_s 一并记下来：心跳间隔按它算（min(stale_s/3, 10s)）。
_RENDER_LOCK = {"path": "", "token": "", "stale_s": 0.0}
# 心跳节流状态：上一次 touch 的时间 + 失败是否已经喊过。
# 为什么需要它：lockfile.DEFAULT_STALE_S 只有 30s 量级，而一次 1080p 全片渲染动辄
# 几分钟——旧实现 acquire() 之后从不 touch()，锁文件 mtime 一旦超过 stale_s，第二个
# 进程的 acquire() 就会把**正在跑**的渲染判成陈旧并抢锁，两边同时写同一个 work/
# （产物半新半旧，而两个进程都 exit 0）。所以持有者必须在长耗时路径上定期续期。
_LOCK_HEARTBEAT = {"at": 0.0, "warned": False}


def _release_render_lock():
    """释放本进程持有的渲染锁（只删自己的，token 不符不动手）。"""
    if not _RENDER_LOCK.get("token"):
        return
    try:
        import lockfile as _LK
        _LK.release(_RENDER_LOCK["path"], _RENDER_LOCK["token"])
    except Exception:                                   # noqa: BLE001
        pass
    _RENDER_LOCK["path"] = ""
    _RENDER_LOCK["token"] = ""
    _RENDER_LOCK["stale_s"] = 0.0


def _acquire_render_lock(work, *, stale_s=30.0):
    """对 work 取跨进程写锁；已被活着的进程持有时**直接拒绝本次运行**。

    为什么拒绝而不是等待：两个 render 对同一个 work 并发跑时，分块与 manifest 会互相
    覆盖，产物半新半旧而两边都返回 0——"等一会儿"只会让事故更晚暴露。这里要求用户
    要么等对方跑完，要么换一个 --work（或删掉陈旧锁：进程已死会自动判陈旧）。

    锁放在 <work>/.render-lock；只读阶段（--stage explain 之类）不经过 main 的这条路径。
    """
    import atexit
    try:
        import lockfile as _LK
    except Exception:                                   # noqa: BLE001
        print("   [WARN] 没有 lockfile.py：本次不做并发保护（两个窗口同时跑会互相踩）", flush=True)
        return ""
    path = os.path.join(str(work), ".render-lock")
    token = _LK.acquire(path, stale_s=stale_s, instance="render")
    if not token:
        st = _LK.status(path, stale_s)
        holder = st.get("holder") or {}
        raise SystemExit("[并发冲突] %s 正被另一个 render 占用（pid=%s%s）。\n"
                         "  等它跑完，或换一个 --work；确认它已死后重跑（锁超过 %.0fs 自动判陈旧）。"
                         % (path, holder.get("pid"),
                            ("，since=" + str(holder.get("since"))) if holder.get("since") else "",
                            stale_s))
    _RENDER_LOCK["path"] = path
    _RENDER_LOCK["token"] = token
    _RENDER_LOCK["stale_s"] = float(stale_s)
    # 新锁从"刚刚 touch 过"开始计时：acquire 自己就写了文件，mtime 是新的。
    _LOCK_HEARTBEAT["at"] = time.time()
    _LOCK_HEARTBEAT["warned"] = False
    atexit.register(_release_render_lock)
    return token


def _lock_heartbeat_s():
    """锁心跳间隔：min(stale_s/3, 10s)。

    取 stale_s/3 是给"下一次心跳被漏掉一次"留两倍余量；上限 10s 避免每帧都做一次
    utime（在 30 fps 下那会变成每帧一次系统调用）。stale_s 缺省 30s -> 10s。
    """
    stale = float(_RENDER_LOCK.get("stale_s") or 30.0)
    return max(1.0, min(stale / 3.0, 10.0))


def _touch_render_lock(force=False):
    """持锁期间刷新锁文件 mtime（心跳）。没持锁 / 未到间隔时是空操作。

    force=True 用于阶段边界这种"刚做完一件可能很久的事"的点：立即续期，不等节流窗口。
    失败（例如锁文件被外部删掉）只告警一次：并发保护已经失效必须让人看见，但每帧都
    打一行会把日志淹掉。
    """
    path = _RENDER_LOCK.get("path")
    if not path or not _RENDER_LOCK.get("token"):
        return False
    now = time.time()
    if not force and now - float(_LOCK_HEARTBEAT.get("at") or 0.0) < _lock_heartbeat_s():
        return True
    try:
        import lockfile as _LK
        ok = bool(_LK.touch(path))
    except Exception:                                       # noqa: BLE001
        ok = False
    _LOCK_HEARTBEAT["at"] = now
    if not ok and not _LOCK_HEARTBEAT.get("warned"):
        _LOCK_HEARTBEAT["warned"] = True
        print("   [WARN] 渲染锁心跳写入失败：%s（锁可能已被外部删除，并发保护已失效）" % path,
              flush=True)
    return ok


def main():
    _setup_stdio()
    ap = argparse.ArgumentParser(description="video-studio 编排器")
    ap.add_argument("--script", default="film.json")
    ap.add_argument("--scenes", default="",
                    help="场景绘制模块（默认依次找：<剧本目录>/scenes.py、本技能内置的 scenes.py）")
    ap.add_argument("--strict-scenes", action="store_true",
                    help="场景模块必须来自 --scenes 或剧本同目录；悄悄回落到技能内置渲染器时报错"
                         "（默认只打印来源与指纹，不阻断）")
    ap.add_argument("--out", default="out/film.mp4")
    ap.add_argument("--work", default="work")
    ap.add_argument("--stage", default="all",
                    help="阶段：all（默认）/ 单个阶段 / 逗号分隔多个（如 tts,layout —— 多值时按"
                         "真实出片依赖顺序执行：score 在 beats/cues 前、qa 在 editlist 前；"
                         "不在出片主链上的阶段排在最后并保持输入顺序）。合法值：%s"
                         % " / ".join(STAGES))
    ap.add_argument("--engine", default="", choices=("", "pil", "web"),
                    help="渲染引擎：pil=逐帧 Pillow（默认）；web=无头浏览器（需 webengine.py + 页面）")
    ap.add_argument("--jobs", type=int, default=0,
                    help="分块并行渲染进程数（frames 阶段）。0（默认）= 自动："
                         "min(4, max(1, cpu//2))；1 = 单进程整片渲染（--resume 不生效）")
    ap.add_argument("--plate", default="",
                    help="干净画面 mp4（无字幕无音效）；--stage jianying 用它当素材盘")
    ap.add_argument("--no-subs", action="store_true",
                    help="不烧字幕（出干净画面 plate，给 --stage jianying 用）；字幕仍写进 sub.srt/sub.ass")
    ap.add_argument("--layout", default="", choices=("", "landscape", "portrait"),
                    help="画布布局：landscape=1920x1080（默认）；portrait=1080x1920（**实验性**，"
                         "版式骨架与 compare/process/chart 的构图内部都已竖屏原生，"
                         "但排版节奏（停留窗口、estimate 耗时基准）未按竖屏复核）")
    ap.add_argument("--resume", action="store_true",
                    help="复用已存在的分块（计划变了会拒绝复用，见 --reset-segments）")
    ap.add_argument("--frame-chunks", action="store_true",
                    help="分块模式改回『固定 N 帧一整块』（旧行为）。默认 scene 模式："
                         "一段一文件、指纹只含本段，改一句只重渲该段")
    ap.add_argument("--reset-segments", action="store_true",
                    help="frames 前先删掉 work/segments（计划变化后强制重渲时用，"
                         "等价于手动 rm -rf；与 --resume 同时给时本参数优先）")
    ap.add_argument("--segments", default="",
                    help="只重渲指定段（1-based，逗号分隔，如 3,7；需要 --jobs N>1）。"
                         "其余段必须可复用，不可用会报错而不是悄悄重渲。"
                         "scene 模式下\"段\"=一个场景，chunk 模式下=一个固定帧块")
    ap.add_argument("--only-stale", action="store_true",
                    help="只重渲能证明过时的段（依赖 work/segments/_scene_stamps.json 的逐段指纹）。"
                         "证明不出来的段会报错停下，不会退化成全量重渲")
    ap.add_argument("--force-tts", action="store_true", help="丢弃 TTS 缓存重新合成")
    ap.add_argument("--force-music", action="store_true", help="丢弃配乐重出（score 阶段）")
    ap.add_argument("--stills", default="", help="stills 阶段用：逗号分隔的 id:秒")
    ap.add_argument("--gate", default="", choices=("",) + GT.GATE_ORDER,
                    help="accept 阶段用：要签核哪一道闸（%s）" % " / ".join(GT.GATE_ORDER))
    ap.add_argument("--verdict", default="approved", choices=("approved", "rejected"),
                    help="accept 阶段用：签核结论（rejected 视为没签）")
    ap.add_argument("--note", default="", help="accept 阶段用：签核备注（写进报告）")
    ap.add_argument("--by", default="", help="accept 阶段用：签核人（必填；无人参与自动验收用 policy:auto）")
    ap.add_argument("--signer-kind", default="", choices=("",) + GT.SIGNER_KINDS,
                    help="签核主体：user=用户本人确认 / agent=技术复核 / policy=按推荐值自动验收")
    ap.add_argument("--basis", default="", help="自动验收依据（推荐项/规则版本/阈值说明）")
    ap.add_argument("--strict-gates", action="store_true",
                    help="把 skipped 门禁也算失败（对齐 QA_REQUIRE_SYNC 语义）")
    ap.add_argument("--strict-stale", action="store_true",
                    help="上游产物过时算失败（默认只告警）")
    ap.add_argument("--allow-stale", action="store_true",
                    help="过时也照跑（会在 QC 报告里留痕）")
    ap.add_argument("--no-gate", action="store_true",
                    help="跳过人工签核检查（会在 QC 报告里留痕，不算通过）")
    ap.add_argument("--require-proposal", action="store_true",
                    help="把'提案未确认'当成失败（默认只警告；先跑 propose.py 再出片）")
    ap.add_argument("--llm-routing", default="",
                    help="路由配置路径（缺省用 assets/llm-routing.example.json；G16 用同一份判档位）")
    ap.add_argument("--llm-cache-min", type=float, default=None,
                    help="覆盖 G16 的可缓存前缀占比/命中率下限（缺省 0.80）")
    ap.add_argument("--llm-output-budget", type=int, default=None,
                    help="覆盖 G16 的输出 token 预算基数（缺省 8000，另加 2500/分钟）")
    ap.add_argument("--platform", default="",
                    help="显式目标平台 id/别名（G17 平台交付规格；缺省读 film.json 的 platform，再退到 work/intake.json 的推断值）")
    ap.add_argument("--expect-changed", default="",
                    help="G18 声明式变更校验：期望变化的区间/区域（如 '[2,4]' 或 '@x,y,w,h' 或逗号多段）；需配 --changecheck-before")
    ap.add_argument("--expect-audio-changed", default="",
                    help="G18：期望音频变化的区间（[t0,t1] 或多段）；需配 --changecheck-before")
    ap.add_argument("--expect-removed", default="",
                    help="G18：期望删除/静音的区间或区域（画面变化 + 音频静音）")
    ap.add_argument("--changecheck-before", default="",
                    help="G18：变更前基线视频路径（对照 --out 的成片；缺省读 film.json qa.changecheck.before）")
    ap.add_argument("--changecheck-after", default="",
                    help="G18：校验用的变更后视频路径（缺省取 --out）")
    ap.add_argument("--no-cost", action="store_true",
                    help="不写 work/cost.jsonl（默认写：每个 stage 一行实测耗时，事后归因靠它）")
    # ---- 批量 / 画质门禁 ----
    ap.add_argument("--batch", default="",
                    help="批量清单（JSON 数组或 {\"films\":[...]}，≤100 条）："
                         "先全量预检，再逐条渲染，单条失败不阻断其余")
    ap.add_argument("--qa-quick", action="store_true",
                    help="迭代期快速 QA：跳过 G11 VMAF/SSIM 与 G12 ASR 回读（其余照跑；"
                         "报告里记 skipped 并写明原因，不算通过）。交付前必须再跑一次完整 qa")
    ap.add_argument("--no-asr", action="store_true",
                    help="只跳过 G12 ASR 回读（VMAF 照跑）")
    ap.add_argument("--no-publish", action="store_true",
                    help="--stage all 默认在出片后生成 out/publish 的 B 站封面/简介；加此开关可关闭")
    ap.add_argument("--vmaf", default="", choices=("", "full", "sample", "off"),
                    help="qa 阶段的全片 VMAF/SSIM 模式（缺省读 film.json 的 qa.vmaf.mode）")
    ap.add_argument("--no-preflight", action="store_true",
                    help="跳过渲染前资源预检（会在 QC 报告里留痕，不算通过）")
    ap.add_argument("--deterministic", action="store_true",
                    help="浏览器引擎（--engine web）跨会话字节级可复现：软件光栅，代价约 +22%%/帧。"
                         "PIL 引擎本身就是确定性的，不需要它。（等价于 WEBENGINE_DETERMINISTIC=1）")
    ap.add_argument("--preview", default="",
                    help="只渲前 N 秒做预览片（出 out/preview/*.mp4 + .gif），不写交付报告")
    ap.add_argument("--run-id", default="",
                    help="本次运行的标签（写进 QC 报告，便于对照多版本）")
    a = ap.parse_args()
    # ---- 参数归一化（都放在这一处，后文只读归一化后的值）----
    # 1) --cost 反转为 --no-cost：耗时台账默认写（事后归因全靠它），要省 IO 才关。
    a.cost = not bool(getattr(a, "no_cost", False))
    # 1.5) --segments 解析成 [段号]：归一化只在这一处，后文只读 a.segments。
    a.segments = _parse_segments(getattr(a, "segments", ""))
    if a.segments is not None and a.reset_segments:
        raise SystemExit(
            "[--segments + --reset-segments] 两个参数互相矛盾：\n"
            "  --segments 的前提是其余段复用，--reset-segments 会把分块目录整个删掉。\n"
            "  要全量重渲就直接 --reset-segments（不要 --segments）。")

    # 2) --jobs 0 = 自动：默认单进程会让"改一句重渲 9767 帧"变成每次 8 分钟的等待。
    if int(getattr(a, "jobs", 0) or 0) <= 0:
        try:
            _cpu = os.cpu_count() or 4
        except Exception:                                   # noqa: BLE001
            _cpu = 4
        a.jobs = max(1, min(4, max(1, _cpu // 2)))
    # 3) --stage 支持逗号分隔多值（与 footage.py 一致）：拆开后**逐个 stage 重入本命令**，
    #    而不是在进程内循环——每个 stage 的收尾（gates/manifest 落盘、退出码）都按单 stage
    #    语义写好了，进程内循环会把"一次运行的结论"拆散。重入用环境变量防无限递归。
    _stage_raw = str(getattr(a, "stage", "all") or "all").strip()
    # 单值也要校验：以前 --stage typo 会穿过所有分支，最后只打印"门禁汇总 pass 0 · fail 0"
    # 并退出 0——看上去像"这个阶段跑完了"，实际一步没跑（多值路径早就在校验，单值漏了）。
    _stage_parts = [s.strip() for s in _stage_raw.split(",") if s.strip()]
    _bad_any = [s for s in _stage_parts if s not in STAGES]
    if _bad_any:
        raise SystemExit("[stage] 不认识这些阶段：%s\n  合法值：%s"
                         % ("、".join(_bad_any), " / ".join(STAGES)))
    if "," in _stage_raw and not os.environ.get("FILMKIT_STAGE_REENTRY"):
        # 排序必须按 ALL_ORDER（真实出片依赖），不能按 STAGES（只是合法值清单）：
        # STAGES 里 cues 在 score 前，拿它排 --stage cues,score 会先跑 cues——
        # 用旧 music.wav 建节拍网格，静默错位（G14 的 musicFp 只能发现音乐文件变了，
        # 发现不了"网格建在旧音乐上"）。不在 ALL_ORDER 里的阶段（stills/review/
        # jianying/accept/explain）保持用户给的相对顺序，排在已知阶段之后。
        _wanted = list(dict.fromkeys(_stage_parts))
        _rank = {n: i for i, n in enumerate(ALL_ORDER)}
        _wanted = sorted(_wanted, key=lambda s: (_rank.get(s, len(ALL_ORDER)),
                                                 _wanted.index(s)))
        print("[stage] 多阶段：%s（按出片依赖顺序执行；不在出片主链上的阶段排在最后，"
              "保持输入顺序）" % " → ".join(_wanted))
        _env = dict(os.environ, FILMKIT_STAGE_REENTRY="1")
        for _st in _wanted:
            _argv = [sys.executable, os.path.abspath(__file__)]
            for _k, _v in vars(a).items():
                # 只跳过 None / False / 空串：数值 0 是**有效开关值**
                # （--llm-cache-min 0 / --llm-output-budget 0 / --jobs 0 等），
                # 以前用 `or _v in (..., 0)` 把它一起丢掉，子进程会按默认值跑。
                if _k in ("stage", "cost", "jobs"):
                    continue
                if _v is None or _v is False or _v == "":
                    continue
                _flag = "--" + _k.replace("_", "-")
                if isinstance(_v, bool):
                    _argv.append(_flag)
                elif isinstance(_v, list):
                    if _k == "segments":
                        # --segments 是单值逗号列表（argparse 只收一个值）；归一化成 ["3","7"]
                        # 后再逐项展开会变成 --segments --segments 3 7，重入直接 argparse exit 2。
                        _argv.extend([_flag, ",".join(str(x) for x in _v)])
                    else:
                        _argv.extend([_flag] + [str(x) for x in _v])
                else:
                    _argv.extend([_flag, str(_v)])
            _argv.extend(["--stage", _st, "--jobs", str(a.jobs)])
            if not a.cost:
                _argv.append("--no-cost")
            _rc = subprocess.call(_argv, env=_env)
            if _rc != 0:
                print("[stage] 阶段 %s 失败（退出码 %d），后续阶段不再执行" % (_st, _rc))
                return _rc
        return 0
    if a.layout:
        _early_layout(["--layout", a.layout])    # 与顶部扫描同一逻辑（--batch 也走这里）
    if (os.environ.get("VIDEO_STUDIO_LAYOUT") or "").strip().lower() in (
            "portrait", "9x16", "vertical", "portrait-9x16"):
        sys.stderr.write(
            "[warn] 竖屏是实验性布局：安全区/字幕带/版式骨架/compare/process 都已按 1080x1920 "
            "原生实现，但**排版节奏**（停留窗口、estimate 耗时基准）没按竖屏复核过。\n"
            "       能出片、能过字形检测，但不建议直接交付；节奏校准见 "
            "references/portrait-and-motion.md\n")

    if a.batch:
        # 批量只吃清单里的 per-film 字段；这些开关在批量下要么没意义、要么会被静默丢掉。
        # 以前它们全部无声失效：`--batch x.json --preview 15` 会真的跑全量成片（最贵的一条路），
        # 用户以为在出预览；`--layout portrait` 曾经父进程竖屏、子进程横屏。宁可早报错。
        _clash = [flag for flag, on in (("--preview", bool(a.preview)),
                                        ("--stage", a.stage not in ("", "all")),
                                        ("--gate", bool(a.gate)),
                                        ("--run-id", bool(a.run_id)),
                                        ("--vmaf", bool(a.vmaf)),
                                        ("--no-preflight", bool(a.no_preflight)),
                                        # 下面这些在批量里没有 per-film 出口：显式给了
                                        # 就报错，不再静默当没看见（--out/--work 尤其
                                        # 常见：用户以为能让整批都写到那儿）。
                                        ("--verdict", a.verdict != "approved"),
                                        ("--note", bool(a.note)),
                                        ("--by", bool(a.by)),
                                        ("--stills", bool(a.stills)),
                                        ("--script", a.script != "film.json"),
                                        ("--scenes", bool(a.scenes)),
                                        ("--plate", bool(a.plate)),
                                        ("--out", a.out != "out/film.mp4"),
                                        ("--work", a.work != "work")) if on]
        if _clash:
            raise SystemExit("[batch] 与 %s 互斥：批量只按清单逐条跑 `--stage all`，"
                             "这些开关写进清单或用单条 render.py 指定"
                             % " / ".join(dict.fromkeys(_clash)))
        _setup_stdio()
        return run_batch(a)

    # work/ 本来就不存在 = 这一跑自己产出全部中间物，别把"我还没跑到"当成"产物过时"。
    work_pre_exists = os.path.isdir(a.work)
    try:
        os.makedirs(a.work, exist_ok=True)
    except OSError as e:
        raise SystemExit("[工作目录不可用] %s：%s（--work 指到一个能写的目录）" % (a.work, e)) from e
    # ---- 并发守卫：同一个 work 同时只允许一个 render 写 ----
    # 两窗口对同一 work 跑 --stage frames 会互相覆盖/删分块，产物半新半旧，两边都返回 0。
    # 这里用跨进程锁把它变成一句明确拒绝；释放放在 atexit（main 有多处 return 分支，
    # 用 with/try-finally 包裹会让整个函数体缩进，改动面太大）。
    _acquire_render_lock(a.work)
    script = load_script(a.script)
    engine = _engine(script, a.engine or None)
    if engine not in ("pil", "web"):
        raise SystemExit("engine 只能是 pil 或 web，收到 %r" % engine)
    script["_engine"] = engine
    script["_scenes"] = _resolve_scenes(a.scenes, a.script)
    if a.no_subs:
        # 干净画面：帧上不烧字幕。字幕文件照写（--stage layout 已产出 sub.srt/sub.ass），
        # 所以这一版成片仍然"有字幕但不烧进画面"——它正是剪映要的 plate。
        script["_no_subs"] = True
        print("[no-subs] 本次不烧字幕：产出的是干净画面（给 --stage jianying 当 plate）")

    # ---- 门禁账本 ----
    global _LEDGER
    # engine=web 时把入口页实际引用的同目录页面脚本一起纳入内容指纹：web 的画面逻辑在
    # web/*.js 里，不在 scenes.py 里——不纳入的话改动画后旧签核仍然"有效"，
    # 正好违背「签核绑内容指纹，改了画面代码旧签核自动失效」这条承诺。
    web_entry = ""
    if engine == "web":
        try:
            web_entry = _web_entry(script)   # 入口页不存在时这里会 SystemExit（本来就该早失败）
        except SystemExit:
            web_entry = ""                   # 页面还没建：交给后面的 stage 报错，账本先照建
    _LEDGER = GT.GateLedger(a.work, script, scenes_path=script["_scenes"],
                            script_path=a.script, engine=engine,
                            web_entry=web_entry, run_id=a.run_id)
    if a.no_gate:
        _LEDGER.bypass("人工签核检查（--no-gate）", "本条不算通过，只记录")
        print("[gate] --no-gate：跳过人工签核检查（会在 QC 报告里留痕）")

    def _sources():
        """源头输入：剧本、scenes.py、冻结设计（改它们等于改了所有下游的依据）。

        design.json 是第三个源头：它由 propose.py --confirm 写出，
        记录"这一版长什么样"。改设计 = 画面必须重渲，所以它必须进 stagewatch 的
        源头指纹，否则"改了配色但没重跑 frames"这种事故查不出来。
        """
        design = os.path.join(a.work, "design.json")
        return {"script": a.script, "scenes": script.get("_scenes") or "",
                "design": design if os.path.exists(design) else ""}

    # 本次命令行**计划要跑**的 stage 集合：--stage all 展开成 10 个，单 stage 就是它自己。
    # 用途见 stagewatch.check 的 pending：本阶段马上要用新输入重算，那种"输入变了"不是过时。
    # --stage all 的真实顺序（与下面 dispatch 的先后一致）：beats 必须排在 cues 前
    # （cue 的 beat: 锚点要靠网格解析），editlist 排在 qa 后（要读 cues.json 的音效落点）。
    # jianying 不在里面：它是出口（要 --no-subs 的干净画面），不是出片必经。
    # 顺序必须与下面的 dispatch 一致：**score 在 beats/cues 之前**——cues 要对着这一版的
    # music.wav 解拍（G14 的 musicFp 校验），排后面会拿上一轮的音乐建网格。
    # 真实出片依赖顺序已提为模块级 ALL_ORDER（--stage 多值归一化也要用同一份：
    # 两处各写一份顺序，改了一处另一处就会悄悄漂移）。
    _ALL_ORDER = ALL_ORDER

    def _planned(stage_name):
        if stage_name == "all":
            return list(_ALL_ORDER)
        return [stage_name] if stage_name in STAGES else []

    def _stage_begin(name):
        """stage 开始时查新鲜度并计时。返回 t0。

        report() 自己负责打印 "[stale] <stage>: <原因>" 与"最小重跑"两行
        （必须接它的返回值，否则用户只看到"最小重跑"不知道是哪个阶段、
        为什么过时，得上 --stage explain 才知道）。
        --allow-stale 也要调用：它承诺的是"放行并留痕"（QC 报告里记一条 skipped），
        直接跳过检查连痕都没有——那就成了静默。
        """
        # 阶段边界强制续期渲染锁：上一个阶段可能刚跑了很久（如 VMAF/ASR）。
        _touch_render_lock(force=True)
        if name:
            # 本阶段本轮一定真的会跑，所以必须进 pending：`--stage tts` 会顺带排轴、
            # `--stage stills` 会自动补 tts/layout，这些"顺手跑的下游"不在 _planned(stage)
            # 里；不加的话 --strict-stale 下刚写完的 tts.json 会把 layout 判成
            # "输入变了却还要用旧产物"，把自动补前置这条路径整个堵死。
            pending = list(_planned(stage))
            if name not in pending:
                pending.append(name)
            errs, _warns = SW.report(a.work, [name], strict=a.strict_stale,
                                     allow_stale=a.allow_stale,
                                     ledger=_LEDGER, sources=_sources(),
                                     self_built=not work_pre_exists,
                                     pending=pending)
            if errs:
                # --strict-stale 的承诺是"上游产物过时算失败"。stagewatch.report 只把
                # 问题放进返回值（并往账本记一条 fail），它自己不抛异常——所以必须在这里
                # 真的失败。丢弃返回值的话，--stage layout --strict-stale 报完过时
                # 照跑、退出码 0，help 文本与行为对不上。
                #
                # 选择"立刻退出"而不是"跑完再在收尾处报"：过时的输入会把旧产物掺进
                # 新结果（比如拿旧 cues.json 渲新时间轴的画面），跑完再报既已浪费渲染
                # 时间，产出的东西也不能用。--stage all 同理：一发现就停。
                # 不写 work/gates.json：那是**交付账本**（上一轮 --stage all 的完整
                # 结论）。中间阶段一次失败就把它覆盖成单条 fail，用户手里那份
                # QC-REPORT.md 会变成「未判定」，比留证据代价更大。失败证据在
                # stdout 与退出码里，够定位。
                # 原因行 report() 已经逐条打过了，这里只补"为什么停下 + 怎么办"，
                # 不再把 errs 原样贴一遍。
                raise SystemExit(
                    "[stale][strict] 上面 %d 处上游产物过时 -> 本阶段不跑，直接失败。\n"
                    "  （--strict-stale 下过时=失败；继续跑会把旧产物掺进新结果，"
                    "白渲一遍还是错的。）\n"
                    "  怎么办：\n"
                    "    1) 照着每条下面的『最小重跑』先补上游，再重跑当前阶段\n"
                    "    2) 确认旧产物可以接受：加 --allow-stale 显式放行"
                    "（退出码 0，QC 报告里记 skipped）\n"
                    "    3) 只想看现状不跑：python render.py --stage explain"
                    % len(errs))
        return time.time()

    def _stage_end(name, t0, **extra):
        """stage 结束时落盘：manifest 快照 + 耗时台账。"""
        # 刚跑完的阶段可能耗时数分钟：结束点强制续期，别让下一个阶段一开始就撞上陈旧锁。
        _touch_render_lock(force=True)
        if not name:
            return
        try:
            SW.snapshot(a.work, name, _sources())
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] manifest 快照失败:", e)
        wall = time.time() - t0
        if a.cost:
            try:
# runId 必须带进去：cost.jsonl 跨运行追加，报告要能只算"这一轮"。
                GT.append_cost(a.work, name, wall, run_id=_LEDGER.run_id, **extra)
            except Exception as e:                          # noqa: BLE001
                print("   [WARN] cost.jsonl 写入失败:", e)
        print("   [time] %s 用时 %.1fs%s" % (name, wall, "（已记 work/cost.jsonl）" if a.cost else ""))

    def _check_signoff(where):
        """交付前的签核检查：缺签只告警，--strict-gates 下算失败。"""
        if a.no_gate:
            return
        state, stale = GT.signoff_state(a.work, _LEDGER.content_hash)
        bad = [g for g, v in state.items() if v["status"] == GT.SKIP]
        rejected = [g for g, v in state.items() if v["status"] == GT.FAIL]
        for g in rejected:
            _LEDGER.fail("signoff:" + g, "人工签核：" + GT.GATES[g], state[g]["detail"])
        if bad:
            _LEDGER.skip("signoff", "人工签核（--stage accept 签核）",
                         "未签/已失效：%s%s"
                         % ("、".join(bad), ("（内容已变：%s）" % "、".join(stale)) if stale else ""))
            print("   [WARN] 人工签核未完成：%s" % "、".join(bad))
            print("          交付前请 --stage accept --gate <名字>；"
                  "--strict-gates 会把它算作失败")
            for g in bad:
                print("              %-8s %s" % (g, GT.GATES[g]))
        elif not rejected:
            # 分母不能写字面量：加第五道闸（review）时这里还硬编码着 4，报告直接打成
            # 于是打出「五比四」这种比例。分子分母必须同一个真源（GATE_ORDER）。
            _n_gate = len(GT.GATE_ORDER)
            _LEDGER.ok("signoff", "人工签核", "%d/%d 道闸已签" % (_n_gate, _n_gate))
    # --force-music 的语义是"丢弃配乐后由 score 阶段重出"（argparse help 也这么写），
    # 但它排在 stage 分发之前：原实现对任何 stage 都先删 music.wav/score.json，
    # `--stage explain`（只读）/ `--stage qa` / `--stage accept` 这类不会重出配乐的
    # 命令会静默把已交付的配乐删掉。只有 all/score（且不是 --preview）才真重出。
    if a.force_music and not a.preview and a.stage in ("all", "score"):
        plan, _why = K.music_plan(script, has_music_file=os.path.exists(os.path.join(a.work, "music.wav")))
        if plan in ("off", "bed", "file"):
            print("[force-music] %s：不清 work/music.wav（那是外部配乐 / 本片不用配乐）" % plan)
        else:
            for name in ("music.wav", "score.json"):
                p = os.path.join(a.work, name)
                if os.path.exists(p):
                    os.remove(p)
    elif a.force_music:
        print("[force-music] --stage %s 不会重出配乐，跳过清理（只在 score / all 生效）" % a.stage)
    tl_p = os.path.join(a.work, "timeline.json")
    tts_p = os.path.join(a.work, "tts.json")

    def ensure_tl():
        if not os.path.exists(tl_p):
            raise SystemExit("[前置] 没有 %s，先跑 --stage layout" % tl_p)
        try:
            return json.load(open(tl_p, encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise SystemExit("[前置] %s 不是合法 JSON（%s），重新跑 --stage layout" % (tl_p, e)) from e

    def load_scenes(strict=True):
        """加载场景模块：strict=False 时失败只 WARN（qa 缺参考帧也要能跑）。

        路径用 main() 里解析好的 script["_scenes"]（显式 --scenes / 剧本同目录 /
        技能内置三档回退），不能用原始 a.scenes —— 缺省时它是空串，会变成
        `load_module("")` 这种 "NoneType has no attribute loader" 的怪错误。
        """
        scenes_path = script.get("_scenes") or _resolve_scenes(a.scenes, a.script)
        try:
            mod = load_module(scenes_path)
        except Exception as e:                              # noqa: BLE001
            if strict:
                raise SystemExit("[场景模块加载失败] %s：%s\n"
                                 "  --scenes 要指向定义 draw_frame() 的 scenes.py"
                                 % (scenes_path, e)) from e
            print("   [WARN] 场景模块加载失败（%s），跳过场景函数参考帧: %s" % (scenes_path, e))
            return None
        # P0-4：把**实际用到的**场景模块路径与内容指纹打出来。
        # 实测事故：改了工程目录的 scenes.py 却没生效 —— 因为 film.json 在子目录里，
        # 解析器回落到技能内置版，画面还是旧版式，而日志里一个字都没提。
        _sp = os.path.abspath(scenes_path)
        print("   [scenes] %s  sha1=%s%s" % (
            _sp, _file_sha1(scenes_path)[:8],
            "（技能内置）" if _sp == os.path.abspath(_builtin_scenes()) else ""))
        if getattr(a, "strict_scenes", False) and _sp == os.path.abspath(_builtin_scenes()):
            _cand = os.path.join(os.path.dirname(os.path.abspath(a.script)), "scenes.py")
            if os.path.exists(_cand) and os.path.abspath(_cand) != _sp:
                raise SystemExit(
                    "[strict-scenes] 剧本目录有 scenes.py（%s），但实际加载的是技能内置渲染器。\n"
                    "  为什么这是错误：内置版不含你刚改的版式，画面会和你以为的不一样。\n"
                    "  怎么办：把 film.json 与 scenes.py 放在同一目录，或显式 --scenes %s"
                    % (_cand, _cand))
            raise SystemExit(
                "[strict-scenes] 实际加载的是技能内置渲染器（%s）。\n"
                "  本开关的语义就是轮不到内置版；请显式 --scenes，或在剧本同目录放 scenes.py。"
                % _sp)
        if not hasattr(mod, "draw_frame"):
            if strict:
                raise SystemExit("[场景模块错误] %s 没有 draw_frame(scene, t_local, dur, t_global, script, frame)"
                                 % scenes_path)
            print("   [WARN] %s 没有 draw_frame()，跳过场景函数参考帧" % scenes_path)
            return None
        return mod

    stage = a.stage

    # ---- preview：前 N 秒试片 ----
    if a.preview:
        try:
            secs = float(a.preview)
        except ValueError:
            raise SystemExit("[preview] 需要秒数，例如 --preview 15") from None
        # 0 / 负数 / nan / inf 都在这里挡住：nan、inf 会在 int(round(...)) 抛
        # ValueError/OverflowError traceback；0 会渲 0 帧后照样 return 0（空预览当成功）。
        if not math.isfinite(secs) or secs <= 0:
            raise SystemExit("[preview] 秒数必须是大于 0 的有限数字，例如 --preview 15")
        # --preview 是独立模式，排在 stage 分发之前：与单 stage 同给时原来会静默只出
        # 预览、把 --stage qa 之类的请求整个吞掉；且预览固定走 PIL 逐帧（_render_range），
        # --engine web 的项目会拿到一部"用另一个渲染器画的"预览片。两处都不许静默。
        if a.stage not in ("", "all"):
            raise SystemExit("[preview] --preview 与 --stage %s 互斥：先出预览，再单跑该 stage"
                             % a.stage)
        if engine == "web":
            raise SystemExit("[preview] 只支持 --engine pil：web 页面按整片渲染，预览请用 "
                             "--stage frames 分块（或改用 pil 引擎）")
        # 自动补前置（照抄 stills 分支的写法）：README 把 --preview 15 列在常用开关里，
        # 可干净 work/ 下直接 ensure_tl() 会 SystemExit「先跑 --stage layout」——照文档
        # 抄一遍必失败，而且用户看不出"只差一次 TTS + 排轴"。这里缺什么就真跑什么，
        # 每一步都**明说**补的是哪一步（不偷偷跑）。
        # 为什么每步都要 _stage_begin/_stage_end：否则 manifest 里没有 tts/layout 记录，
        # 下次 --stage tts 会看到 tts.json 在、账本里却没记录 -> 误报「接手旧 work」。
        if not os.path.exists(tts_p):
            print("[preview] 没有 tts.json，自动先跑 --stage tts（需要联网合成旁白）")
            _t0 = _stage_begin("tts")
            lines = st_tts(script, a.work, force=a.force_tts)
            _stage_end("tts", _t0, n_tts=len(lines) if isinstance(lines, list) else None)
            _t0 = _stage_begin("layout")
            tl = st_layout(script, a.work, lines)
            _stage_end("layout", _t0)
        elif not os.path.exists(tl_p):
            print("[preview] 没有 timeline.json，自动先跑 --stage layout")
            _t0 = _stage_begin("layout")
            tl = st_layout(script, a.work)
            _stage_end("layout", _t0)
        else:
            tl = ensure_tl()
        mod = load_scenes()
        pdir = os.path.dirname(os.path.abspath(a.out))
        os.makedirs(pdir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(a.out))[0]
        out_mp4 = os.path.join(pdir, "preview", stem + "_preview.mp4")
        os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
        n = min(int(round(secs * float(tl["fps"]))), int(tl["frames"]))
        if n < 1:
            raise SystemExit("[preview] %.3f 秒不足一帧（fps=%s），至少给 %.3f 秒"
                             % (secs, tl["fps"], 1.0 / float(tl["fps"])))
        print("== Preview（前 %.1fs / %d 帧）" % (n / float(tl["fps"]), n))
        sc2 = dict(script)
        sc2["_total"] = tl["total"]
        # 不能写成 setdefault(_style, resolve_style(script))：
        # 对 sc2 做 setdefault 却传 script 的解析结果 —— script 有 _style 时，
        # setdefault 的第二参数**仍会被求值**（Python 先算参数），等于多做一次无用解析；
        # 而 script 没有 _style 时又把 work 漏了，单跑 --preview 会报"找不到设计"。
        sc2.setdefault("_style", resolve_style(script, a.work))
        _render_range(tl, mod, sc2, 0, n, out_mp4, int(script.get("crf", 18)),
                      str(script.get("preset", "medium")), progress=False)
        # 有 audio.wav 就带上声音（没有也能看画面；不阻断）。
        # 注意：**必须先把音轨截到预览时长**——K.mux 会校验音视频时长差 < 0.05s，
        # 直接拿全长 audio.wav 去配 8 秒画面必然被判"音视频时长不一致"（实测）。
        audio = os.path.join(a.work, "audio.wav")
        if os.path.exists(audio):
            tmp = out_mp4 + ".mux.mp4"
            try:
                pcm, _sr = K.wav_read(audio)
                need = int(round(n / float(tl["fps"]) * float(_sr)))
                if need > 0:
                    pcm = pcm[:need]
                p_audio = os.path.join(a.work, "preview_audio.wav")
                K.wav_write(p_audio, pcm)
                audio = p_audio
                K.mux(out_mp4, audio, tmp, loudnorm=False)
                os.replace(tmp, out_mp4)
            except Exception as e:                          # noqa: BLE001
                print("   [WARN] 预览片混音失败（保留无声版）：%s" % e)
        gif = os.path.splitext(out_mp4)[0] + ".gif"
        try:
            _to_gif(out_mp4, gif, fps=min(10, int(tl["fps"])), width=480)
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] GIF 生成失败（mp4 仍然可用）：%s" % e)
        print("   预览片:", out_mp4)
        if os.path.exists(gif):
            print("   GIF  :", gif)
        return 0

    # ---- explain：只报"哪些阶段过时了"，不跑任何 stage ----
    if stage == "explain":
        rows = SW.explain(a.work, sources=_sources())
        bad = 0
        for r in rows:
            if r["issues"]:
                bad += 1
            print("%s%-8s %s" % ("!! " if r["issues"] else "OK ", r["stage"],
                                 r["at"] or "（无记录）"))
            for it in r["issues"]:
                print("     -", it["reason"])
                if it.get("rerun"):
                    print("       最小重跑:", it["rerun"])
        print()
        if bad:
            print("%d 个阶段过时。默认只告警；--strict-stale 让它失败。" % bad)
            return 1 if a.strict_stale else 0
        print("没有发现过时的阶段（按 work/manifest.json 判断）。")
        return 0

    # ---- 提案闸提前：--stage all 会依次跑 style/tts/score/cues/audio，旧位置在 frames
    # 分支里，提案 stale 时 TTS/配乐/混音全部白跑后才失败（实测多花一整轮）。
    # 放在 explain（只读）与 preview 之后，只拦真正进入出片阶段的 all / frames。
    _proposal_gate_done = False
    if stage in ("all", "frames") and not a.preview:
        _proposal_gate_done = True
        if not _proposal_gate(a):
            return 1

    # ---- accept：签核一道闸（写 work/signoff.json，绑内容指纹）----
    if stage == "accept":
        if not a.gate:
            raise SystemExit("[accept] 必须指定要签哪一道闸：--gate %s"
                             % " / ".join(GT.GATE_ORDER))
        if not str(a.by or "").strip():
            raise SystemExit("[accept] 必须显式给 --by <署名>：用户本人确认才能写 user；"
                             "制作代理写 --by <名字>（自动记 agent）；"
                             "无人参与按推荐值自动验收写 --signer-kind policy --by policy:auto --basis <依据>。"
                             "不再默认把省略的签核人记成 user。")
        if a.verdict == "approved":
            # 签核前必须能证明"真的看过了"：证据产物不在就拒绝签（不然签核是橡皮图章）。
            # 证据可能在 work/（渲染产物），也可能在项目根（FACTS.md 是人写的输入），两处都找。
            proj = os.path.dirname(os.path.abspath(a.script))
            want = {"style": [os.path.join(a.work, "style.json"),
                              os.path.join(a.work, "voice_plan.json")],
                    "stills": [os.path.join(a.work, "qa", "sheet.png"),
                               os.path.join(a.work, "stills", "_sheet.png"),
                               # --stills 手挑的帧落 adhoc/（v3.1.0），它的联系表也认：
                               # 只跑过手挑静帧的工程不该因为"母版联系表不存在"签不了核。
                               os.path.join(a.work, "stills", "adhoc", "_sheet.png")],
                    "facts": [os.path.join(proj, "FACTS.md"), os.path.join(a.work, "FACTS.md")],
                    # review 闸的证据 = 评审包必须真的生成过（PACKET.md 存在）。
                    # 只签「我评过了」而不要求证据，等于允许空口签核。
                    "review": [os.path.join(a.work, "review", "PACKET.md")],
                    "release": [a.out]}.get(a.gate, [])
            # 每一组是"多选一"：任一条路径存在就算有证据。
            missing = None
            if want and not any(os.path.exists(str(w)) for w in want):
                missing = "、".join(os.path.relpath(w, proj) if os.path.isabs(w) else w
                                   for w in want)
            if missing:
                raise SystemExit("[accept] 证据不存在，拒绝签核：先跑出要看的东西（缺 %s）"
                                 % missing)
        try:
            rec = GT.write_signoff(a.work, a.gate, _LEDGER.content_hash,
                                   verdict=a.verdict, by=a.by,
                                   note=a.note, signer_kind=a.signer_kind, basis=a.basis,
                                   artifacts=[os.path.join(a.work, "gates.json")])
        except ValueError as e:
            raise SystemExit("[accept] 签核记录无效：%s" % e) from e
        print("[accept] %s = %s（内容指纹 %s，%s）"
              % (a.gate, rec["verdict"], _LEDGER.content_hash, rec["atText"]))
        print("[accept] 签核主体=%s，署名=%s%s" % (
            rec.get("signerKind"), rec.get("by"),
            ("，依据=" + rec["basis"]) if rec.get("basis") else ""))
        if a.verdict == "rejected":
            print("[accept] 已记「否决」（不算签核通过）；改了内容后需重新签。")
        # accept 是**独立进程**：本次账本是空的。直接 write_json 会把上一次 all/mux/qa
        # 记的 8 条门禁结论整个覆盖掉（报告变成 "pass 0 · skipped 1"，交付凭据被打穿）。
        # 先把磁盘上的旧账本搬回来（内容指纹一致才搬），再追加签核状态。
        _reload_ledger_from_disk(a.work, _LEDGER)
        # 签核状态进账本：否则报告里的"人工签核"一行仍是上一次 all/mux 收尾时记的
        # skipped，用户签完再打开报告却看不到"已签"——签核就不算兑现。
        try:
            _check_signoff(stage)
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] 签核状态没记进账本:", e)
        try:
            _LEDGER.write_json()
        except Exception as e:                              # noqa: BLE001
            print("   [WARN] gates.json 写入失败:", e)
        p_rep = GT.write_report(a.work, _report_path(a))
        print("[accept] QC 报告已更新:", p_rep)
        return 0

    if stage in ("all", "style"):
        # --stage all 也要把 style 这一行记进 manifest：若 _nm 在 all 下是 None，
        # 而 _stage_begin/_stage_end 对 None 是空操作 -> work/style.json 写出来了、
        # manifest.json 却从来没有 style 记录。于是之后任何一次 `--stage style` 都会
        # 命中「产物在但没有记录」的判据，报成 no-manifest（--stage all 的用户 100% 踩到）。
        _t0 = _stage_begin("style")
        resolve_style(script, a.work)
        _stage_end("style", _t0, n_tts=None)
        if stage == "style":
            print("== Style")
            _print_style(script["_style"])
            _need(os.path.exists(os.path.join(a.work, "style.json")), "style.json 没写出来")
            _LEDGER.ok("style", "风格包解析", str(script["_style"].get("style")))
            # 这里**不能**先 write_json()：带了 style 就落盘的账本只有 「stale+style」两条，
            # 随后 _finish_gates 的合并读到的是这份半成品，上一轮 --stage all 的 G4–G13
            # 反而捡不回来（实测：15 条被覆盖成 2 条）。合并与落盘统一交给 _finish_gates。
            # 不能无条件 return 0：--strict-gates 下 skipped 会让 _finish_gates 返回 1，
            # 账本里也可能已经有 fail —— 门禁结论必须落到退出码，否则 CI 把失败当成功。
            rc = _finish_gates(a)
            return 1 if (rc or _LEDGER.fails()) else 0

    if stage in ("all", "tts"):
        _t0 = _stage_begin("tts")
        lines = st_tts(script, a.work, force=a.force_tts)
        _stage_end("tts", _t0, n_tts=len(lines) if isinstance(lines, list) else None)
        # 既有行为：单跑 tts 也会排一次轴（tts.json 的时长信息要用），这里一并计时。
        _t0 = _stage_begin("layout")
        tl = st_layout(script, a.work, lines)
        _stage_end("layout", _t0)
    if stage == "layout":
        _t0 = _stage_begin("layout")
        _need(os.path.exists(tts_p), "没有 tts.json，先跑 --stage tts")
        tl = st_layout(script, a.work)
        _stage_end("layout", _t0)
    # score 必须排在 cues 前面：cues 里的 beat:/bar: 锚点要对着**这一版的** music.wav
    # 解拍，而 cues 会顺手触发一次节拍分析并把网格写进 work/beat_data.json。
    # 过去是 cues → score，于是网格建在上一轮的 music.wav 上，score 一重生成音乐，
    # 网格就与当前音乐对不上了（G14 的 musicFp 校验会直接红；改内容指纹导致配乐种子
    # 变化时尤其稳定复现 —— 实测改 scenes.py 后 --stage all 必红）。
    # 两者没有相互依赖：score 只读 script，cues 只读 script + timeline，所以换序安全。
    if stage in ("all", "score"):
        tl = tl if stage == "all" else ensure_tl()
        _t0 = _stage_begin("score")
        st_score(script, a.work, tl)
        _stage_end("score", _t0)
    # beats 也必须在 score 之后：它分析的就是 music.wav，排前面会拿到上一轮的音乐。
    # （cues 里也会按需触发一次分析，但那条路是"发现指纹不符才重算"的兜底，
    #   正常链路应该一次建对，而不是先建错再修。）
    if stage in ("all", "beats"):
        _t0 = _stage_begin("beats")
        st_beats(script, a.work)
        _stage_end("beats", _t0)
    if stage in ("all", "cues"):
        tl = tl if stage == "all" else ensure_tl()
        _t0 = _stage_begin("cues")
        cues = st_cues(script, a.work, tl, engine=engine,
                       deterministic=bool(a.deterministic))
        _stage_end("cues", _t0,
                   n_cues=(len((cues or {}).get("cues") or []) if isinstance(cues, dict) else None))
    if stage in ("all", "sfx"):
        tl = tl if stage == "all" else ensure_tl()
        _t0 = _stage_begin("sfx")
        st_sfx(script, a.work, tl)
        _stage_end("sfx", _t0)
    if stage in ("all", "audio"):
        tl = tl if stage == "all" else ensure_tl()
        _need(all(s.get("path") for s in tl["scenes"]), "timeline 里没有旁白路径，先跑 --stage tts")
        missing = [s.get("id") for s in tl["scenes"] if not os.path.exists(str(s.get("path") or ""))]
        _need(not missing, "旁白文件不存在：%s（tts 目录被删/挪过？重新跑 --stage tts）"
              % (missing[:6],))
        _t0 = _stage_begin("audio")
        st_audio(tl, a.work, script)
        _stage_end("audio", _t0)

    if stage == "stills":
        # 母版预览是"上手第一件事"，可它需要 timeline。干净目录直接 SystemExit 的话，
        # 文档三步上手就把它排在第 4 步（照抄必失败）。所以这里自动补前置：
        # 缺 tts.json 就真合成一次旁白（要联网），缺 timeline 就排一次轴——
        # 但每一步都**明说**自己在补什么，不偷偷跑。
        # 自动补的这几步也要 _stage_begin/_stage_end：否则 manifest 里只有 stills 一条记录，
        # 下次 --stage tts 会看到 tts.json 在、账本里没有 tts 记录 -> 误报「接手旧 work」。
        if not os.path.exists(tts_p):
            print("[stills] 没有 tts.json，自动先跑 --stage tts（需要联网合成旁白）")
            _t0 = _stage_begin("tts")
            lines = st_tts(script, a.work, force=a.force_tts)
            _stage_end("tts", _t0, n_tts=len(lines) if isinstance(lines, list) else None)
            _t0 = _stage_begin("layout")
            tl_tmp = st_layout(script, a.work, lines)
            _stage_end("layout", _t0)
            tl = tl_tmp
        elif not os.path.exists(tl_p):
            print("[stills] 没有 timeline.json，自动先跑 --stage layout")
            _t0 = _stage_begin("layout")
            tl = st_layout(script, a.work)
            _stage_end("layout", _t0)
        else:
            tl = ensure_tl()
        mod = load_scenes()
        specs = [x.strip() for x in a.stills.split(",") if x.strip()] if a.stills else None
        _t0 = _stage_begin("stills")
        made = st_stills(tl, a.work, mod, script, specs)
        _stage_end("stills", _t0)
        # --stills 的请求数与实出数必须对账：st_stills 遇到不存在的 id 只 print 一行
        # [skip] 就继续，旧实现因此会"部分出图 + 退出码 0"——CI 以为要的图都出了。
        missing = []
        if specs:
            known = {str(s.get("id")) for s in (tl.get("scenes") or [])}
            requested = [sp.split(":", 1)[0].strip() for sp in specs]
            missing = [sid for sid in requested if sid not in known]
        short = bool(specs) and len(made or []) != len(specs)
        ls_detail = "%d 张（要人看过才算过：--stage accept --gate stills）" % len(made or [])
        if short:
            ls_detail += ("；--stills 请求 %d 张，实出 %d 张%s"
                          % (len(specs), len(made or []),
                             ("，缺失 id：" + "、".join(missing)) if missing else ""))
        _LEDGER.add("stills", "母版静帧已产出",
                    GT.OK if (made and not short) else GT.FAIL, ls_detail)
        # 0 张静帧 = fail 门禁：无条件 return 0 的话，--stills 写错 id 会
        # "全部跳过 + 退出码 0"，CI 看不出根本没出图。部分缺失同理——请求 3 张只出 1 张
        # 也必须失败，否则"少了一张"只能靠人翻目录才能发现。
        if short:
            print("[stills] --stills 请求 %d 张，实出 %d 张%s"
                  % (len(specs), len(made or []),
                     ("；缺失的场景 id：%s（timeline.json 的 scenes[].id 里没有）"
                      % "、".join(missing)) if missing
                     else "；数量不符但 id 都在，检查场景是否被跳过"))
        rc = _finish_gates(a)
        return 1 if (short or rc or _LEDGER.fails()) else 0

    if stage == "review":
        # 独立终检包：只读成片 + timeline + 门禁账本，不重渲、不改任何既有产物。
        # 不并进 --stage all：评审包是"交付前的一次独立动作"，跑在 all 里会让
        # 它变成流程的一部分（那就不独立了），而且多数单 stage 复跑用不到帧图。
        _t0 = _stage_begin("review")
        st_review(ensure_tl(), a.work, script, a.out, report_path=_report_path(a))
        _stage_end("review", _t0)
        rc = _finish_gates(a)
        return 1 if (rc or _LEDGER.fails()) else 0

    if stage == "jianying":
        # 剪映导出**刻意不进 --stage all**：它要一份「干净画面」plate（--no-subs 出来的），
        # 而 all 出的是带字幕的成片。把它塞进 all 只会每次都降级、还容易让人以为
        # "跑完 all 就有草稿了"。它是出口，不是出片必经环节。
        ensure_tl()
        _t0 = _stage_begin("jianying")
        st_jianying(a.work, plate=a.plate)
        _stage_end("jianying", _t0)
        rc = _finish_gates(a, persist=False)
        return 1 if (rc or _LEDGER.fails()) else 0

    if stage == "editlist":
        ensure_tl()
        _t0 = _stage_begin("editlist")
        st_editlist(script, a.work, out_mp4=a.out)
        _stage_end("editlist", _t0)
        rc = _finish_gates(a, persist=False)
        return 1 if (rc or _LEDGER.fails()) else 0

    if stage == "qa":
        # qa 不重渲、也不重新合成：缺成片就直接报错；缺 scenes.py 只丢参考帧、不阻断质检。
        tl = ensure_tl()
        # mux 的产出路径由 --out 决定，qa 读的是同一个 --out：提示必须把它写出来，
        # 否则「out/portrait.mp4 明明在，qa 却说没有 out/film.mp4」，人只能靠猜。
        _need(os.path.exists(a.out),
              "没有成片 %s，先跑 --stage mux --out %s（qa 读的就是同一个 --out，两条命令的 --out 必须一致）"
              % (a.out, a.out))
        mod = load_scenes(strict=False) if engine == "pil" else None
        # 单跑 --stage qa 时 script 里没有 _style（它是 style stage 注入的内存对象），
        # 而 G13 的采集要真的重渲关键帧，scenes._plan() 会 fail-closed 抛错 → 整条门禁
        # 静默降级成 skipped：同一条门禁在 --stage all 里查、单独跑 qa 时不查。
        # 这里按需解析一次（幂等），失败不阻断 QA（G13 会自己记 skipped 并写清原因）。
        if not isinstance(script.get("_style"), dict):
            try:
                script["_style"] = resolve_style(script, a.work)
            except SystemExit as _e:
                print("   [WARN] 没解析出 design（G13 版式门禁会记 skipped）：%s" % _e)
        _t0 = _stage_begin("qa")
        st_qa._llm_routing = a.llm_routing
        st_qa._llm_cache_min = a.llm_cache_min
        st_qa._llm_output_budget = a.llm_output_budget
        st_qa._changecheck = _changecheck_cli(a)
        errs = st_qa(a.out, tl, a.work, scenes_mod=mod, script=script,
                     vmaf_mode=("off" if a.qa_quick and not a.vmaf else a.vmaf),
                     asr_skip=bool(a.qa_quick or a.no_asr), engine=engine,
                     platform=a.platform)
        _stage_end("qa", _t0)
        _check_signoff("qa")
        rc = _finish_gates(a)
        return 1 if (errs or rc) else 0

    if stage in ("all", "frames", "mux"):
        # ---- 提案闸：出片前必须先有已确认的设计 ----
        # 放在最前面（before ensure_tl/preflight/st_frames）：渲完再拦等于白渲。
        if stage in ("all", "frames") and not _proposal_gate_done:
            if not _proposal_gate(a):
                return 1
        tl = tl if stage == "all" else ensure_tl()
        audio = os.path.join(a.work, "audio.wav")
        silent = os.path.join(a.work, "silent.mp4")
        mod = None
        if stage in ("all", "frames"):
            # 渲染帧本身不需要音频（silent.mp4 是无声的）。只有 --stage all 才要求
            # audio.wav 已经在前面阶段生成——否则 --stage frames 在空 work 目录会白渲全片再挂掉。
            if stage == "all":
                _need(os.path.exists(audio), "混音阶段异常：audio.wav 未生成")
            if not _run_preflight(script, a.work, engine, tl=tl,
                                  skip=bool(a.no_preflight)):
                print("\n[渲染前预检未过] 按上面逐条修；确认要硬跑加 --no-preflight（会留痕）")
                return 1
            if engine == "pil":
                mod = load_scenes()
            _t0 = _stage_begin("frames")
            if a.frame_chunks:
                script = dict(script, chunk_mode="chunk")
            silent = st_frames(tl, a.work, mod, script, jobs=a.jobs, resume=a.resume,
                               reset_segments=bool(a.reset_segments),
                               segments=a.segments, only_stale=bool(a.only_stale),
                               engine=engine, deterministic=bool(a.deterministic))
            _stage_end("frames", _t0, frames=int(tl["frames"]))
            if stage == "frames":
                _LEDGER.ok("frames", "逐帧渲染", "%d 帧（%s）" % (int(tl["frames"]), engine))
                # 同上：strict-gates 下 skipped 也要反映到退出码（只看 fails() 会漏掉它）。
                rc = _finish_gates(a)
                return 1 if (rc or _LEDGER.fails()) else 0
        if stage in ("all", "mux"):
            # mux 只需要 silent.mp4 + audio.wav：不加载 scenes.py（缺场景模块也能合成）
            _need(os.path.exists(silent), "没有 silent.mp4，先跑 --stage frames")
            _need(os.path.exists(audio), "没有 audio.wav，先跑 --stage audio")
            _t0 = _stage_begin("mux")
            film = st_mux(silent, audio, a.out, script)
            _stage_end("mux", _t0)
            _check_signoff("mux")
            if stage == "mux":
                _LEDGER.ok("mux", "合成（视频流 copy + loudnorm）", a.out)
                # 同上：strict-gates 下 skipped 也要反映到退出码（只看 fails() 会漏掉它）。
                rc = _finish_gates(a)
                return 1 if (rc or _LEDGER.fails()) else 0
            if stage == "all":
                _t0 = _stage_begin("qa")
                st_qa._llm_routing = a.llm_routing
                st_qa._llm_cache_min = a.llm_cache_min
                st_qa._llm_output_budget = a.llm_output_budget
                st_qa._changecheck = _changecheck_cli(a)
                errs = st_qa(film, tl, a.work, scenes_mod=mod, script=script,
                             vmaf_mode=("off" if a.qa_quick and not a.vmaf else a.vmaf),
                             asr_skip=bool(a.qa_quick or a.no_asr), engine=engine,
                             platform=a.platform)
                _stage_end("qa", _t0)
                rc = _finish_gates(a)
                if errs or rc:
                    print("\n[质检未过] 成片已生成但没有通过门禁，按上面 [FAIL] 逐条修。")
                    return 1
                # editlist 排在 qa 之后：它要把 cues.json 的音效落点一起写进表，
                # 放到 cues 之前会得到一份「音效列全是 —」的错表（实测过）。
                # 它只读产物、不改任何东西，所以不影响上面的门禁结论。
                _t0 = _stage_begin("editlist")
                st_editlist(script, a.work, out_mp4=a.out)
                _stage_end("editlist", _t0)
                if not getattr(a, "no_publish", False):
                    _t0 = _stage_begin("publish")
                    st_publish(a.script, a.work, a.out)
                    _stage_end("publish", _t0)
                else:
                    # 显式 --no-publish：记一笔跳过标记，让 make.py next 不再反复要求补物料。
                    print("== Publish kit (Bilibili)：本次显式跳过（--no-publish）")
                    try:
                        with open(os.path.join(a.work, "publish.json"), "w", encoding="utf-8") as _fh:
                            json.dump({"ok": True, "skipped": True, "reason": "--no-publish"}, _fh,
                                      ensure_ascii=False, indent=2)
                    except OSError:
                        pass
                return 0
    # 所有 stage 统一收尾：落 gates.json + QC-REPORT.md，并按门禁结果给退出码。
    # 只有 style/frames/mux/qa 这几条分支自己调 _finish_gates 时，其余
    # （tts/layout/cues/score/sfx/audio/stills）会落在这行 return 0——于是 ledger 里
    # 记的 fail 传不到退出码，"门禁失败 -> 非 0"这个承诺按 stage 不同行为不一样。
    # 默认路径不受影响：没有 fail（且没开 --strict-gates）时 _finish_gates 返回 0。
    rc = _finish_gates(a, persist=(stage in _PERSIST_STAGES))
    return 1 if (rc or _LEDGER.fails()) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Ctrl-C：给「能不能续跑」的明确答复，而不是甩 traceback 或静默退出 130。
        # 分块渲染先写 _part_ 再改名，所以中断不会留下被 --resume 误认的半截分块；
        # 已完成的段下次加 --resume 直接复用，残留的 _part_ 会被自动清掉。
        _setup_stdio()
        print("\n[中断] 收到 Ctrl-C，本次运行已停止。", file=sys.stderr)
        print("  已完成的产物都留在 work/ 里：分块渲染请加 --resume 续跑"
              "（半成品段不会被当成完成段复用）。", file=sys.stderr)
        sys.exit(130)
    except RuntimeError as e:
        # 领域错误（音视频时长不符 / 分块缺口 / 编码失败 / TTS 重试耗尽 …）给一句话，
        # 不要甩 Python traceback；要完整栈就 set RENDER_DEBUG=1。
        if os.environ.get("RENDER_DEBUG"):
            raise
        _setup_stdio()
        print("\n[ERROR] %s" % e, file=sys.stderr)
        print("  （要看完整 traceback：set RENDER_DEBUG=1 后重跑）", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        if os.environ.get("RENDER_DEBUG"):
            raise
        _setup_stdio()
        print("\n[ERROR] 文件/目录操作失败：%s" % e, file=sys.stderr)
        print("  （要看完整 traceback：set RENDER_DEBUG=1 后重跑）", file=sys.stderr)
        sys.exit(1)
