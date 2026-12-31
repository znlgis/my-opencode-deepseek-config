# -*- coding: utf-8 -*-
"""series.py — 视频合集（系列）生产：一次确认风格锚点，每集派生、出片、验收。

定位：单集管线（propose/render/gates）保持不变；本脚本只新增『系列层』：
  1) series.json            合集清单、集序、格式、一致性档位、模板、QA 阈值
  2) series/style.json      已确认冻结的系列风格锚点（一份完整 design DSL）
  3) series/proposal.json   系列级候选与确认记录（候选含多集预览联系表）
  4) episodes/<id>/work/    每集 design.json（从锚点派生）+ proposal.json（绑定锚点）
  5) series/gates.json / QC-REPORT.md / review/   系列门禁 S1–S5、报告、评审包

命令：new / add / remove / reorder / propose / confirm / plan / render / verify / next / status / report / publish

边界与 P1-9 扩展（2026-12）：
  * draw（默认）：零素材自绘线（design + scenes.py + film.json），每集从锚点派生 design；
    任何单集与锚点的偏离都必须写入 episodes/<id>/series-overrides.json（按档位白名单校验），不允许手改 design.json。
  * footage（episodes[].mode="footage"）：画面来自 footage.json 登记的素材 + EDL；系列锚点**不派生视觉 design**，
    只锁声音/节奏/字幕/叠加风格参数（见 _footage_anchor_issues）：footage.json 的 audio.voice、audio.music 参数、
    voice_duck_db、pacing.lead/tail、subtitle.size/family 必须与锚点一致；单集出片复用 footage.py 全链与 F1–F9 门禁。
  * hybrid（episodes[].mode="hybrid"）：素材打底 + overlay.json 小面积叠加（compose.py 形态 3）；
    锚点锁同一套声音/节奏/字幕/叠加参数；S1 校验 footage.json/overlay.json 均合法且 F-gates 存在。
  * 未知 mode 或未声明 mode 的集出现 footage.json/overlay.json 仍按旧规则拒绝（不静默绕过锚点）。
  * --from-episode <id>：只读反提——从一集已验收成片（design.json + film.json）生成系列锚点候选提案，需人工 confirm，绝不自动覆盖 style.json。
"""
from __future__ import annotations

import argparse
import copy
import difflib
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

# 必须在任何业务 import（filmkit / designkit / previewkit）之前：--layout 落到环境变量。
from _bootstrap import early_layout  # noqa: E402

early_layout()

SCHEMA = 1
SERIES_FILE = "series.json"
SERIES_DIR = "series"
STYLE_NAME = "style.json"
PROPOSAL_NAME = "proposal.json"
STATE_NAME = "state.json"
GATES_NAME = "gates.json"
REPORT_NAME = "QC-REPORT.md"
RENDER_REPORT_NAME = "render-report.json"

LEVELS = ("strict", "balanced", "loose")
TOP_KEYS = ("schema", "id", "title", "brief", "level", "format", "templates",
            "qa", "publish", "episodes", "_comment")
FORMAT_KEYS = ("layout", "video", "platform", "episode_seconds", "_comment")
VIDEO_KEYS = ("width", "height", "fps")
EP_KEYS = ("id", "order", "title", "mode", "script", "work", "out", "dir", "overrides", "_comment")
# 单集产线模式：draw=零素材自绘（默认）；footage=素材剪辑；hybrid=素材打底+overlay 叠加（compose 形态 3）。
EP_MODES = ("draw", "footage", "hybrid")
TEMPLATE_INTRO_KEYS = ("enabled", "text", "sub", "big", "kicker", "chapter", "type", "kind", "_comment")
TEMPLATE_OUTRO_KEYS = ("enabled", "next_preview", "next_text", "next_sub", "next_big", "next_kicker",
                       "next_chapter", "next_type", "next_kind", "end_text", "end_sub", "end_big",
                       "end_kicker", "end_chapter", "end_type", "end_kind", "_comment")
PUBLISH_KEYS = ("cover", "index", "description", "platforms", "_comment")

# 与 layoutkit / filmkit 的允许画幅同源（横屏只许 16:9 下采样、竖屏只许 9:16 下采样）。
# series_selftest 会与 designkit.SIZES / FPSES 对照，漂移当场红。
VIDEO_SIZES = {
    "landscape": ((1920, 1080), (1280, 720), (960, 540)),
    "portrait": ((1080, 1920), (720, 1280), (540, 960)),
}
FPSES = (24, 25, 30, 50, 60)

# 模板注入行的固定 id：不能与用户剧本里的 id 撞车；filmcheck 的 ID_RE 只认 [A-Za-z0-9_.-]。
INTRO_ID = "sx-intro"
NEXT_ID = "sx-next"
FINALE_ID = "sx-finale"
RESERVED_IDS = (INTRO_ID, NEXT_ID, FINALE_ID)

# 单集 film.json 里会绕过系列锚点（或让单集与系列失配）的字段：一律拒绝，由锚点 / 模板统一管理。
# 值是给用户看的原因；哪怕写了空值也拒绝（避免『我写了以为生效』）。
FORBIDDEN_FILM_KEYS = {
    "design": "内联 design 会绕过系列锚点与提案；请删掉，改由 series/style.json 派生",
    "style": "film.style 已废弃且不受系列支持；外观只来自系列锚点",
    "voice": "顶层 voice 会与系列声线冲突；声线由系列锚点 audio.voice 锁定",
    "rate": "语速属于系列声音身份；由锚点 voice policy / 台词长度控制，删掉顶层 rate",
    "pitch": "音高属于系列声音身份；删掉顶层 pitch",
    "bpm": "配乐参数由系列锚点锁定；删掉顶层 bpm",
    "seed": "配乐 seed 由系列按集派生；删掉顶层 seed",
    "music": "film.music 会覆盖系列锚点的配乐参数；删掉，改由锚点控制",
    "sfx": "film.sfx 会覆盖系列锚点的音效参数；删掉，改由锚点控制",
    "whoosh": "whoosh 属于声音设计；由锚点 sfx / cues 统一管理",
    "whoosh_amp": "whoosh_amp 属于声音设计；由锚点统一管理",
    "lead": "节奏由系列锚点 pacing 锁定；如需逐句停留请写 lines[].hold",
    "tail": "节奏由系列锚点 pacing 锁定；如需逐句留白请写 tail_map",
    "min_dur": "节奏由系列锚点 pacing 锁定",
    "hold": "节奏由系列锚点 pacing 锁定；逐句停留请写 lines[].hold",
    "pacing": "节奏由系列锚点 pacing 锁定；删掉顶层 pacing",
    "visual": "视觉由系列锚点 visual 锁定；删掉顶层 visual",
}

# 档位与可覆盖白名单（series-overrides.json 的 design 块）。
OVERRIDE_BALANCED = ("structure.target_sec", "structure.target_mode", "audio.music.seed",
                     "visual.layout", "visual.layout_cycle")
OVERRIDE_LOOSE = OVERRIDE_BALANCED + ("audio.music.bpm", "audio.music.mood", "visual.palette")

ADVISORY_IDS = ("G16",)
# S4 允许单集 skipped 且不视为"未完成"的门禁：这些项在真实单集里按设计就可能没执行，
# 若一律算未完成，`verify --strict --full-qa` 在真实成片上永远过不了（2026-12-28 真实端到端暴露）。
#   signoff : 人工签核/审片闭环属于单集交付流程（make.py verify --delivery / reviewloop），不在系列闸门
#   G9      : pil 路线无 events 字段时帧级深检按设计 skipped（自带 deep 告警见单集 QC）
#   G14     : 非卡点片无 beat/bar 锚点，没有判定对象
#   G16     : LLM 成本 advisory
#   G17     : 未指定平台时为 n/a（若系列声明了 platform，_gate_s4 会单独强制要求 G17）
# G11/G12 在 --full-qa 下仍必须 pass；G4/G5 等硬门禁 skipped 仍按未完成阻断。
S4_SKIPPABLE_IDS = ("signoff", "G9", "G14", "G16", "G17")


class NeedUser(Exception):
    """需要用户补输入 / 做选择（CLI 退出码 2）。"""


class Failure(Exception):
    """执行失败（CLI 退出码 1）。"""


# ============================================================================
# 一、通用读写 / 指纹 / 时间
# ============================================================================

_TMP_SEQ = [0]


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha(obj, n=16):
    return hashlib.sha1(_canonical(obj).encode("utf-8")).hexdigest()[:n]


def _sha1_bytes(data, n=16):
    return hashlib.sha1(data).hexdigest()[:n]


def _sha1_text(text, n=16):
    return _sha1_bytes(text.encode("utf-8"), n)


def _sha1_file(path, n=16):
    """文件内容指纹（sha1）；缺失返回 'missing'。"""
    try:
        h = hashlib.sha1()
        with open(str(path), "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:n]
    except OSError:
        return "missing"


def _sha256_file(path):
    h = hashlib.sha256()
    with open(str(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json(path, default=None):
    """读 JSON：缺失返回 default；坏 JSON 抛 Failure（调用方按场景包装）。"""
    try:
        with open(str(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as e:
        raise Failure("%s 读不出来：%s" % (path, e)) from e


def _atomic_write(path, text):
    d = os.path.dirname(os.path.abspath(str(path)))
    if d:
        os.makedirs(d, exist_ok=True)
    _TMP_SEQ[0] += 1
    tmp = "%s.part-%d-%d" % (path, os.getpid(), _TMP_SEQ[0])
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        # Windows 上 os.replace 可能遇到目标文件被编辑器/杀软短暂占用（WinError 5/32）：
        # 做极短重试；仍失败则清掉临时文件再抛出，绝不在盘上留 .part-* 垃圾。
        last = None
        for attempt in range(6):
            try:
                os.replace(tmp, str(path))
                return
            except PermissionError as e:
                last = e
                time.sleep(0.05 * (attempt + 1))
        raise last
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _write_json(path, obj):
    _atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=1) + "\n")


def _clip(text, n):
    s = str(text or "")
    return s if len(s) <= n else s[:max(0, n - 1)] + "…"


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _unknown_keys(obj, allowed, path, bad):
    if isinstance(obj, dict):
        for k in obj:
            if k not in allowed and not str(k).startswith("_"):
                bad.append("%s 有未知键 %r（只认 %s）" % (path, k, " / ".join(allowed)))


def _safe_rel(p, what):
    """系列配置里的路径必须是合集根内的相对路径：拒绝绝对路径与 .. 逃逸。"""
    if not isinstance(p, str) or not p.strip():
        return "%s 必须是非空相对路径" % what
    s = p.replace("\\", "/")
    if s.startswith("/") or re.match(r"^[A-Za-z]:", s) or os.path.isabs(p):
        return "%s 必须是合集根内的相对路径（收到绝对路径 %r）" % (what, p)
    parts = [x for x in s.split("/") if x not in ("", ".")]
    if any(x == ".." for x in parts):
        return "%s 不允许包含 ..（不能逃出合集根）：%r" % (what, p)
    return ""


# ============================================================================
# 二、series.json 契约、默认值、路径解析
# ============================================================================

def _default_templates():
    return {
        "intro": {
            "enabled": True,
            "type": "hero",
            "kind": "hook",
            "chapter": "00 · 系列开场",
            "kicker": "SERIES",
            "text": "欢迎来到《{series_title}》，第 {episode_no} 集：{episode_title}。",
            "sub": "《{series_title}》· 第 {episode_no} 集",
            "big": "{episode_title}",
        },
        "outro": {
            "enabled": True,
            "next_preview": True,
            "next_chapter": "99 · 下集预告",
            "next_kicker": "NEXT",
            "next_text": "下一集，{next_title}，我们接着讲。",
            "next_sub": "下一集 · {next_title}",
            "next_big": "{next_title}",
            "end_chapter": "99 · 合集完结",
            "end_kicker": "FINALE",
            "end_text": "《{series_title}》合集完结，感谢一路同行。",
            "end_sub": "合集完结 · 感谢观看",
            "end_big": "合集完结",
        },
    }


def _default_qa(episode_seconds, layout):
    sec = float(episode_seconds)
    return {
        "duration_min": round(sec * 0.6, 2),
        "duration_max": round(sec * 1.5, 2),
        "avg_scene_min": 1.2,
        "avg_scene_max": 16.0,
        "cps_min": 2.8,
        "cps_max": 6.8,
        "sub_min_dur": 0.5,
        "sub_cps_max": 9.0,
        "duration_spread_max": 1.8,
        "duplicate_line_max": 0,
        "opening_similarity_max": 0.92,
        "loudness_min": -17.0,
        "loudness_max": -15.0,
        "true_peak_max": -1.0,
    }


def _default_intro_line():
    return copy.deepcopy(_default_templates()["intro"])


def _qa(series):
    fmt = series["format"]
    out = _default_qa(fmt.get("episode_seconds", 45.0), fmt.get("layout", "landscape"))
    if isinstance(series.get("qa"), dict):
        out.update(copy.deepcopy(series["qa"]))
    return out


def _templates(series):
    base = _default_templates()
    got = series.get("templates") if isinstance(series.get("templates"), dict) else {}
    for key in ("intro", "outro"):
        if isinstance(got.get(key), dict):
            base[key].update(copy.deepcopy(got[key]))
    return base


def _publish_cfg(series):
    base = {"cover": True, "index": True, "description": "", "platforms": []}
    if isinstance(series.get("publish"), dict):
        base.update(copy.deepcopy(series["publish"]))
    return base


def _norm_episode_id(raw):
    s = str(raw or "").strip().lower()
    return s


def _episode_paths(root, ep):
    """解析一集的路径（全部返回绝对路径），默认相对合集根。"""
    root = os.path.abspath(str(root))
    eid = str(ep["id"])
    dir_rel = str(ep.get("dir") or os.path.join("episodes", eid)).replace("\\", "/")
    script_rel = str(ep.get("script") or os.path.join(dir_rel, "film.json")).replace("\\", "/")
    work_rel = str(ep.get("work") or os.path.join(dir_rel, "work")).replace("\\", "/")
    out_rel = str(ep.get("out") or os.path.join(dir_rel, "out", eid + ".mp4")).replace("\\", "/")
    ov_rel = str(ep.get("overrides") or os.path.join(dir_rel, "series-overrides.json")).replace("\\", "/")

    def _abs(p):
        return os.path.normpath(os.path.join(root, p))

    return {
        "dir": _abs(dir_rel),
        "script": _abs(script_rel),
        "work": _abs(work_rel),
        "out": _abs(out_rel),
        "overrides": _abs(ov_rel),
        "design": os.path.join(_abs(work_rel), "design.json"),
        "proposal": os.path.join(_abs(work_rel), "proposal.json"),
        "effective": os.path.join(_abs(work_rel), "series-film.json"),
        "timeline": os.path.join(_abs(work_rel), "timeline.json"),
        "gates": os.path.join(_abs(work_rel), "gates.json"),
        "qc": os.path.join(os.path.dirname(_abs(out_rel)), "QC-REPORT.md"),
        "sub": os.path.join(_abs(work_rel), "sub.srt"),
    }


def _sorted_episodes(series):
    eps = series.get("episodes") if isinstance(series.get("episodes"), list) else []
    return sorted(eps, key=lambda e: (int(e.get("order") or 0), str(e.get("id") or "")))


def _episode_mode(ep):
    """单集产线模式：缺省 draw（旧 series.json 完全兼容）；未知值按 draw 处理（validate_series 已拦）。"""
    m = str((ep or {}).get("mode") or "draw").strip().lower()
    return m if m in EP_MODES else "draw"


def _episode_asset(root, ep, name):
    """定位单集素材线产物（footage.json / overlay.json）：episodes/<id>/<name> 优先，其次 work/<name>。
    两处都有时以集目录为准（S1 只认这一份，避免两处不一致时按旧副本出片）。"""
    pp = _episode_paths(root, ep)
    for base in (pp["dir"], pp["work"]):
        p = os.path.join(base, name)
        if os.path.isfile(p):
            return p
    return os.path.join(pp["dir"], name)


def validate_series(doc):
    """返回问题列表（空 = 通过）。fail-closed：未知键、越界、路径逃逸全部报出。"""
    bad = []
    if not isinstance(doc, dict):
        return ["series.json 必须是 JSON 对象"]
    _unknown_keys(doc, TOP_KEYS, "series", bad)
    if doc.get("schema") != SCHEMA:
        bad.append("schema 必须是整数 %d，收到 %r" % (SCHEMA, doc.get("schema")))
    sid = doc.get("id")
    if not isinstance(sid, str) or not re.match(r"^[a-z0-9][a-z0-9._-]{1,63}$", sid):
        bad.append("id=%r 必须匹配 ^[a-z0-9][a-z0-9._-]{1,63}$" % (sid,))
    title = doc.get("title")
    if not isinstance(title, str) or not title.strip():
        bad.append("title 必须是非空字符串")
    if "brief" in doc and not isinstance(doc.get("brief"), str):
        bad.append("brief 必须是字符串")
    if doc.get("level") not in LEVELS:
        bad.append("level=%r 必须是 %s" % (doc.get("level"), " / ".join(LEVELS)))
    fmt = doc.get("format")
    if not isinstance(fmt, dict):
        bad.append("format 必须是对象")
        fmt = {}
    else:
        _unknown_keys(fmt, FORMAT_KEYS, "format", bad)
        layout = fmt.get("layout")
        if layout not in ("landscape", "portrait"):
            bad.append("format.layout 必须是 landscape / portrait，收到 %r" % (layout,))
        vid = fmt.get("video")
        if not isinstance(vid, dict):
            bad.append("format.video 必须是对象 {width,height,fps}")
            vid = {}
        else:
            _unknown_keys(vid, VIDEO_KEYS, "format.video", bad)
            w, h, fps = vid.get("width"), vid.get("height"), vid.get("fps")
            if not (_is_int(w) and _is_int(h) and _is_int(fps)):
                bad.append("format.video.width / height / fps 必须是整数")
            elif layout in VIDEO_SIZES:
                if (w, h) not in VIDEO_SIZES[layout]:
                    bad.append("format.video=%dx%d 不在 %s 允许画幅 %s 内（只许同比例下采样）"
                               % (w, h, layout, list(VIDEO_SIZES[layout])))
                if fps not in FPSES:
                    bad.append("format.video.fps=%r 不在允许帧率 %s 内" % (fps, list(FPSES)))
        plat = fmt.get("platform", "")
        if plat not in (None, ""):
            if not isinstance(plat, str):
                bad.append("format.platform 必须是字符串")
            else:
                try:
                    import platforms as PLT
                    if PLT.canonical_id(plat) is None:
                        bad.append("format.platform=%r 不是已知平台 id（platforms.py）" % (plat,))
                except Exception:
                    pass
        sec = fmt.get("episode_seconds")
        if not _is_num(sec) or not (3.0 <= float(sec) <= 1800.0):
            bad.append("format.episode_seconds 必须是 3~1800 的数字，收到 %r" % (sec,))
    # templates
    if "templates" in doc:
        tpl = doc.get("templates")
        if not isinstance(tpl, dict):
            bad.append("templates 必须是对象")
        else:
            _unknown_keys(tpl, ("intro", "outro"), "templates", bad)
            for key, allowed in (("intro", TEMPLATE_INTRO_KEYS), ("outro", TEMPLATE_OUTRO_KEYS)):
                if key in tpl:
                    blk = tpl[key]
                    if not isinstance(blk, dict):
                        bad.append("templates.%s 必须是对象" % key)
                        continue
                    _unknown_keys(blk, allowed, "templates." + key, bad)
                    if "enabled" in blk and not isinstance(blk["enabled"], bool):
                        bad.append("templates.%s.enabled 必须是布尔值" % key)
                    if key == "outro" and "next_preview" in blk and not isinstance(blk["next_preview"], bool):
                        bad.append("templates.outro.next_preview 必须是布尔值")
                    for k, v in blk.items():
                        if k in ("enabled", "next_preview") or str(k).startswith("_"):
                            continue
                        if not isinstance(v, str):
                            bad.append("templates.%s.%s 必须是字符串" % (key, k))
    # qa
    if "qa" in doc:
        qa = doc.get("qa")
        if not isinstance(qa, dict):
            bad.append("qa 必须是对象")
        else:
            base = _default_qa(fmt.get("episode_seconds", 45.0), fmt.get("layout", "landscape"))
            _unknown_keys(qa, tuple(base.keys()), "qa", bad)
            for k, v in qa.items():
                if str(k).startswith("_"):
                    continue
                if not _is_num(v):
                    bad.append("qa.%s 必须是数字" % k)
            q = dict(base)
            q.update(qa)
            if "duration_min" in qa and _is_num(q.get("duration_min")):
                if not (3.0 <= float(q["duration_min"]) <= 1800.0):
                    bad.append("qa.duration_min 必须在 3~1800 秒")
            if "duration_max" in qa and _is_num(q.get("duration_max")):
                if not (3.0 <= float(q["duration_max"]) <= 1800.0):
                    bad.append("qa.duration_max 必须在 3~1800 秒")
            if _is_num(q.get("duration_min")) and _is_num(q.get("duration_max")):
                if float(q["duration_min"]) >= float(q["duration_max"]):
                    bad.append("qa.duration_min 必须小于 qa.duration_max")
            for k in ("cps_min", "cps_max", "sub_min_dur", "sub_cps_max", "duration_spread_max",
                      "avg_scene_min", "avg_scene_max"):
                if _is_num(q.get(k)) and float(q[k]) <= 0:
                    bad.append("qa.%s 必须大于 0" % k)
            if _is_num(q.get("cps_min")) and _is_num(q.get("cps_max")) and float(q["cps_min"]) >= float(q["cps_max"]):
                bad.append("qa.cps_min 必须小于 qa.cps_max")
            if _is_num(q.get("loudness_min")) and _is_num(q.get("loudness_max")) and float(q["loudness_min"]) >= float(q["loudness_max"]):
                bad.append("qa.loudness_min 必须小于 qa.loudness_max")
    if "publish" in doc:
        pub = doc.get("publish")
        if not isinstance(pub, dict):
            bad.append("publish 必须是对象")
        else:
            _unknown_keys(pub, PUBLISH_KEYS, "publish", bad)
            for k in ("cover", "index"):
                if k in pub and not isinstance(pub[k], bool):
                    bad.append("publish.%s 必须是布尔值" % k)
            if "description" in pub and not isinstance(pub["description"], str):
                bad.append("publish.description 必须是字符串")
            if "platforms" in pub:
                pls = pub.get("platforms")
                if not isinstance(pls, list) or any(not isinstance(x, str) or not x.strip() for x in pls):
                    bad.append("publish.platforms 必须是非空字符串数组")
                else:
                    try:
                        import platforms as PLT
                        for x in pls:
                            if PLT.canonical_id(x) is None:
                                bad.append("publish.platforms 里的 %r 不是已知平台 id（platforms.py）" % (x,))
                    except Exception:
                        pass
    # episodes
    eps = doc.get("episodes")
    if not isinstance(eps, list) or not eps:
        bad.append("episodes 必须是非空数组（合集至少 1 集）")
    else:
        ids, orders = [], []
        for i, ep in enumerate(eps):
            where = "episodes[%d]" % i
            if not isinstance(ep, dict):
                bad.append("%s 必须是对象" % where)
                continue
            _unknown_keys(ep, EP_KEYS, where, bad)
            eid = ep.get("id")
            if not isinstance(eid, str) or not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", eid):
                bad.append("%s.id=%r 必须匹配 ^[a-z0-9][a-z0-9._-]{0,31}$" % (where, eid))
            else:
                if eid in ids:
                    bad.append("episodes 里 id 重复：%r" % eid)
                ids.append(eid)
            od = ep.get("order")
            if not _is_int(od) or od < 1:
                bad.append("%s.order 必须是 >=1 的整数" % where)
            else:
                if od in orders:
                    bad.append("episodes 里 order 重复：%r" % od)
                orders.append(od)
            if not isinstance(ep.get("title"), str) or not ep.get("title", "").strip():
                bad.append("%s.title 必须是非空字符串" % where)
            if "mode" in ep and ep.get("mode") not in EP_MODES:
                bad.append("%s.mode=%r 必须是 %s" % (where, ep.get("mode"), " / ".join(EP_MODES)))
            for k in ("script", "work", "out", "dir", "overrides"):
                if k in ep:
                    msg = _safe_rel(ep[k], "%s.%s" % (where, k))
                    if msg:
                        bad.append(msg)
        if orders and sorted(orders) != list(range(1, len(orders) + 1)):
            bad.append("episodes[].order 必须是从 1 开始连续的整数（当前 %s）" % sorted(orders))
    return bad


def _series_path(arg):
    p = os.path.abspath(os.path.expanduser(str(arg or SERIES_FILE)))
    if os.path.isdir(p):
        p = os.path.join(p, SERIES_FILE)
    if not os.path.isfile(p):
        raise NeedUser("找不到合集配置 %s：先 python series.py new --title \"...\" --episodes 3，或用 --series 指定" % p)
    return p


def _load_series(arg):
    sp = _series_path(arg)
    root = os.path.dirname(sp)
    try:
        with open(sp, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise NeedUser("series.json 读不出来：%s" % e) from e
    bad = validate_series(doc)
    if bad:
        raise NeedUser("series.json 校验失败（%d 条）：\n  - %s" % (len(bad), "\n  - ".join(bad)))
    return sp, root, doc


def _layout_env(layout):
    """在懒 import designkit / previewkit / filmkit 之前把画布切到系列格式。"""
    os.environ["VIDEO_STUDIO_LAYOUT"] = "portrait" if layout == "portrait" else "landscape"


def _import_designkit(series):
    _layout_env(series["format"]["layout"])
    import designkit as DK  # noqa: PLC0415
    return DK


def _import_previewkit(series):
    _layout_env(series["format"]["layout"])
    import previewkit as PK  # noqa: PLC0415
    return PK


def _design_id(series_id, ep_id):
    base = ("%s-%s" % (series_id, ep_id)).lower()
    base = re.sub(r"[^a-z0-9._-]+", "-", base).strip("._-") or "ep"
    if not base[0].isalnum():
        base = "ep-" + base
    if len(base) > 64:
        base = base[:55] + "-" + _sha1_text(base, 8)
    if len(base) < 2:
        base = base + "-x"
    return base


def _allowed_layouts(anchor):
    vis = anchor.get("visual") if isinstance(anchor.get("visual"), dict) else {}
    out = set()
    if vis.get("layout"):
        out.add(str(vis["layout"]))
    for x in vis.get("layout_cycle") or []:
        out.add(str(x))
    return out


def _leaf_paths(obj, prefix=""):
    """override 中实际改到的字段路径：字典逐层展开，列表整体算一个叶子。"""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = (prefix + "." + str(k)) if prefix else str(k)
            if isinstance(v, dict) and v:
                out.extend(_leaf_paths(v, p))
            else:
                out.append(p)
    elif prefix:
        out.append(prefix)
    return out


def _deep_merge(base, patch):
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _diff_paths(a, b, prefix="", limit=8):
    """返回两个 JSON 值的差异路径（a 实际, b 期望）。"""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            p = (prefix + "." + str(k)) if prefix else str(k)
            if k not in a:
                out.append(p + "（缺）")
            elif k not in b:
                out.append(p + "（多出）")
            else:
                out.extend(_diff_paths(a[k], b[k], p, limit))
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append("%s（长度 %d != %d）" % (prefix or "$", len(a), len(b)))
        else:
            for i, (x, y) in enumerate(zip(a, b)):
                out.extend(_diff_paths(x, y, "%s[%d]" % (prefix, i), limit))
    elif a != b:
        out.append("%s（%r != %r）" % (prefix or "$", a, b))
    return out[:limit]


def _rgb_of(v, key):
    import stylekit as ST  # noqa: PLC0415
    return ST._color_of(v, key)


def _hue_gap(a, b):
    d = abs(float(a) - float(b)) % 360.0
    return min(d, 360.0 - d)


def _override_problems(series, anchor, merged, ov, paths):
    """校验 override 的字段白名单与取值；返回问题列表（空 = 通过）。"""
    DK = _import_designkit(series)
    bad = []
    level = series["level"]
    if level == "strict":
        return ["strict 档禁止单集 override（所有集必须与锚点完全一致）"]
    allowed = OVERRIDE_BALANCED if level == "balanced" else OVERRIDE_LOOSE
    for p in paths:
        if not any(p == a or p.startswith(a + ".") for a in allowed):
            bad.append("%s 档不允许覆盖 %s（允许：%s）" % (level, p, " / ".join(allowed)))
    if bad:
        return bad
    qa = _qa(series)
    st = merged.get("structure") if isinstance(merged.get("structure"), dict) else {}
    if "structure.target_sec" in paths:
        ts = st.get("target_sec")
        if ts is not None:
            if not _is_num(ts) or not (float(qa["duration_min"]) <= float(ts) <= float(qa["duration_max"])):
                bad.append("structure.target_sec=%r 必须在系列时长范围 [%s, %s] 秒内"
                           % (ts, qa["duration_min"], qa["duration_max"]))
    if "structure.target_mode" in paths:
        if st.get("target_mode") not in ("exact", "at_least"):
            bad.append("structure.target_mode 只能是 exact / at_least")
    if "audio.music.seed" in paths:
        seed = ((merged.get("audio") or {}).get("music") or {}).get("seed")
        if not _is_int(seed) or seed < 0:
            bad.append("audio.music.seed 必须是非负整数")
    layouts = _allowed_layouts(anchor)
    vis = merged.get("visual") if isinstance(merged.get("visual"), dict) else {}
    if "visual.layout" in paths:
        if vis.get("layout") not in layouts:
            bad.append("visual.layout=%r 不在锚点允许的版式集合 %s 内" % (vis.get("layout"), sorted(layouts)))
    if "visual.layout_cycle" in paths:
        cyc = vis.get("layout_cycle")
        if (not isinstance(cyc, list) or len(cyc) < 2
                or len(set(str(x) for x in cyc)) < 2
                or any(x not in layouts for x in cyc)):
            bad.append("visual.layout_cycle 必须是 >=2 种不同版式，且都在锚点允许集合 %s 内" % sorted(layouts))
    if "audio.music.bpm" in paths:
        bpm = ((merged.get("audio") or {}).get("music") or {}).get("bpm")
        abpm = ((anchor.get("audio") or {}).get("music") or {}).get("bpm")
        if not _is_num(bpm) or abs(float(bpm) - float(abpm)) > 12.0 + 1e-9:
            bad.append("loose 档 audio.music.bpm=%r 只能在锚点 %.1f ±12 BPM 内" % (bpm, float(abpm)))
    if "audio.music.mood" in paths:
        mood = ((merged.get("audio") or {}).get("music") or {}).get("mood")
        if mood not in DK.MOODS:
            bad.append("loose 档 audio.music.mood=%r 不在 %s 内" % (mood, " / ".join(DK.MOODS)))
    if any(p == "visual.palette" or p.startswith("visual.palette.") for p in paths):
        ap = (anchor.get("visual") or {}).get("palette") or {}
        mp = vis.get("palette") if isinstance(vis.get("palette"), dict) else {}
        try:
            import stylekit as ST  # noqa: PLC0415
            for role, limit in (("bg", 25.0), ("accent", 35.0)):
                ha = ST.rgb_to_hsv(_rgb_of(ap[role], "palette." + role))[0]
                hm = ST.rgb_to_hsv(_rgb_of(mp[role], "palette." + role))[0]
                gap = _hue_gap(ha, hm)
                if gap > limit:
                    bad.append("loose 档 palette.%s 与锚点色相差 %.1f° > %.0f°（超出同色系范围）" % (role, gap, limit))
            if DK._bg_is_dark(ap) != DK._bg_is_dark(mp):
                bad.append("loose 档 palette 不能改变底色的明暗族（深/浅必须与锚点一致）")
        except Exception as e:  # noqa: BLE001
            bad.append("palette 同色系校验失败：%s" % e)
    return bad


def derive_episode_design(series, anchor, ep, overrides=None):
    """从锚点派生一集 design：返回 (design, overridden_paths)。违反策略直接抛 NeedUser/Failure。"""
    DK = _import_designkit(series)
    d = copy.deepcopy(anchor)
    level = series["level"]
    order = int(ep["order"])
    d["id"] = _design_id(series["id"], ep["id"])
    d["label"] = _clip("%s · %s" % (anchor.get("label") or "", ep["id"]), 40)
    d["pitch"] = _clip("%s（第 %d 集：%s）" % (anchor.get("pitch") or "", order, ep["title"]), 120)
    if level != "strict":
        mu = d.setdefault("audio", {}).setdefault("music", {})
        if _is_int(mu.get("seed")):
            mu["seed"] = int(mu["seed"]) + order - 1
        vis = d.setdefault("visual", {})
        cyc = vis.get("layout_cycle")
        if isinstance(cyc, list) and len(cyc) >= 2:
            k = (order - 1) % len(cyc)
            vis["layout_cycle"] = list(cyc[k:]) + list(cyc[:k])
    paths = []
    if isinstance(overrides, dict) and isinstance(overrides.get("design"), dict):
        ov = overrides["design"]
        paths = _leaf_paths(ov)
        problems = _override_problems(series, anchor, _deep_merge(d, ov), ov, paths)
        if problems:
            raise NeedUser("单集 %s 的 series-overrides.json 不合规：\n  - %s"
                           % (ep["id"], "\n  - ".join(problems)))
        d = _deep_merge(d, ov)
    bad = DK.validate_design(d)
    if bad:
        raise NeedUser("单集 %s 的派生设计没过校验（%d 条）：\n  - %s"
                       % (ep["id"], len(bad), "\n  - ".join(bad[:10])))
    try:
        DK.design_to_plan(d)
    except Exception as e:  # noqa: BLE001
        raise NeedUser("单集 %s 的派生设计无法解析成主题：%s" % (ep["id"], e)) from e
    return d, paths


def _load_overrides(root, ep):
    """读取 episodes/<id>/series-overrides.json -> dict|None（带 hash）；坏文件抛 NeedUser。"""
    p = _episode_paths(root, ep)["overrides"]
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise NeedUser("%s 读不出来：%s" % (p, e)) from e
    if not isinstance(data, dict):
        raise NeedUser("%s 必须是 JSON 对象" % p)
    _bad = []
    _unknown_keys(data, ("schema", "reason", "design"), p, _bad)
    if _bad:
        raise NeedUser("；".join(_bad))
    if data.get("schema") != SCHEMA:
        raise NeedUser("%s 的 schema 必须是 1" % p)
    if not isinstance(data.get("reason"), str) or not data.get("reason", "").strip():
        raise NeedUser("%s 必须写非空 reason（说明为什么要偏离系列锚点）" % p)
    if not isinstance(data.get("design"), dict) or not data.get("design"):
        raise NeedUser("%s 的 design 必须是非空对象（要覆盖的设计字段）" % p)
    return {"path": p, "reason": data["reason"], "design": data["design"],
            "hash": _sha(data["design"], 16)}


# ============================================================================
# 三、系列锚点状态 / 提案状态 / 模板渲染 / 有效剧本
# ============================================================================

def _anchor_hash(series, design):
    payload = {
        "schema": SCHEMA,
        "series_id": series["id"],
        "level": series["level"],
        "format": {
            "layout": series["format"]["layout"],
            "video": series["format"]["video"],
            "platform": series["format"].get("platform") or "",
        },
        "design": {k: design.get(k) for k in ("structure", "visual", "audio", "pacing")},
    }
    return _sha(payload, 16)


def _anchor_state(series, root):
    """读取并核对 series/style.json -> {ok,status,reason,design,anchorHash,...}。只读。"""
    p = os.path.join(root, SERIES_DIR, STYLE_NAME)
    if not os.path.isfile(p):
        return {"ok": False, "status": "absent", "reason": "还没有确认系列风格锚点（series/style.json 不存在）"}
    try:
        with open(p, "r", encoding="utf-8") as fh:
            st = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        return {"ok": False, "status": "broken", "reason": "series/style.json 读不出来：%s" % e}
    if not isinstance(st, dict) or not isinstance(st.get("design"), dict):
        return {"ok": False, "status": "broken", "reason": "series/style.json 缺 design 对象"}
    DK = _import_designkit(series)
    design = st["design"]
    bad = DK.validate_design(design)
    if bad:
        return {"ok": False, "status": "broken", "reason": "系列锚点设计没过校验：%s" % "；".join(bad[:4])}
    try:
        DK.design_to_plan(design)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": "broken", "reason": "系列锚点无法解析成主题：%s" % e}
    got = _anchor_hash(series, design)
    if str(st.get("anchorHash") or "") != got:
        return {"ok": False, "status": "stale",
                "reason": "系列锚点与当前 series.json 不一致（level/format/锚点文件被改过）：需重新 propose/confirm",
                "design": design, "anchorHash": got, "storedHash": st.get("anchorHash")}
    return {"ok": True, "status": "confirmed", "design": design, "anchorHash": got,
            "candidate": st.get("candidate"), "confirmedAt": st.get("confirmedAt"),
            "confirmedBy": st.get("confirmedBy"), "path": p, "raw": st}


def _proposal_state(root):
    p = os.path.join(root, SERIES_DIR, PROPOSAL_NAME)
    if not os.path.isfile(p):
        return {"status": "absent", "reason": "还没有系列提案"}
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        return {"status": "broken", "reason": "series/proposal.json 读不出来：%s" % e}
    if not isinstance(data, dict):
        return {"status": "broken", "reason": "series/proposal.json 不是 JSON 对象"}
    status = str(data.get("status") or "draft")
    cands = data.get("candidates") if isinstance(data.get("candidates"), list) else []
    return {"status": status, "reason": "", "data": data, "candidates": cands,
            "chosen": data.get("chosen"), "rev": data.get("rev"), "path": p}


def _series_brief(series, text):
    """把合集 brief 文本解析成 designkit.sample_designs 要的 brief dict。

    复用 propose._brief_of 的约束识别（颜色/母题/转场/情绪/声线/气质词表只维护一份）；
    但**不把时长塞进 target_sec**：系列时长由 series.qa.duration_min/max 判，
    避免 G15 把锚点 target_sec 当硬下限而误杀短集。"""
    raw = str(text if text is not None else (series.get("brief") or "")).strip() or series["title"]
    try:
        import propose as PP  # noqa: PLC0415
        brief = PP._brief_of(raw, series)
    except Exception:  # noqa: BLE001
        brief = {"topic": raw, "duration_target": None, "duration_mode": None,
                 "must_have": [], "avoid": []}
    brief = dict(brief)
    brief["duration_target"] = None
    brief["duration_mode"] = None
    return raw, brief


def _normalize_anchor(design, series, cid):
    """把采样设计规整成系列锚点：series 画幅、去掉 target_sec（时长由系列 QA 判）、合法 id。"""
    DK = _import_designkit(series)
    d = copy.deepcopy(design)
    fmt = series["format"]
    d["id"] = _design_id(series["id"], "anchor-%s" % str(cid).lower())
    vis = d.setdefault("visual", {})
    vis["size"] = "%dx%d" % (int(fmt["video"]["width"]), int(fmt["video"]["height"]))
    vis["fps"] = int(fmt["video"]["fps"])
    if vis["size"] not in DK.SIZES:
        raise NeedUser("format.video=%s 不在 designkit 允许的画幅 %s 内" % (vis["size"], list(DK.SIZES)))
    if int(vis["fps"]) not in DK.FPSES:
        raise NeedUser("format.video.fps=%r 不在 designkit 允许的帧率 %s 内" % (vis["fps"], list(DK.FPSES)))
    st = d.setdefault("structure", {})
    st["target_sec"] = None
    st["target_mode"] = None
    bad = DK.validate_design(d)
    if bad:
        raise Failure("系列锚点设计没过校验（%d 条）：\n  - %s" % (len(bad), "\n  - ".join(bad[:10])))
    try:
        DK.design_to_plan(d)
    except Exception as e:  # noqa: BLE001
        raise Failure("系列锚点无法解析成主题：%s" % e) from e
    return d


def _render_template(text, ctx, field):
    """模板占位符渲染；未知占位符直接报错并列出可用字段（不静默留空）。"""
    try:
        return str(text).format_map(ctx)
    except KeyError as e:
        raise NeedUser("模板字段 %s 里有未知占位符 %s；可用：%s"
                       % (field, e, "、".join("{%s}" % k for k in sorted(ctx)))) from e
    except (ValueError, IndexError) as e:
        raise NeedUser("模板字段 %s 的占位符语法不对：%s（字面花括号要写成 {{ }}）" % (field, e)) from e


def _template_ctx(series, ep, all_eps):
    eps = list(all_eps)
    idx = next((i for i, e in enumerate(eps) if str(e["id"]) == str(ep["id"])), 0)
    nxt = eps[idx + 1] if idx + 1 < len(eps) else None
    ctx = {
        "series_title": series["title"],
        "series_id": series["id"],
        "episode_id": ep["id"],
        "episode_title": ep["title"],
        "episode_no": "%02d" % int(ep["order"]),
        "episode_number": int(ep["order"]),
        "total": len(eps),
        "total_no": "%02d" % len(eps),
        "next_title": nxt["title"] if nxt else "",
        "next_id": nxt["id"] if nxt else "",
        "next_no": ("%02d" % int(nxt["order"])) if nxt else "",
        "next_number": int(nxt["order"]) if nxt else 0,
    }
    return ctx, nxt


def _template_line(kind, tpl, ctx, lid, defaults, field):
    """由模板块拼一条 film line（只带 LINE_SPEC 认得的字段）。"""
    line = {"id": lid}
    for k in ("kind", "type", "chapter", "kicker", "text", "sub", "big"):
        sentinel = object()
        raw = tpl.get(k, sentinel) if k not in ("kind", "type") else tpl.get(k, defaults.get(k))
        if raw is sentinel:
            if k in defaults:
                raw = defaults[k]
            else:
                continue
        if raw is None or raw == "":
            continue
        val = _render_template(raw, ctx, "%s.%s" % (field, k)) if isinstance(raw, str) else raw
        if k in ("kind", "type") and not str(val).strip():
            continue
        if str(val).strip():
            line[k] = val if k in ("kind", "type") else str(val)
    if not line.get("text"):
        raise NeedUser("模板 %s 必须给出非空 text（否则不会注入）" % field)
    return line


def _effective_script(series, ep, all_eps, raw):
    """单集 film.json + 系列模板 -> 有效剧本（不改用户原文件）。违反系列锁定的字段直接拒绝。"""
    eps = list(all_eps)
    if not isinstance(raw, dict):
        raise NeedUser("单集 %s 的 film.json 不是 JSON 对象" % ep["id"])
    for k, why in FORBIDDEN_FILM_KEYS.items():
        if k in raw:
            raise NeedUser("单集 %s 的 film.json 含系列不允许的字段 %r（写了就拒绝，空值/ null 也不行）：%s" % (ep["id"], k, why))
    tts = raw.get("tts")
    if isinstance(tts, dict):
        extra = [k for k in tts if k not in ("pronunciations",) and not str(k).startswith("_")]
        if extra:
            raise NeedUser("单集 %s 的 film.tts 只允许 pronunciations（系列锁定声线与 TTS 后端）：发现 %s"
                           % (ep["id"], ", ".join(extra)))
    elif tts is not None:
        raise NeedUser("单集 %s 的 film.tts 必须是对象" % ep["id"])
    raw_lines = raw.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise NeedUser("单集 %s 的 film.json 没有 lines（至少 1 行）" % ep["id"])
    for i, ln in enumerate(raw_lines):
        if not isinstance(ln, dict):
            raise NeedUser("单集 %s 的 lines[%d] 不是对象" % (ep["id"], i))
        if str(ln.get("id") or "") in RESERVED_IDS:
            raise NeedUser("单集 %s 的 lines[%d].id=%r 与系列模板保留 id %s 冲突，请换一个 id"
                           % (ep["id"], i, ln.get("id"), list(RESERVED_IDS)))
        if "voice" in ln:
            raise NeedUser("单集 %s 的 lines[%d] 含 voice 字段（值=%r）：系列合集禁止逐句换声线（写了就拒绝，声线由锚点锁定）"
                           % (ep["id"], i, ln.get("voice")))
        if ln.get("persona") not in (None, ""):
            raise NeedUser("单集 %s 的 lines[%d] 写了已废弃的 persona，请删除" % (ep["id"], i))
    fmt = series["format"]
    want_video = {"width": int(fmt["video"]["width"]), "height": int(fmt["video"]["height"]),
                  "fps": int(fmt["video"]["fps"])}
    raw_video = raw.get("video")
    if raw_video is not None:
        if not isinstance(raw_video, dict):
            raise NeedUser("单集 %s 的 film.video 必须是对象" % ep["id"])
        extra_v = [k for k in raw_video if k not in ("width", "height", "fps")]
        if extra_v:
            raise NeedUser("单集 %s 的 film.video 含系列不支持字段 %s（系列画幅由 format.video 统一）"
                           % (ep["id"], extra_v))
        for k in ("width", "height", "fps"):
            if k in raw_video and raw_video[k] != want_video[k]:
                raise NeedUser("单集 %s 的 film.video.%s=%r 与系列 format.video.%s=%r 不一致；请删掉 film.video 或改成一致"
                               % (ep["id"], k, raw_video[k], k, want_video[k]))
    want_plat = str(fmt.get("platform") or "")
    raw_plat = raw.get("platform")
    if raw_plat not in (None, ""):
        try:
            import platforms as PLT  # noqa: PLC0415
            raw_plat_c = PLT.canonical_id(str(raw_plat)) or str(raw_plat)
            want_plat_c = PLT.canonical_id(want_plat) or want_plat
        except Exception:
            raw_plat_c, want_plat_c = str(raw_plat), want_plat
        if raw_plat_c != want_plat_c:
            raise NeedUser("单集 %s 的 film.platform=%r 与系列 format.platform=%r 不一致；系列统一投放平台"
                           % (ep["id"], raw_plat, want_plat))
    eff = copy.deepcopy(raw)
    eff["video"] = dict(want_video)
    if want_plat:
        eff["platform"] = want_plat
    else:
        eff.pop("platform", None)
    eff["lines"] = list(eff.get("lines") or [])
    tpl = _templates(series)
    ctx, nxt = _template_ctx(series, ep, eps)
    intro = tpl.get("intro") if isinstance(tpl.get("intro"), dict) else {}
    outro = tpl.get("outro") if isinstance(tpl.get("outro"), dict) else {}
    if intro.get("enabled", True):
        dflt = {"type": "hero", "kind": "hook"}
        eff["lines"].insert(0, _template_line("intro", intro, ctx, INTRO_ID, dflt, "templates.intro"))
    if outro.get("enabled", True):
        if nxt is not None and outro.get("next_preview", True):
            block = {
                "type": outro.get("next_type", outro.get("type", "outro")),
                "kind": outro.get("next_kind", "outro"),
                "chapter": outro.get("next_chapter", "99 · 下集预告"),
                "kicker": outro.get("next_kicker", "NEXT"),
                "text": outro.get("next_text", "下一集，{next_title}，我们接着讲。"),
                "sub": outro.get("next_sub", "下一集 · {next_title}"),
                "big": outro.get("next_big", "下一集 · {next_title}"),
            }
            eff["lines"].append(_template_line("outro", block, ctx, NEXT_ID, {"type": "outro", "kind": "outro"}, "templates.outro(next)"))
        elif nxt is None:
            if outro.get("end_text"):
                block = {
                    "type": outro.get("end_type", outro.get("type", "outro")),
                    "kind": outro.get("end_kind", "outro"),
                    "chapter": outro.get("end_chapter", "99 · 合集完结"),
                    "kicker": outro.get("end_kicker", "FINALE"),
                    "text": outro.get("end_text"),
                    "sub": outro.get("end_sub", "合集完结 · 感谢观看"),
                    "big": outro.get("end_big", "合集完结"),
                }
                eff["lines"].append(_template_line("outro", block, ctx, FINALE_ID, {"type": "outro", "kind": "outro"}, "templates.outro(end)"))
    return eff


def _effective_text(eff):
    return json.dumps(eff, ensure_ascii=False, indent=1) + "\n"


def _effective_hash(eff):
    return _sha1_text(_effective_text(eff), 16)


def _read_film(root, ep):
    p = _episode_paths(root, ep)["script"]
    if not os.path.isfile(p):
        raise NeedUser("单集 %s 的剧本不存在：%s（先写 film.json，或 python make.py new --script %s）" % (ep["id"], p, p))
    try:
        with open(p, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise NeedUser("单集 %s 的剧本读不出来：%s" % (ep["id"], e)) from e
    if not isinstance(data, dict):
        raise NeedUser("单集 %s 的剧本不是 JSON 对象：%s" % (ep["id"], p))
    return data


def _scenes_path(root, ep):
    """系列级 scenes.py（合集根，全系列统一）优先；单集目录自带 scenes.py 若与系列版不一致会被 S1 判失败。"""
    ep_sc = os.path.join(_episode_paths(root, ep)["dir"], "scenes.py")
    root_sc = os.path.join(root, "scenes.py")
    if os.path.isfile(ep_sc):
        return ep_sc
    if os.path.isfile(root_sc):
        return root_sc
    return ""


def _episode_todo(root, ep):
    """剧本是否还是骨架占位（TODO 文案）。只读。素材线 / hybrid 读 footage.json（及可能存在的 film.json）。"""
    if _episode_mode(ep) in ("footage", "hybrid"):
        foot_p = _episode_asset(root, ep, "footage.json")
        foot = _load_json_tolerant(foot_p) if os.path.isfile(foot_p) else None
        if not isinstance(foot, dict):
            return False
        for ln in foot.get("lines") or []:
            if isinstance(ln, dict):
                for k in ("text", "sub"):
                    if "TODO" in str(ln.get(k) or ""):
                        return True
        return False
    try:
        raw = _read_film(root, ep)
    except NeedUser:
        return False
    for ln in raw.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        for k in ("text", "sub", "big"):
            if "TODO" in str(ln.get(k) or ""):
                return True
    return False


# ============================================================================
# 四、new / add / remove / reorder
# ============================================================================

def _skeleton_film(title, ep_title, idx):
    """新集的 film.json 骨架：干净、无锚点冲突字段（没有 voice/music 等）。"""
    lines = [
        {"id": "l01", "kind": "hook", "chapter": "01 · 开场",
         "text": "TODO 第 %d 集「%s」的开场旁白（12~40 字，会被 TTS 读出来）" % (idx, ep_title),
         "sub": "TODO 开场字幕", "big": "TODO 开场大字"},
        {"id": "l02", "kind": "body", "chapter": "02 · 正文一",
         "text": "TODO 第二段旁白：把这一集的核心信息讲清楚。", "sub": "TODO 要点一"},
        {"id": "l03", "kind": "body", "chapter": "03 · 正文二",
         "text": "TODO 第三段旁白：补充一个例子或解释。", "sub": "TODO 要点二"},
        {"id": "l04", "kind": "outro", "chapter": "99 · 收尾",
         "text": "TODO 收尾旁白：回扣本集主题。", "sub": "TODO 收尾", "big": "TODO 收尾大字"},
    ]
    return {"title": title, "lines": lines}


def _write_skeleton_film(path, title, ep_title, idx):
    if os.path.isfile(path):
        return False
    _write_json(path, _skeleton_film(title, ep_title, idx))
    return True


def _default_series_doc(args):
    title = str(args.title or "").strip()
    if not title:
        raise NeedUser("new 需要 --title（合集标题）")
    level = args.level
    if level not in LEVELS:
        raise NeedUser("--level 只能是 %s" % " / ".join(LEVELS))
    if args.layout in ("", "landscape", "portrait"):
        layout = args.layout or "landscape"
    else:
        raise NeedUser("--layout 只能是 landscape / portrait")
    w = int(args.width) if args.width else (1080 if layout == "portrait" else 1920)
    h = int(args.height) if args.height else (1920 if layout == "portrait" else 1080)
    fps = int(args.fps) if args.fps else 30
    # 未显式给 --layout 时按宽高推断；给了 --layout 又给了不一致宽高画面 => 报错。
    inferred = "portrait" if h > w else "landscape"
    if inferred != layout:
        raise NeedUser("--layout=%s 与 --width/--height=%dx%d 不一致（%s 应是 %s）"
                       % (layout, w, h, layout, "1080x1920 系" if layout == "portrait" else "1920x1080 系"))
    if (w, h) not in VIDEO_SIZES[layout]:
        raise NeedUser("--width/--height=%dx%d 不在 %s 允许画幅 %s 内" % (w, h, layout, list(VIDEO_SIZES[layout])))
    if fps not in FPSES:
        raise NeedUser("--fps=%r 不在允许帧率 %s 内" % (fps, list(FPSES)))
    platform = "" if args.platform is None else str(args.platform).strip()
    if platform:
        try:
            import platforms as PLT  # noqa: PLC0415
            cid = PLT.canonical_id(platform)
            if cid is None:
                raise NeedUser("--platform=%r 不是已知平台 id" % (platform,))
            platform = cid
        except NeedUser:
            raise
        except Exception:
            pass
    sid = str(args.id or "").strip().lower()
    if not sid:
        sid = "series-" + _sha1_text(title + "|" + str(args.brief or ""), 8)
    if not re.match(r"^[a-z0-9][a-z0-9._-]{1,63}$", sid):
        raise NeedUser("--id=%r 必须匹配 ^[a-z0-9][a-z0-9._-]{1,63}$（小写字母/数字/._-）" % (sid,))
    sec = float(args.episode_seconds) if args.episode_seconds else 45.0
    if not (3.0 <= sec <= 1800.0):
        raise NeedUser("--episode-seconds 必须是 3~1800 秒")
    qa = {}
    base_qa = _default_qa(sec, layout)
    if args.duration_min is not None:
        qa["duration_min"] = float(args.duration_min)
    if args.duration_max is not None:
        qa["duration_max"] = float(args.duration_max)
    qa_final = dict(base_qa)
    qa_final.update(qa)
    if qa_final["duration_min"] >= qa_final["duration_max"]:
        raise NeedUser("--duration-min 必须小于 --duration-max")
    if qa_final["duration_min"] < 3.0:
        raise NeedUser("--duration-min 不能小于 3 秒")
    # 集号：--episode-ids 优先；否则 N 集默认 ep01..epNN。
    if args.episode_ids:
        ids = [x.strip().lower() for x in str(args.episode_ids).split(",") if x.strip()]
        if not ids:
            raise NeedUser("--episode-ids 为空")
    else:
        n = int(args.episodes) if args.episodes else 3
        if n < 1 or n > 100:
            raise NeedUser("--episodes 必须在 1~100 之间")
        ids = ["ep%02d" % (i + 1) for i in range(n)]
    # 标题：--episode-titles 可逗号给出，缺省占位。
    titles = [x.strip() for x in str(getattr(args, "episode_titles", "") or "").split(",") if x.strip()]
    episodes = []
    for i, eid in enumerate(ids):
        et = titles[i] if i < len(titles) and titles[i] else "第 %d 集（待定标题）" % (i + 1)
        episodes.append({"id": eid, "order": i + 1, "title": et,
                         "script": "episodes/%s/film.json" % eid,
                         "work": "episodes/%s/work" % eid,
                         "out": "episodes/%s/out/%s.mp4" % (eid, eid)})
    doc = {
        "schema": SCHEMA,
        "id": sid,
        "title": title,
        "brief": str(args.brief or ""),
        "level": level,
        "format": {"layout": layout, "video": {"width": w, "height": h, "fps": fps},
                   "platform": platform, "episode_seconds": sec},
        "templates": _default_templates(),
        "qa": {"duration_min": qa_final["duration_min"], "duration_max": qa_final["duration_max"]},
        "publish": {"cover": True, "index": True, "description": ""},
        "episodes": episodes,
    }
    return doc, ids, titles


def cmd_new(a):
    target_dir = os.path.abspath(os.path.expanduser(a.dir or "."))
    sp = os.path.join(target_dir, SERIES_FILE)
    if os.path.exists(sp) and not a.force:
        raise NeedUser("%s 已存在（要覆盖加 --force；建议先备份或换目录）" % sp)
    doc, ids, _titles = _default_series_doc(a)
    os.makedirs(target_dir, exist_ok=True)
    if a.force and os.path.isfile(sp):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bdir = os.path.join(target_dir, SERIES_DIR, "backup")
        os.makedirs(bdir, exist_ok=True)
        bpath = os.path.join(bdir, "series.new-%s.json" % stamp)
        n = 2
        while os.path.exists(bpath):
            bpath = os.path.join(bdir, "series.new-%s-%d.json" % (stamp, n))
            n += 1
        shutil.copyfile(sp, bpath)
    bad = validate_series(doc)
    if bad:
        raise NeedUser("生成的 series.json 不合规：\n  - " + "\n  - ".join(bad))
    _write_json(sp, doc)
    created = []
    for i in range(len(ids)):
        ep = doc["episodes"][i]
        pp = _episode_paths(target_dir, ep)
        os.makedirs(os.path.dirname(pp["script"]), exist_ok=True)
        os.makedirs(os.path.dirname(pp["out"]), exist_ok=True)
        if _write_skeleton_film(pp["script"], "%s · %s" % (doc["title"], ep["title"]), ep["title"], i + 1):
            created.append(os.path.relpath(pp["script"], target_dir))
    os.makedirs(os.path.join(target_dir, SERIES_DIR), exist_ok=True)
    print("== 已创建合集《%s》 -> %s" % (doc["title"], sp))
    print("   id=%s · %d 集 · 档位=%s · 画幅=%s %dx%d@%d"
          % (doc["id"], len(ids), doc["level"], doc["format"]["layout"],
             doc["format"]["video"]["width"], doc["format"]["video"]["height"], doc["format"]["video"]["fps"]))
    print("   时长范围: %.1f~%.1fs（成片总时长，含片头/预告；qa.duration_min/max 可改）"
          % (doc["qa"]["duration_min"], doc["qa"]["duration_max"]))
    if created:
        print("   已生成 %d 份剧本骨架: %s" % (len(created), "、".join(created)))
    print("   下一步：python series.py propose --brief \"%s\"（先出锚点候选，再 confirm）"
          % (doc["brief"] or "系列风格要求"))
    return 0


def _renumber(episodes):
    eps = sorted(episodes, key=lambda e: int(e.get("order") or 0))
    for i, ep in enumerate(eps):
        ep["order"] = i + 1
    return eps


def cmd_add(a):
    sp, root, doc = _load_series(a.series)
    eid = _norm_episode_id(a.id)
    if not eid or not re.match(r"^[a-z0-9][a-z0-9._-]{0,31}$", eid):
        raise NeedUser("--id 必须匹配 ^[a-z0-9][a-z0-9._-]{0,31}$")
    if any(str(e["id"]) == eid for e in doc["episodes"]):
        raise NeedUser("合集里已有 %r，换一个 id" % eid)
    title = str(a.title or "").strip()
    if not title:
        raise NeedUser("add 需要 --title（本集标题）")
    ep = {"id": eid, "order": len(doc["episodes"]) + 1, "title": title,
          "script": (a.script if a.script else "episodes/%s/film.json" % eid),
          "work": (a.work if a.work else "episodes/%s/work" % eid),
          "out": (a.out if a.out else "episodes/%s/out/%s.mp4" % (eid, eid))}
    for k in ("script", "work", "out"):
        msg = _safe_rel(ep[k], "ep." + k)
        if msg:
            raise NeedUser(msg)
    eps = list(doc["episodes"])
    if a.insert_after:
        pos = next((i for i, e in enumerate(eps) if e["id"] == a.insert_after), None)
        if pos is None:
            raise NeedUser("--insert-after=%r 不存在" % a.insert_after)
        eps.insert(pos + 1, ep)
    else:
        eps.append(ep)
    # 按**插入后的列表顺序**重新编号；不能按 order 排序（新集旧 order 最大会被排回末尾）
    for i, e in enumerate(eps):
        e["order"] = i + 1
    doc["episodes"] = eps
    bad = validate_series(doc)
    if bad:
        raise NeedUser("加入后 series.json 不合规：\n  - " + "\n  - ".join(bad))
    pp = _episode_paths(root, ep)
    os.makedirs(os.path.dirname(pp["script"]), exist_ok=True)
    os.makedirs(os.path.dirname(pp["out"]), exist_ok=True)
    wrote = _write_skeleton_film(pp["script"], "%s · %s" % (doc["title"], ep["title"]), ep["title"], ep["order"])
    _write_json(sp, doc)
    print("== 已加入 %s（第 %d 集：%s）" % (eid, ep["order"], title))
    if wrote:
        print("   已生成剧本骨架：%s" % os.path.relpath(pp["script"], root))
    print("   下一步：python series.py plan（新增/重排会改变配乐 seed 派生；已有集需要重新派生设计）")
    return 0


def cmd_remove(a):
    sp, root, doc = _load_series(a.series)
    eid = str(a.id or "").strip()
    eps = [e for e in doc["episodes"] if e["id"] != eid]
    if len(eps) == len(doc["episodes"]):
        raise NeedUser("合集里没有 %r" % eid)
    if not eps:
        raise NeedUser("至少保留 1 集（要彻底删除请手动删合集目录）")
    doc["episodes"] = _renumber(eps)
    _write_json(sp, doc)
    print("== 已从合集移出 %s（文件保留在磁盘，未删除）；其余集已重排。" % eid)
    print("   下一步：python series.py plan（重排会改变后续集的配乐 seed 派生）")
    return 0


def cmd_reorder(a):
    sp, root, doc = _load_series(a.series)
    ids = [x.strip() for x in str(a.ids or "").split(",") if x.strip()]
    cur = [e["id"] for e in sorted(doc["episodes"], key=lambda e: int(e["order"]))]
    if sorted(ids) != sorted(cur) or len(set(ids)) != len(ids):
        raise NeedUser("--ids 必须恰好包含全部现有集（每个一次）：当前 %s" % ",".join(cur))
    by = {e["id"]: e for e in doc["episodes"]}
    eps = []
    for i, eid in enumerate(ids):
        e = copy.deepcopy(by[eid])
        e["order"] = i + 1
        eps.append(e)
    doc["episodes"] = eps
    _write_json(sp, doc)
    print("== 已重排集序：%s" % " → ".join(ids))
    print("   下一步：python series.py plan（集序变化会改变配乐 seed / 版式轮换，需要重新派生）")
    return 0


# ============================================================================
# 五、系列提案与确认（一次定锚点，多集样例并排）
# ============================================================================

def _rel(root, path):
    try:
        return os.path.relpath(os.path.abspath(path), os.path.abspath(root)).replace("\\", "/")
    except ValueError:
        return os.path.abspath(path)


def _pil_available():
    try:
        import PIL  # noqa: F401, PLC0415
        return True
    except Exception:  # noqa: BLE001
        return False


def _label_font(size=18):
    """PIL 标签字体：优先系统 CJK 字体（否则中文标签会画成方块）；找不到就回落默认字体。"""
    from PIL import ImageFont  # noqa: PLC0415
    cands = [os.environ.get("VSTUDIO_COVER_FONT") or "",
             "C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf",
             "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
             "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
             "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
             "/System/Library/Fonts/PingFang.ttc"]
    for p in cands:
        if p and os.path.isfile(p):
            try:
                return ImageFont.truetype(p, int(size))
            except Exception:  # noqa: BLE001
                pass
    try:
        return ImageFont.load_default()
    except Exception:  # noqa: BLE001
        return None


def _stack_sheets(sheets, out_path, title_texts=None):
    """把多张联系表纵向拼成一张对比图（PIL 不可用返回 None）。"""
    from PIL import Image, ImageDraw  # noqa: PLC0415
    imgs = []
    for s in sheets:
        if s and os.path.isfile(s):
            try:
                imgs.append((s, Image.open(s).convert("RGB")))
            except Exception:  # noqa: BLE001
                pass
    if not imgs:
        return None
    pad = 16
    head = 34
    w = max(im.width for _, im in imgs)
    total_h = sum(im.height + head + pad for _, im in imgs) - pad + pad * 2
    canvas = Image.new("RGB", (w, max(1, total_h)), (18, 18, 22))
    dr = ImageDraw.Draw(canvas)
    font = _label_font(18)
    y = pad
    for i, (path, im) in enumerate(imgs):
        label = (title_texts[i] if title_texts and i < len(title_texts) else os.path.basename(path))
        dr.text((pad, y + 6), str(label)[:120], fill=(235, 235, 235), font=font)
        y += head
        canvas.paste(im, (0, y))
        y += im.height + pad
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    canvas.save(out_path)
    return out_path


def _candidate_preview(series, root, anchor, ep_ids, outdir, frames):
    """一个锚点候选对所有预览集的离线预览（不联网、不合成旁白）。"""
    PK = _import_previewkit(series)
    eps = _sorted_episodes(series)
    all_frames, ep_rows = [], []
    secs = 0.0
    for eid in ep_ids:
        ep = next(e for e in eps if e["id"] == eid)
        if _episode_mode(ep) in ("footage", "hybrid"):
            # 素材线 / hybrid 集画面来自素材，锚点候选不派生视觉 design：预览跳过（不伪造自绘预览帧）
            ep_rows.append({"id": eid, "sheet": "", "frames": [], "downgrades": [],
                            "skipped": "%s 集（素材线 / hybrid）不参与自绘锚点预览" % _episode_mode(ep)})
            continue
        raw = _read_film(root, ep)
        eff = _effective_script(series, ep, eps, raw)
        d, _paths = derive_episode_design(series, anchor, ep)
        cdir = os.path.join(outdir, eid)
        os.makedirs(cdir, exist_ok=True)
        script = dict(eff)
        script["_scenes"] = _scenes_path(root, ep)
        row = PK.preview_candidate(d, script, cdir, n_frames=int(frames))
        secs += float(row.get("secs") or 0.0)
        fr = list(row.get("frames") or [])
        all_frames.extend(fr)
        ep_rows.append({"id": eid, "sheet": _rel(root, row.get("sheet") or ""),
                        "frames": [_rel(root, p) for p in fr],
                        "downgrades": row.get("downgrades") or []})
    sheet = ""
    if all_frames:
        sheet = PK.contact_sheet(all_frames, os.path.join(outdir, "_sheet.png"), cols=max(1, int(frames)))
    return {"sheet": _rel(root, sheet) if sheet else "", "episodes": ep_rows,
            "frames": len(all_frames), "secs": round(secs, 2)}


def cmd_propose(a):
    sp, root, series = _load_series(a.series)
    DK = _import_designkit(series)
    eps = _sorted_episodes(series)
    n = int(a.n or 3)
    if n < 2 or n > 8:
        raise NeedUser("--n 必须在 2~8 之间（至少 2 个候选才算多方案）")
    frames = int(a.frames or 3)
    if frames < 1 or frames > 4:
        raise NeedUser("--frames 必须在 1~4 之间")
    max_prev = int(getattr(a, "preview_episodes", 0) or 0) or min(3, len(eps))
    # 预览只取 draw 集（素材线 / hybrid 集画面来自素材，不参与自绘锚点预览）
    draw_eps = [e for e in eps if _episode_mode(e) == "draw"]
    prev_eps = [e["id"] for e in draw_eps[:max(1, min(max_prev, len(draw_eps)))]]
    for eid in prev_eps:
        ep = next(e for e in eps if e["id"] == eid)
        if not os.path.isfile(_episode_paths(root, ep)["script"]):
            raise NeedUser("单集 %s 的剧本不存在：%s。先写/生成 film.json 再提案（%s）"
                           % (eid, _episode_paths(root, ep)["script"], "python make.py new --script ..."))
    raw_text, brief = _series_brief(series, a.brief if a.brief is not None else None)
    if a.brief is not None and str(a.brief).strip() != str(series.get("brief") or "").strip():
        series["brief"] = str(a.brief).strip()
        _write_json(sp, series)
    seed = a.seed
    if seed not in (None, ""):
        seed = int(seed) if str(seed).lstrip("-").isdigit() else str(seed)
    else:
        seed = None
    try:
        designs = DK.sample_designs(brief, n=n, seed=seed)
    except Exception as e:  # noqa: BLE001
        raise NeedUser("系列锚点采样失败：%s" % e) from e
    prev_pst = _proposal_state(root)
    prev_rev = int(prev_pst.get("rev") or 0) if prev_pst.get("status") != "absent" else 0
    rev = prev_rev + 1
    revdir = os.path.join(root, SERIES_DIR, PROPOSALS_DIR_NAME, "rev%d" % rev)
    os.makedirs(revdir, exist_ok=True)
    no_preview = bool(getattr(a, "no_preview", False))
    if not no_preview and not _pil_available():
        raise NeedUser("缺少 Pillow，无法渲染多集预览；安装 Pillow 或加 --no-preview（不推荐：看不到方案）")
    rows, t0 = [], time.time()
    for i, sampled in enumerate(designs):
        cid = "ABCDEFGH"[i]
        anchor = _normalize_anchor(sampled, series, cid)
        ahash = _anchor_hash(series, anchor)
        cdir = os.path.join(revdir, cid)
        os.makedirs(cdir, exist_ok=True)
        preview = {"sheet": "", "episodes": [], "frames": 0, "secs": 0.0}
        if not no_preview:
            preview = _candidate_preview(series, root, anchor, prev_eps, cdir, frames)
        derived = []
        for ep in eps:
            if _episode_mode(ep) in ("footage", "hybrid"):
                derived.append({"id": ep["id"], "mode": _episode_mode(ep), "designHash": "",
                                "note": "素材线 / hybrid：锚点只锁声音/节奏/字幕参数，不派生视觉 design"})
                continue
            ed, _ov = derive_episode_design(series, anchor, ep)
            derived.append({"id": ep["id"], "designHash": DK.design_fingerprint(ed)})
        rows.append({"id": cid, "label": anchor.get("label") or "", "pitch": anchor.get("pitch") or "",
                     "design": anchor, "anchorHash": ahash, "preview": preview,
                     "episodeDesigns": derived})
    for r in rows:
        others = [o for o in rows if o["id"] != r["id"]]
        dists = [DK.design_distance(r["design"], o["design"]) for o in others]
        ns = [d["n"] for d in dists]
        r["diversity"] = {"min_n": min(ns) if ns else 0,
                           "detail": {o["id"]: d for d, o in zip(dists, others)}}
    compare = ""
    if not no_preview:
        try:
            cp = _stack_sheets([os.path.join(root, r["preview"].get("sheet") or "") for r in rows],
                               os.path.join(revdir, "_compare.png"),
                               ["%s · %s" % (r["id"], r["label"]) for r in rows])
            compare = _rel(root, cp) if cp else ""
        except Exception:  # noqa: BLE001
            compare = ""
    unmatched = []
    for r in rows:
        for w in (r["design"].get("_unmatched_constraints") or []):
            if w not in unmatched:
                unmatched.append(w)
    wall = round(time.time() - t0, 2)
    payload = {
        "schema": SCHEMA, "rev": rev, "parentRev": prev_rev or None, "at": _now(),
        "status": "draft", "chosen": None,
        "series": {"id": series["id"], "title": series["title"], "level": series["level"],
                   "format": {"layout": series["format"]["layout"], "video": series["format"]["video"],
                              "platform": series["format"].get("platform") or ""}},
        "brief": brief, "briefText": raw_text, "seed": seed, "n": n,
        "episodePreview": prev_eps, "wall_s": wall, "candidates": rows,
        "compare": compare, "unmatched": unmatched,
        "preview": {"enabled": not no_preview, "framesPerEpisode": frames},
    }
    _write_json(os.path.join(revdir, PROPOSAL_NAME), payload)
    _write_json(os.path.join(root, SERIES_DIR, PROPOSAL_NAME), payload)
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "rev": rev,
                          "proposal": _rel(root, os.path.join(root, SERIES_DIR, PROPOSAL_NAME)),
                          "compare": compare,
                          "candidates": [{"id": r["id"], "label": r["label"],
                                           "anchorHash": r["anchorHash"],
                                           "sheet": r["preview"].get("sheet")} for r in rows]},
                         ensure_ascii=False))
        return 0
    print()
    print("== 系列提案 rev%d：%d 个风格锚点候选（%d 集样例预览，耗时 %.1fs）" % (rev, len(rows), len(prev_eps), wall))
    for r in rows:
        print("   候选 %s  %-24s  预览 %d 帧  %s  设计距离 ≥%d 维"
              % (r["id"], _clip(r["label"], 24), r["preview"].get("frames", 0),
                 r["preview"].get("sheet") or "（未预览）", r["diversity"]["min_n"]))
    if unmatched:
        print("   ! 这些要求没生效（词表里没有，采样器没有照做）：%s" % "、".join("「%s」" % w for w in unmatched))
    if not no_preview:
        print("   并排对比：%s" % (os.path.join(root, compare) if compare else "（没有生成）"))
    else:
        print("   注意：使用了 --no-preview，没有多集预览图；建议正式使用前重新提案。")
    if any(r["diversity"]["min_n"] < 2 for r in rows):
        print("   ! 有候选之间不足 2 维差异（伪多方案），建议换 --seed 重采或减少 --n")
    print("   下一步：亲眼看对比图后 python series.py confirm --candidate %s" % rows[0]["id"])
    print("   都不满意：python series.py propose --brief \"调整要求\"（旧 rev 留档）")
    return 0


PROPOSALS_DIR_NAME = "proposals"


def cmd_confirm(a):
    sp, root, series = _load_series(a.series)
    pst = _proposal_state(root)
    if pst["status"] in ("absent", "broken"):
        raise NeedUser("没有可确认的系列提案（%s）：先跑 python series.py propose --brief \"...\"" % pst.get("reason"))
    data = pst.get("data") or {}
    cands = {str(c.get("id")): c for c in (data.get("candidates") or []) if isinstance(c, dict)}
    cid = str(a.candidate or "").strip().upper()
    if cid not in cands:
        raise NeedUser("没有候选 %r；本版有：%s" % (a.candidate, " / ".join(sorted(cands)) or "（空）"))
    snap = data.get("series") if isinstance(data.get("series"), dict) else {}
    snap_fmt = snap.get("format") if isinstance(snap.get("format"), dict) else {}
    cur_fmt = {"layout": series["format"]["layout"], "video": series["format"]["video"],
               "platform": series["format"].get("platform") or ""}
    if snap.get("level") and snap.get("level") != series["level"]:
        raise NeedUser("series.json 的 level 在提案后改过（%s -> %s）；请重新 propose" % (snap.get("level"), series["level"]))
    if snap_fmt and _canonical(snap_fmt) != _canonical(cur_fmt):
        raise NeedUser("series.json 的 format 在提案后改过（%s -> %s）；请重新 propose" % (snap_fmt, cur_fmt))
    cand = cands[cid]
    design = copy.deepcopy(cand.get("design"))
    if not isinstance(design, dict):
        raise NeedUser("候选 %s 缺 design 对象（提案文件损坏），请重新 propose" % cid)
    DK = _import_designkit(series)
    # 提案阶段已把候选规整成系列锚点；这里只做校验，不再次改写 id / 画幅（否则 anchorHash 会变）。
    bad = DK.validate_design(design)
    if bad:
        raise NeedUser("候选 %s 的锚点设计没过校验：%s" % (cid, "；".join(bad[:4])))
    try:
        DK.design_to_plan(design)
    except Exception as e:  # noqa: BLE001
        raise NeedUser("候选 %s 的锚点设计无法解析成主题：%s" % (cid, e)) from e
    ahash = _anchor_hash(series, design)
    style_p = os.path.join(root, SERIES_DIR, STYLE_NAME)
    backup = ""
    old_hash = ""
    if os.path.isfile(style_p):
        try:
            old = json.load(open(style_p, encoding="utf-8"))
            old_hash = str(old.get("anchorHash") or "") if isinstance(old, dict) else ""
        except Exception:  # noqa: BLE001
            old_hash = ""
        if old_hash != ahash:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            bdir = os.path.join(root, SERIES_DIR, "backup")
            os.makedirs(bdir, exist_ok=True)
            backup = os.path.join(bdir, "style-%s.json" % stamp)
            n = 2
            while os.path.exists(backup):
                backup = os.path.join(bdir, "style-%s-%d.json" % (stamp, n))
                n += 1
            shutil.copyfile(style_p, backup)
    style = {"schema": SCHEMA, "id": series["id"], "anchorHash": ahash,
             "confirmedAt": _now(), "confirmedBy": str(a.by or "user"),
             "candidate": cid, "proposalRev": data.get("rev"),
             "level": series["level"], "format": cur_fmt, "design": design,
             "briefText": data.get("briefText") or "", "unmatched": data.get("unmatched") or []}
    os.makedirs(os.path.join(root, SERIES_DIR), exist_ok=True)
    _write_json(style_p, style)
    data["status"] = "confirmed"
    data["chosen"] = cid
    data["confirmedAt"] = style["confirmedAt"]
    data["confirmedBy"] = style["confirmedBy"]
    data["designHash"] = DK.design_fingerprint(design)
    data["anchorHash"] = ahash
    _write_json(os.path.join(root, SERIES_DIR, PROPOSAL_NAME), data)
    affected = len(_sorted_episodes(series)) if old_hash != ahash else 0
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "candidate": cid, "anchorHash": ahash,
                          "designHash": data["designHash"],
                          "backup": _rel(root, backup) if backup else None,
                          "style": _rel(root, style_p), "affectedEpisodes": affected}, ensure_ascii=False))
        return 0
    print("== 已确认系列锚点候选 %s（%s）" % (cid, cand.get("label") or ""))
    print("   锚点指纹：%s" % ahash)
    print("   已冻结：%s%s" % (style_p, ("（旧锚点已备份到 %s）" % backup) if backup else ""))
    if affected:
        print("   注意：锚点变化后 %d 集现有 design/proposal 会过期（S1 会拦）；立即跑 python series.py plan 重新派生" % affected)
    print("   下一步：python series.py plan")
    return 0


# ============================================================================
# 六、plan：从锚点派生每集 design 与 proposal 绑定
# ============================================================================

def _episode_proposal(series, ep, design, ov, paths, anchor_state, design_fp, chosen):
    """写每集 work/proposal.json（满足 propose.proposal_state == confirmed）。"""
    return {
        "schema": SCHEMA, "rev": 1, "parentRev": None, "at": _now(),
        "status": "confirmed", "chosen": chosen or "A",
        "confirmedAt": _now(), "confirmedBy": "series",
        "confirmNote": "由 series.py plan 从系列锚点派生（anchor=%s）" % anchor_state["anchorHash"],
        "designHash": design_fp,
        "candidates": [{"id": chosen or "A", "label": design.get("label") or "",
                        "pitch": design.get("pitch") or "", "design": design,
                        "design_fp": design_fp}],
        "series": {"id": series["id"], "anchorHash": anchor_state["anchorHash"],
                   "episode": ep["id"], "order": int(ep["order"]),
                   "overrideHash": (ov or {}).get("hash", ""), "overrides": paths},
    }


def _load_json_tolerant(path):
    try:
        with open(str(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _plan_all(series, root, anchor_state):
    """纯计算（不写盘）：返回 (rows, errors)。"""
    DK = _import_designkit(series)
    anchor = anchor_state["design"]
    eps = _sorted_episodes(series)
    rows, errors = [], []
    for ep in eps:
        pp = _episode_paths(root, ep)
        mode = _episode_mode(ep)
        if mode in ("footage", "hybrid"):
            # 素材线 / hybrid：不派生 design/有效剧本；校验素材产物 + 锚点锁定，算素材输入指纹供状态复用
            issues = _episode_asset_issues(series, root, anchor_state, ep)
            if issues:
                errors.append("单集 %s：%s" % (ep["id"], "；".join(issues[:4])))
                continue
            ft_p = _episode_asset(root, ep, "footage.json")
            ov_p = _episode_asset(root, ep, "overlay.json")
            asset_hash = _sha({"mode": mode, "footage": _sha256_file(ft_p),
                               "overlay": _sha256_file(ov_p) if os.path.isfile(ov_p) else "",
                               "anchor": anchor_state["anchorHash"]}, 16)
            rows.append({"ep": ep, "paths": pp, "mode": mode, "design": None, "override": None,
                         "overridePaths": [], "eff": None, "designHash": "", "effectiveHash": "",
                         "effectiveText": "", "assetHash": asset_hash})
            continue
        try:
            raw = _read_film(root, ep)
            ov = _load_overrides(root, ep)
            design, paths = derive_episode_design(series, anchor, ep, ov)
            eff = _effective_script(series, ep, eps, raw)
            rows.append({"ep": ep, "paths": pp, "mode": mode, "design": design, "override": ov,
                         "overridePaths": paths, "eff": eff,
                         "designHash": DK.design_fingerprint(design),
                         "effectiveHash": _effective_hash(eff),
                         "effectiveText": _effective_text(eff), "assetHash": ""})
        except (NeedUser, Failure) as e:
            errors.append("单集 %s：%s" % (ep["id"], e))
    if not errors and series["level"] != "strict":
        seen = {}
        for r in rows:
            if r.get("mode") in ("footage", "hybrid"):
                continue
            seed = ((r["design"].get("audio") or {}).get("music") or {}).get("seed")
            seen.setdefault(seed, []).append(r["ep"]["id"])
        dup = {k: v for k, v in seen.items() if len(v) > 1}
        if dup:
            errors.append("%s 档要求每集配乐 seed 互异，但出现重复：%s（改 episodes/<id>/series-overrides.json 的 audio.music.seed）"
                          % (series["level"], "；".join("seed=%s -> %s" % (k, ",".join(v)) for k, v in dup.items())))
    return rows, errors


def cmd_plan(a):
    sp, root, series = _load_series(a.series)
    anchor_state = _anchor_state(series, root)
    if not anchor_state["ok"]:
        raise NeedUser("系列锚点尚未就绪：%s\n  先 python series.py propose 再 confirm" % anchor_state.get("reason"))
    DK = _import_designkit(series)
    rows, errors = _plan_all(series, root, anchor_state)
    if errors:
        raise NeedUser("plan 校验失败（%d 条，未写入任何文件）：\n  - %s" % (len(errors), "\n  - ".join(errors)))
    sc_issue = _scenes_consistency_issue(root, _sorted_episodes(series))
    if sc_issue:
        raise NeedUser("plan 校验失败（未写入任何文件）：%s" % sc_issue)
    pst = _proposal_state(root)
    chosen = (pst.get("chosen") if pst.get("status") == "confirmed" else None) or anchor_state.get("candidate") or "A"
    state_p = os.path.join(root, SERIES_DIR, STATE_NAME)
    state = _load_json_tolerant(state_p) or {}
    if not isinstance(state, dict):
        state = {}
    state.setdefault("schema", SCHEMA)
    state["episodes"] = state.get("episodes") if isinstance(state.get("episodes"), dict) else {}
    plan_eps = {}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    changed = []
    for r in rows:
        ep, pp = r["ep"], r["paths"]
        eid = ep["id"]
        os.makedirs(pp["work"], exist_ok=True)
        os.makedirs(os.path.dirname(pp["out"]), exist_ok=True)
        if r.get("mode") in ("footage", "hybrid"):
            # 素材线 / hybrid：不写 design.json / series-film.json / proposal.json（视觉与台词都在 footage.json / overlay.json）
            plan_eps[eid] = {"mode": r["mode"], "assetHash": r["assetHash"], "plannedAt": _now()}
            old_span = state["episodes"].get(eid) if isinstance(state["episodes"].get(eid), dict) else {}
            old_render = old_span.get("render") if isinstance(old_span.get("render"), dict) else None
            keep_render = old_render if old_render and old_span.get("assetHash") == r["assetHash"] else None
            state["episodes"][eid] = {"plan": plan_eps[eid]}
            if keep_render:
                state["episodes"][eid]["render"] = keep_render
            continue
        old_design = _load_json_tolerant(pp["design"])
        old_hash = ""
        if isinstance(old_design, dict):
            try:
                old_hash = DK.design_fingerprint(old_design)
            except Exception:  # noqa: BLE001
                old_hash = ""
        if os.path.isfile(pp["design"]) and old_hash != r["designHash"]:
            bdir = os.path.join(pp["work"], "backup")
            os.makedirs(bdir, exist_ok=True)
            backup = os.path.join(bdir, "design.before-series-plan-%s.json" % stamp)
            n = 2
            while os.path.exists(backup):
                backup = os.path.join(bdir, "design.before-series-plan-%s-%d.json" % (stamp, n))
                n += 1
            shutil.copyfile(pp["design"], backup)
        _write_json(pp["design"], r["design"])
        _atomic_write(pp["effective"], r["effectiveText"])
        prop = _episode_proposal(series, ep, r["design"], r["override"], r["overridePaths"],
                                 anchor_state, r["designHash"], chosen)
        _write_json(pp["proposal"], prop)
        plan_eps[eid] = {"designHash": r["designHash"], "effectiveScriptHash": r["effectiveHash"],
                         "overrideHash": (r["override"] or {}).get("hash", ""),
                         "overridePaths": r["overridePaths"], "plannedAt": _now()}
        old_span = state["episodes"].get(eid) if isinstance(state["episodes"].get(eid), dict) else {}
        old_render = old_span.get("render") if isinstance(old_span.get("render"), dict) else None
        keep_render = old_render if old_render and old_span.get("designHash") == r["designHash"] else None
        state["episodes"][eid] = {"plan": plan_eps[eid]}
        if keep_render:
            state["episodes"][eid]["render"] = keep_render
        if old_hash and old_hash != r["designHash"]:
            changed.append(eid)
    state["anchorHash"] = anchor_state["anchorHash"]
    state["planAt"] = _now()
    state["planHash"] = _sha(plan_eps, 16)
    keep_ids = {e["id"] for e in series["episodes"]}
    for k in list(state["episodes"]):
        if k not in keep_ids:
            state["episodes"].pop(k, None)
    _write_json(state_p, state)
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "anchorHash": anchor_state["anchorHash"],
                          "episodes": [{"id": r["ep"]["id"], "mode": r.get("mode") or "draw",
                                       "designHash": r["designHash"],
                                       "assetHash": r.get("assetHash") or "",
                                       "overrides": r["overridePaths"],
                                       "changed": r["ep"]["id"] in changed} for r in rows]},
                         ensure_ascii=False))
        return 0
    print("== 已按系列锚点 %s 同步 %d 集" % (anchor_state["anchorHash"], len(rows)))
    for r in rows:
        ep = r["ep"]
        if r.get("mode") in ("footage", "hybrid"):
            print("   %s  第%d集  %-20s  %s" % (ep["id"], ep["order"], _clip(ep["title"], 20),
                                             "素材线（%s）asset=%s · 锚点参数已核对" % (r["mode"], r["assetHash"])))
            continue
        bits = ["design=%s" % r["designHash"]]
        if r["overridePaths"]:
            bits.append("override=%s" % ",".join(r["overridePaths"]))
        if ep["id"] in changed:
            bits.append("设计已变，旧成片/QA 将判过期")
        if _episode_todo(root, ep):
            bits.append("剧本仍有 TODO 占位")
        print("   %s  第%d集  %-20s  %s" % (ep["id"], ep["order"], _clip(ep["title"], 20), " | ".join(bits)))
    print("   下一步：python series.py render（可加 --full 交付档；默认快速档）")
    return 0


# ============================================================================
# 七、系列门禁 S1–S5（一致性 + 质量 + 观看体验）
# ============================================================================

_SRT_TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")
_LOUD_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*LUFS.*?(-?\d+(?:\.\d+)?)\s*dBTP")
_G4_RE = re.compile(r"(\d+)x(\d+)@([0-9.]+)")
_PUNCT_RE = re.compile(r"[\s\W_]+", re.UNICODE)


def _visible_len(text):
    return len(_PUNCT_RE.sub("", str(text or "")))


def _norm_text(text):
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _resolved_scenes(root, ep):
    p = _scenes_path(root, ep)
    if p:
        return p
    return os.path.normpath(os.path.join(HERE, "..", "assets", "scenes.py"))


def _parse_srt(path):
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        idx = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if idx is None:
            continue
        m = _SRT_TIME.search(lines[idx])
        if not m:
            continue
        g = m.groups()
        t0 = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + float("0." + g[3])
        t1 = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + float("0." + g[7])
        body = " ".join(lines[idx + 1:])
        cues.append({"start": t0, "end": t1, "text": body})
    return cues


def _gates_of(root, ep):
    pp = _episode_paths(root, ep)
    if not os.path.isfile(pp["gates"]):
        return None, "缺 work/gates.json（还没跑 qa/all）"
    data = _load_json_tolerant(pp["gates"])
    if not isinstance(data, dict):
        return None, "work/gates.json 不可读或不是 JSON 对象"
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return None, "work/gates.json 里 0 条门禁（qa 未执行）"
    return data, ""


def _gates_counts(items):
    c = {"pass": 0, "fail": 0, "skipped": 0, "other": 0}
    for it in items or []:
        st = it.get("status") if isinstance(it, dict) else None
        if st in c:
            c[st] += 1
        else:
            c["other"] += 1
    return c


def _footage_gates_of(root, ep):
    """读素材线 work/footage-gates.json -> (data, why)。缺/坏/0 条门禁返回原因。"""
    pp = _episode_paths(root, ep)
    p = os.path.join(pp["work"], "footage-gates.json")
    if not os.path.isfile(p):
        return None, "缺 work/footage-gates.json（素材线 qa 还没跑）"
    data = _load_json_tolerant(p)
    if not isinstance(data, dict):
        return None, "work/footage-gates.json 不可读或不是 JSON 对象"
    gates = data.get("gates")
    if not isinstance(gates, list) or not gates:
        return None, "work/footage-gates.json 里 0 条门禁（F 门禁未执行）"
    return data, ""


def _voice_key(design):
    """声线比较口径：anchor 的 voice 可能是裸 id 字符串或 {mode,id,...} 对象，统一取 id 字符串。"""
    v = (design.get("audio") or {}).get("voice") if isinstance(design, dict) else None
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        return str(v.get("id") or "")
    return ""


# ---------------------------------------------------------------- 素材线 / hybrid 单集校验（P1-9）
# 锚点对素材线集锁定哪些字段、不锁哪些字段（写进 references/series.md，避免「以为锁了其实没生效」）：
#   * 锁：voice id、music.mode（params/file/off）、music 参数 bpm/key/scale/mood、music.duck_db→voice_duck_db、
#         music.seed（strict 相等 / 非 strict 每集互异）、pacing.lead/tail、subtitle.size/family；
#   * 不锁：music.gain_db（footage 的 music_gain 是线性增益且受 F6「旁白/间隙 ≥12dB」约束，量纲不同不硬映射）、
#         sfx（素材线没有音效总线，写进锚点也不会进素材线成片）、visual 的构图/版式/字体（画面来自素材本身）；
#         hybrid 的叠层外观由 overlay.json 的 png 决定、字幕由 overlay.subtitle 决定，锚点 palette 只在绘制叠层图时参考。
FOOTAGE_DEFAULT_LEAD = 0.35
FOOTAGE_DEFAULT_TAIL = 0.55
FOOTAGE_DEFAULT_SUB_SIZE = 46


def _diag_json(path, what):
    """读素材线 JSON：返回 (doc, err)。缺文件/坏 JSON/非对象都给出人话原因，不抛异常。"""
    if not os.path.isfile(path):
        return None, "缺 %s：%s" % (what, path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        return None, "%s 读不出来（坏 JSON？）：%s" % (what, e)
    if not isinstance(data, dict):
        return None, "%s 顶层必须是对象" % what
    return data, ""


def _validate_footage_doc(root, ep, doc, path):
    """轻量校验 footage.json 核心契约（与 footagekit.load_footage 同口径，纯标准库、不 import 重模块）。"""
    issues = []
    rel = _rel(root, path)
    if not str(doc.get("title") or "").strip():
        issues.append("%s 缺 title" % rel)
    lines = doc.get("lines")
    if not isinstance(lines, list) or not lines:
        issues.append("%s 的 lines 必须是非空数组" % rel)
        lines = []
    seen_ids = set()
    for i, ln in enumerate(lines):
        if not isinstance(ln, dict):
            issues.append("%s lines[%d] 不是对象" % (rel, i)); continue
        lid = str(ln.get("id") or "")
        if not re.match(r"^[A-Za-z0-9_.-]+$", lid):
            issues.append("%s lines[%d].id=%r 非法（只允许字母/数字/下划线/点/连字符）" % (rel, i, ln.get("id")))
        elif lid in seen_ids:
            issues.append("%s lines[] 的 id 重复：%s" % (rel, lid))
        seen_ids.add(lid)
        if not str(ln.get("text") or "").strip():
            issues.append("%s lines[%s] 缺 text（朗读文本）" % (rel, lid or i))
        shot = ln.get("shot")
        if not isinstance(shot, dict):
            issues.append("%s lines[%s].shot 必须是对象（source + at）" % (rel, lid or i))
        else:
            if not str(shot.get("source") or "").strip():
                issues.append("%s lines[%s].shot.source 不能为空" % (rel, lid or i))
            at = shot.get("at")
            if isinstance(at, bool) or not isinstance(at, (int, float)) or float(at) < 0:
                issues.append("%s lines[%s].shot.at 必须是非负数字" % (rel, lid or i))
    srcs = doc.get("sources")
    if not isinstance(srcs, list) or not srcs:
        issues.append("%s 的 sources 必须是非空数组（至少一个素材源）" % rel)
        srcs = []
    src_ids = set()
    for i, s in enumerate(srcs):
        if not isinstance(s, dict):
            issues.append("%s sources[%d] 不是对象" % (rel, i)); continue
        sid = str(s.get("id") or "")
        if not re.match(r"^[A-Za-z0-9_.-]+$", sid):
            issues.append("%s sources[%d].id=%r 非法" % (rel, i, s.get("id")))
        elif sid in src_ids:
            issues.append("%s sources[] 的 id 重复：%s" % (rel, sid))
        src_ids.add(sid)
        if not str(s.get("path") or "").strip() and not str(s.get("url") or "").strip():
            issues.append("%s sources[%s] 必须给 path（本地文件）或 url（远程）" % (rel, sid or i))
        kind = s.get("kind")
        if kind not in (None, "video", "audio", "image"):
            issues.append("%s sources[%s].kind=%r 非法（video/audio/image）" % (rel, sid or i, kind))
    for ln in lines:
        if isinstance(ln, dict) and isinstance(ln.get("shot"), dict):
            sid = str(ln["shot"].get("source") or "")
            if sid and src_ids and sid not in src_ids:
                issues.append("%s lines[%s].shot.source=%r 不在 sources 里" % (rel, ln.get("id"), sid))
    return issues


def _anchor_voice_id(anchor):
    v = ((anchor.get("audio") or {}).get("voice")) if isinstance(anchor, dict) else None
    if isinstance(v, str):
        return v, ""
    if isinstance(v, dict):
        if str(v.get("mode") or "edge_id") == "wav":
            return "", "锚点声线是 wav 模式（单条现成录音），素材线旁白只支持单一 edge voice id，无法映射"
        return str(v.get("id") or ""), ""
    return "", "锚点缺 audio.voice"


def _footage_anchor_issues(series, anchor, foot):
    """素材线 / hybrid 单集的锚点锁定校验：锚点对声音/节奏/字幕参数的约束是否被 footage.json 遵守。
    返回问题列表（空=一致）。设计取舍见本节开头注释与 references/series.md。"""
    issues = []
    level = series["level"]
    a_audio = anchor.get("audio") if isinstance(anchor.get("audio"), dict) else {}
    f_audio = foot.get("audio") if isinstance(foot.get("audio"), dict) else {}
    # 1) 声线
    want_voice, v_err = _anchor_voice_id(anchor)
    if v_err:
        issues.append(v_err)
    else:
        got_voice = str(f_audio.get("voice") or "").strip()
        if not got_voice:
            issues.append("footage.json 缺 audio.voice：素材线声线由系列锚点锁定为 %s，必须显式写" % want_voice)
        elif got_voice != want_voice:
            issues.append("声线与锚点不一致：footage.audio.voice=%r，锚点=%r" % (got_voice, want_voice))
    # 2) 配乐模式与参数
    a_music = a_audio.get("music") if isinstance(a_audio.get("music"), dict) else {}
    f_music = f_audio.get("music") if isinstance(f_audio.get("music"), dict) else None
    a_mode = str(a_music.get("mode") or "params")
    if a_mode == "off":
        try:
            mg = float(f_audio.get("music_gain", 0.05))
        except (TypeError, ValueError):
            mg = 0.05
        if mg != 0.0:
            issues.append("锚点配乐为 off，但 footage.audio.music_gain=%r（应为 0 且不写 music_file）" % f_audio.get("music_gain"))
        if str(f_audio.get("music_file") or "").strip():
            issues.append("锚点配乐为 off，但 footage.audio.music_file 非空")
    elif a_mode == "file":
        want_file = os.path.basename(str(a_music.get("file") or ""))
        got_file = os.path.basename(str(f_audio.get("music_file") or ""))
        if not got_file:
            issues.append("锚点配乐为 file（%r），footage.audio.music_file 必须显式指向同源配乐" % (a_music.get("file"),))
        elif want_file and got_file != want_file:
            issues.append("配乐文件与锚点不一致：footage.audio.music_file=%r，锚点=%r" % (f_audio.get("music_file"), a_music.get("file")))
    else:
        if not isinstance(f_music, dict) or not f_music:
            issues.append("锚点配乐为 params，但 footage.audio.music 缺参数块（至少写 bpm/key/scale/mood）")
        else:
            locked = ["bpm", "key", "scale", "mood"] if level != "loose" else ["key", "scale"]
            for k in locked:
                if k not in a_music or a_music.get(k) is None:
                    continue
                got = f_music.get(k)
                if k == "bpm":
                    try:
                        same = got is not None and abs(float(got) - float(a_music[k])) < 1e-9
                    except (TypeError, ValueError):
                        same = False
                else:
                    same = got is not None and str(got) == str(a_music[k])
                if not same:
                    issues.append("锁定配乐参数 %s 与锚点不一致：footage.audio.music.%s=%r，锚点=%r"
                                  % (k, k, got, a_music[k]))
            if level == "loose":
                if str(f_music.get("mood") or "") != str(a_music.get("mood") or ""):
                    issues.append("loose 档也不允许改配乐 mood：footage=%r，锚点=%r" % (f_music.get("mood"), a_music.get("mood")))
            # seed 必须存在且为整数：strict 相等由 _footage_design_view + S2 再核，非 strict 每集互异由 S2 核
            if not _is_int(f_music.get("seed")):
                issues.append("footage.audio.music.seed 必须是整数（系列按集派生配乐 seed）")
    # 3) 旁白侧链深度（锚点 music.duck_db 的量纲 = dB，对应 footage.audio.voice_duck_db，缺省 6.0）
    if a_music.get("duck_db") is not None:
        try:
            want_duck = float(a_music["duck_db"])
        except (TypeError, ValueError):
            want_duck = None
        if want_duck is not None:
            got_duck = f_audio.get("voice_duck_db", 6.0)
            try:
                got_duck_f = float(got_duck)
            except (TypeError, ValueError):
                got_duck_f = None
            if got_duck_f is None or abs(got_duck_f - want_duck) > 1e-6:
                issues.append("旁白侧链与锚点不一致：footage.audio.voice_duck_db=%r，锚点 audio.music.duck_db=%r（缺省 6.0）"
                              % (got_duck, a_music["duck_db"]))
    # 4) 节奏 lead / tail（footage 缺省 0.35 / 0.55）
    a_pace = anchor.get("pacing") if isinstance(anchor.get("pacing"), dict) else {}
    f_pace = foot.get("pacing") if isinstance(foot.get("pacing"), dict) else {}
    for key, dflt in (("lead", FOOTAGE_DEFAULT_LEAD), ("tail", FOOTAGE_DEFAULT_TAIL)):
        want = a_pace.get(key, dflt)
        got = f_pace.get(key, dflt)
        try:
            same = abs(float(want) - float(got)) < 1e-6
        except (TypeError, ValueError):
            same = False
        if not same:
            issues.append("节奏 pacing.%s 与锚点不一致：footage.pacing.%s=%r，锚点=%r" % (key, key, got, want))
    # 5) 字幕样式（大小/字族；颜色等视觉项不要求素材线可表达）
    a_sub = (anchor.get("visual") or {}).get("subtitle") if isinstance((anchor.get("visual") or {}).get("subtitle"), dict) else {}
    f_sub = foot.get("subtitle") if isinstance(foot.get("subtitle"), dict) else {}
    want_size = a_sub.get("size", FOOTAGE_DEFAULT_SUB_SIZE)
    got_size = f_sub.get("size", FOOTAGE_DEFAULT_SUB_SIZE)
    try:
        size_same = int(want_size) == int(got_size)
    except (TypeError, ValueError):
        size_same = False
    if not size_same:
        issues.append("字幕字号与锚点不一致：footage.subtitle.size=%r，锚点 visual.subtitle.size=%r" % (got_size, want_size))
    want_fam = a_sub.get("family")
    got_fam = f_sub.get("family")
    if want_fam:
        if str(got_fam or "") != str(want_fam):
            issues.append("字幕字族与锚点不一致：footage.subtitle.family=%r，锚点=%r（必须显式对齐）" % (got_fam, want_fam))
    elif got_fam not in (None, "", "sans"):
        issues.append("锚点未指定字幕字族（默认 sans），但 footage.subtitle.family=%r 偏离了锚点" % (got_fam,))
    return issues


def _footage_design_view(series, anchor, ep, foot):
    """把 footage.json 的声音/节奏参数投影成 design 形状，供 S2（声音一致）与 S1（设计指纹可见）复用。
    这不是「派生 design」：不写 design.json，只把锚点锁定的字段映射到同一比较口径。"""
    a = anchor.get("audio") if isinstance(anchor.get("audio"), dict) else {}
    a_music = a.get("music") if isinstance(a.get("music"), dict) else {}
    f_audio = foot.get("audio") if isinstance(foot.get("audio"), dict) else {}
    f_music = f_audio.get("music") if isinstance(f_audio.get("music"), dict) else {}
    a_mode = str(a_music.get("mode") or "params")
    # gain_db / duck_db 取锚点原值：footage 的 music_gain 量纲不同不映射（S1 已单独校验 duck_db→voice_duck_db）
    if a_mode == "off":
        music = {"mode": "off", "scale": a_music.get("scale"), "key": a_music.get("key"),
                 "bpm": a_music.get("bpm"), "mood": a_music.get("mood"),
                 "gain_db": a_music.get("gain_db"), "duck_db": a_music.get("duck_db"),
                 "seed": f_music.get("seed") if isinstance(f_music, dict) else None}
    elif a_mode == "file":
        music = {"mode": "file", "scale": a_music.get("scale"), "key": a_music.get("key"),
                 "bpm": a_music.get("bpm"), "mood": a_music.get("mood"),
                 "gain_db": a_music.get("gain_db"), "duck_db": a_music.get("duck_db"),
                 "seed": f_music.get("seed") if isinstance(f_music, dict) else None}
    else:
        music = {"mode": "params", "scale": f_music.get("scale"), "key": f_music.get("key"),
                 "bpm": f_music.get("bpm"), "mood": f_music.get("mood"),
                 "gain_db": a_music.get("gain_db"), "duck_db": a_music.get("duck_db"),
                 "seed": f_music.get("seed")}
    voice = str(f_audio.get("voice") or "")
    return {"audio": {"voice": voice, "music": music, "sfx": {}},
            "pacing": {"lead": (foot.get("pacing") or {}).get("lead", FOOTAGE_DEFAULT_LEAD),
                       "tail": (foot.get("pacing") or {}).get("tail", FOOTAGE_DEFAULT_TAIL)}}


def _episode_asset_issues(series, root, anchor_state, ep):
    """footage / hybrid 单集的 S1 检查项：footage.json / overlay.json 合法 + F-gates 存在/结构有效 + 锚点锁定。"""
    issues = []
    pp = _episode_paths(root, ep)
    mode = _episode_mode(ep)
    foot_p = _episode_asset(root, ep, "footage.json")
    foot, ferr = _diag_json(foot_p, "footage.json")
    if ferr:
        issues.append("%s 模式但 %s（素材线集必须有合法 footage.json）" % (mode, ferr))
    else:
        issues.extend(_validate_footage_doc(root, ep, foot, foot_p))
        try:
            issues.extend(_footage_anchor_issues(series, anchor_state["design"], foot))
        except Exception as e:  # noqa: BLE001
            issues.append("锚点锁定校验异常：%s: %s" % (type(e).__name__, e))
    # 交付路径参数必须与系列 format.video 一致（否则 S4 的规格比对必红，提前在 S1 点名）
    if isinstance(foot, dict) and isinstance(foot.get("video"), dict):
        want_v = series["format"]["video"]
        for k in ("width", "height"):
            if k in foot["video"] and int(foot["video"].get(k) or 0) != int(want_v[k]):
                issues.append("footage.video.%s=%r 与系列 format.video.%s=%r 不一致"
                              % (k, foot["video"].get(k), k, want_v[k]))
        if "fps" in foot["video"] and int(foot["video"].get("fps") or 0) != int(want_v["fps"]):
            issues.append("footage.video.fps=%r 与系列 format.video.fps=%r 不一致" % (foot["video"].get("fps"), want_v["fps"]))
    if mode == "hybrid":
        ov_p = _episode_asset(root, ep, "overlay.json")
        ov, oerr = _diag_json(ov_p, "overlay.json")
        if oerr:
            issues.append("hybrid 模式但 %s（hybrid 形态 3 必须写 overlay.json，见 references/hybrid-overlay.md）" % oerr)
        else:
            orel = _rel(root, ov_p)
            layers = ov.get("layers")
            if layers is None:
                layers = []
            if not isinstance(layers, list):
                issues.append("%s 的 layers 必须是数组" % orel)
                layers = []
            for i, ly in enumerate(layers):
                if not isinstance(ly, dict):
                    issues.append("%s layers[%d] 不是对象" % (orel, i)); continue
                png = str(ly.get("png") or "").strip()
                if not png:
                    issues.append("%s layers[%d] 缺 png（叠加层透明图路径）" % (orel, i))
                else:
                    cand = png if os.path.isabs(png) else os.path.join(pp["dir"], png)
                    if not os.path.isfile(cand):
                        issues.append("%s layers[%d].png 不存在：%s（相对集目录或绝对路径）" % (orel, i, png))
                if not ly.get("bind") and ly.get("at") is None:
                    issues.append("%s layers[%d] 缺时间窗（bind 或 at）" % (orel, i))
            sub = ov.get("subtitle")
            if isinstance(sub, str) and sub.strip():
                sp = sub if os.path.isabs(sub) else os.path.join(pp["work"], sub)
                if not os.path.isfile(sp):
                    issues.append("%s 声明了 subtitle=%r，但 work 下找不到该字幕文件" % (orel, sub))
    # F1–F9 门禁产物必须存在且结构可读（具体判据结果由 S4 按 fail/skipped 逐条核）
    fg_p = os.path.join(pp["work"], "footage-gates.json")
    fg, gerr = _diag_json(fg_p, "work/footage-gates.json")
    if gerr:
        issues.append("%s 模式但 %s（先跑 footage.py --stage all / series.py render）" % (mode, gerr))
    else:
        gl = fg.get("gates")
        if not isinstance(gl, list) or not gl:
            issues.append("work/footage-gates.json 里 0 条素材线门禁（F1–F9 未执行）")
        else:
            got_ids = {str(g.get("gate")) for g in gl if isinstance(g, dict)}
            need_ids = ["F%d" % n for n in range(1, 10)]
            miss = [gid for gid in need_ids if gid not in got_ids]
            if miss:
                issues.append("work/footage-gates.json 缺门禁：%s" % "、".join(miss))
    return issues

def _style_issue_for_episode(series, root, anchor_state, ep):
    pp = _episode_paths(root, ep)
    eid = ep["id"]
    DK = _import_designkit(series)
    anchor = anchor_state["design"]
    mode = _episode_mode(ep)
    if mode in ("footage", "hybrid"):
        # 素材线 / hybrid：不要求 design.json / proposal.json；锚点只锁声音/节奏/字幕参数，
        # S1 校验 footage.json（+ hybrid 的 overlay.json）合法、F-gates 存在、锚点锁定一致。
        issues = _episode_asset_issues(series, root, anchor_state, ep)
        return {"issues": issues, "paths": [], "expectedHash": "", "actualHash": "", "actual": None,
                "mode": mode}
    issues, paths = [], []
    expected = None
    try:
        ov = _load_overrides(root, ep)
        expected, paths = derive_episode_design(series, anchor, ep, ov)
    except (NeedUser, Failure) as e:
        issues.append(str(e))
    actual = None
    if not os.path.isfile(pp["design"]):
        issues.append("缺 work/design.json（先跑 python series.py plan）")
    else:
        actual = _load_json_tolerant(pp["design"])
        if not isinstance(actual, dict):
            issues.append("work/design.json 不是合法 JSON 对象")
            actual = None
    actual_hash = ""
    if isinstance(actual, dict):
        actual_hash = DK.design_fingerprint(actual)
        bad = DK.validate_design(actual)
        if bad:
            issues.append("design 校验失败：%s" % "；".join(bad[:3]))
        if expected is not None:
            diff = _diff_paths(actual, expected)
            if diff:
                issues.append("work/design.json 与锚点派生结果不一致：%s（不要手改 design.json；要偏离请写 series-overrides.json 并重跑 plan）"
                               % "；".join(diff[:5]))
            prop = _load_json_tolerant(pp["proposal"]) if os.path.isfile(pp["proposal"]) else None
            if not isinstance(prop, dict) or prop.get("status") != "confirmed" or not prop.get("chosen"):
                issues.append("work/proposal.json 缺失或未确认（重跑 python series.py plan）")
            else:
                if str(prop.get("designHash") or "") != actual_hash:
                    issues.append("proposal.designHash 与 design.json 不一致（design 被改过；重跑 plan 或恢复设计）")
                ps = prop.get("series") if isinstance(prop.get("series"), dict) else {}
                if str(ps.get("anchorHash") or "") != anchor_state["anchorHash"]:
                    issues.append("proposal 绑定的锚点 %s 与当前 %s 不一致（重跑 plan）"
                                   % (ps.get("anchorHash"), anchor_state["anchorHash"]))
                if str(ps.get("episode") or "") != eid:
                    issues.append("proposal 绑定集号 %r 与当前 %r 不一致" % (ps.get("episode"), eid))
    intake = _load_json_tolerant(os.path.join(pp["work"], "intake.json"))
    if isinstance(intake, dict):
        mode = intake.get("mode") if isinstance(intake.get("mode"), dict) else {}
        resolved = mode.get("resolved")
        if resolved in ("footage", "hybrid"):
            issues.append("合集当前只支持零素材自绘线；本集 intake 模式=%s（素材线 / hybrid 留待后续扩展）" % resolved)
    for rel in ("footage.json", "overlay.json"):
        # 单集根（episodes/<id>/）与实际工作目录（work/）都要查：
        # 素材线 / hybrid 产物通常落在 work/ 下（intake 之外还可能直接写 footage.json / overlay.json）；
        # 旧实现只查集目录，work/ 下的素材产物会被 S1 放行（2026-12-28 边界验证暴露）。
        for base in (pp["dir"], pp["work"]):
            if os.path.isfile(os.path.join(base, rel)):
                issues.append("检测到 %s：合集当前只支持零素材自绘线（素材 / hybrid 尚未纳入系列锚点）"
                              % _rel(root, os.path.join(base, rel)))
                break
    # 有效剧本新鲜度：改过 film.json / 模板后必须先 plan 重新生成 work/series-film.json；
    # 否则 verify 会拿旧有效剧本 + 旧 gates 冒充通过（虚假交付凭据）。
    try:
        raw = _read_film(root, ep)
        fresh_eff = _effective_script(series, ep, _sorted_episodes(series), raw)
        disk_eff = _load_json_tolerant(pp["effective"]) if os.path.isfile(pp["effective"]) else None
        if not isinstance(disk_eff, dict):
            issues.append("缺 work/series-film.json（先跑 python series.py plan）")
        elif _canonical(disk_eff) != _canonical(fresh_eff):
            issues.append("work/series-film.json 与当前 film.json / 模板重算结果不一致（改过剧本或模板；先跑 python series.py plan）")
    except NeedUser as e:
        issues.append(str(e))
    return {"issues": issues, "paths": paths,
            "expectedHash": DK.design_fingerprint(expected) if isinstance(expected, dict) else "",
            "actualHash": actual_hash, "actual": actual}


def _gate_s1(series, root, anchor_state):
    eps = _sorted_episodes(series)
    if not anchor_state["ok"]:
        return {"id": "S1", "title": "风格身份（锚点 / 派生 / override 绑定）", "status": "fail",
                "detail": anchor_state.get("reason") or "锚点未确认", "checks": [], "episodes": {}}
    checks, ep_rows = [], {}
    scenes_map = {}
    for ep in eps:
        eid = ep["id"]
        res = _style_issue_for_episode(series, root, anchor_state, ep)
        mode = _episode_mode(ep)
        if mode in ("footage", "hybrid"):
            # 素材线 / hybrid 不参与 scenes.py 一致性（画面不来自自绘场景函数）
            if res["issues"]:
                checks.append({"level": "fail", "episode": eid, "msg": "；".join(res["issues"])})
                ep_rows[eid] = {"status": "fail", "issues": res["issues"], "mode": mode}
            else:
                checks.append({"level": "pass", "episode": eid,
                               "msg": "%s 产物与锚点参数（声线/配乐/节奏/字幕）一致" % mode})
                ep_rows[eid] = {"status": "pass", "mode": mode, "assets": [
                    _rel(root, _episode_asset(root, ep, "footage.json"))] + (
                    [_rel(root, _episode_asset(root, ep, "overlay.json"))] if mode == "hybrid" else [])}
            continue
        sc = _resolved_scenes(root, ep)
        scenes_map.setdefault(_rel(root, sc), []).append(eid)
        if res["issues"]:
            checks.append({"level": "fail", "episode": eid, "msg": "；".join(res["issues"])})
            ep_rows[eid] = {"status": "fail", "issues": res["issues"], "mode": mode}
        else:
            checks.append({"level": "pass", "episode": eid,
                           "msg": "与锚点 / 派生一致" + (("（override: %s）" % ",".join(res["paths"])) if res["paths"] else "")})
            ep_rows[eid] = {"status": "pass", "overrides": res["paths"], "designHash": res["actualHash"],
                            "scenes": _rel(root, sc), "mode": mode}
    hashes = {rel: _sha1_file(os.path.join(root, rel)) for rel in scenes_map}
    if len(set(hashes.values())) > 1:
        msg = "各集使用的 scenes.py 不一致（%s）：系列画面逻辑必须统一；把共用绘制器放合集根 scenes.py，或全部用内置渲染器" % hashes
        checks.append({"level": "fail", "episode": "*", "msg": msg})
        ep_rows["_scenes"] = {"status": "fail", "msg": msg}
    fails = [c for c in checks if c["level"] == "fail"]
    detail = "%d/%d 集与锚点 / 派生一致" % (len(eps) - len([k for k, v in ep_rows.items() if k != "_scenes" and v.get("status") == "fail"]), len(eps))
    if fails:
        detail += "；问题：" + "；".join("%s: %s" % (c["episode"], _clip(c["msg"], 90)) for c in fails[:3])
    return {"id": "S1", "title": "风格身份（锚点 / 派生 / override 绑定）",
            "status": "fail" if fails else "pass", "detail": detail, "checks": checks, "episodes": ep_rows}


def _gate_s2(series, root, anchor_state):
    eps = _sorted_episodes(series)
    if not anchor_state["ok"]:
        return {"id": "S2", "title": "声音一致（声线 / 配乐参数与 seed / 响度）", "status": "fail",
                "detail": anchor_state.get("reason") or "锚点未确认", "checks": [], "episodes": {}}
    anchor = anchor_state["design"]
    level = series["level"]
    qa = _qa(series)
    checks, ep_rows, fails, missing = [], {}, [], []
    locked_music = ["mode", "scale", "key", "gain_db", "duck_db"]
    if level != "loose":
        locked_music += ["bpm", "mood"]

    def _music(design):
        mu = (design.get("audio") or {}).get("music") or {}
        return {k: mu.get(k) for k in locked_music}

    def _voice(design):
        return _voice_key(design)

    def _sfx(design):
        sfx = (design.get("audio") or {}).get("sfx") or {}
        return _canonical({k: sfx.get(k) for k in ("enabled", "density", "gain_db")})

    base_voice, base_music, base_sfx = _voice(anchor), _music(anchor), _sfx(anchor)
    seeds = {}
    for ep in eps:
        eid = ep["id"]
        pp = _episode_paths(root, ep)
        mode = _episode_mode(ep)
        issues = []
        if mode in ("footage", "hybrid"):
            # 素材线 / hybrid：不读 design.json；把 footage.json 的声线/配乐/节奏投影成同一比较口径
            foot = None
            if os.path.isfile(_episode_asset(root, ep, "footage.json")):
                foot = _load_json_tolerant(_episode_asset(root, ep, "footage.json"))
            if not isinstance(foot, dict):
                issues.append("缺可读的 footage.json（素材线集先写 footage.json）")
            else:
                design = _footage_design_view(series, anchor, ep, foot)
        else:
            design = _load_json_tolerant(pp["design"]) if os.path.isfile(pp["design"]) else None
        if design is not None and not isinstance(design, dict):
            issues.append("缺 work/design.json（先 plan）")
        elif isinstance(design, dict):
            if _voice(design) != base_voice:
                issues.append("声线与锚点不一致")
            if _music(design) != base_music:
                issues.append("锁定配乐参数与锚点不一致（%s）" % " / ".join(locked_music))
            if mode == "draw" and _sfx(design) != base_sfx:
                issues.append("音效配置与锚点不一致")
            seed = ((design.get("audio") or {}).get("music") or {}).get("seed")
            if not _is_int(seed):
                issues.append("配乐 seed 不是整数")
            else:
                seeds[eid] = seed
        if issues:
            fails.append("%s: %s" % (eid, "；".join(issues)))
            checks.append({"level": "fail", "episode": eid, "msg": "；".join(issues)})
            ep_rows[eid] = {"status": "fail", "issues": issues}
        else:
            ep_rows[eid] = {"status": "pass", "seed": seeds.get(eid), "metrics": {"mode": mode}}
            checks.append({"level": "pass", "episode": eid,
                           "msg": "声线 / 锁定配乐参数 / 音效一致" + ("（素材线：投影自 footage.json）" if mode != "draw" else "")})
    # seed 策略：strict 全部等于锚点；其余每集互异
    if not fails and len(seeds) == len(eps):
        anchor_seed = ((anchor.get("audio") or {}).get("music") or {}).get("seed")
        seed_issues = []
        if level == "strict":
            bad = {k: v for k, v in seeds.items() if v != anchor_seed}
            if bad:
                seed_issues.append("strict 档要求各集 seed == 锚点 seed=%r，实际 %s" % (anchor_seed, bad))
        else:
            by_seed = {}
            for eid, sd in seeds.items():
                by_seed.setdefault(sd, []).append(eid)
            dup = {k: v for k, v in by_seed.items() if len(v) > 1}
            if dup:
                seed_issues.append("配乐 seed 必须每集互异，重复：%s" % "；".join("seed=%s -> %s" % (k, ",".join(v)) for k, v in dup.items()))
        if seed_issues:
            fails.extend(seed_issues)
            checks.append({"level": "fail", "episode": "*", "msg": "；".join(seed_issues)})
            ep_rows["_seed"] = {"status": "fail", "msg": "；".join(seed_issues)}
        else:
            checks.append({"level": "pass", "episode": "*",
                           "msg": ("各集 seed 均为锚点 seed" if level == "strict" else "各集 seed 互异：%s" % seeds)})
    # 响度 / 真峰实测（来自单集 G5 detail）
    measured, miss = {}, []
    for ep in eps:
        eid = ep["id"]
        mode = _episode_mode(ep)
        lufs = tp = None
        gate_failed = False
        gate_detail = ""
        if mode in ("footage", "hybrid"):
            # 素材线：实测响度在 footage-gates.json 的 general.loudness（F6 另查旁白主导）
            fg, why = _footage_gates_of(root, ep)
            if fg is None:
                miss.append("%s（%s）" % (eid, why))
                continue
            lo = ((fg.get("general") or {}).get("loudness")) if isinstance(fg.get("general"), dict) else None
            if not isinstance(lo, dict) or "I" not in lo or "TP" not in lo:
                if isinstance(lo, dict) and lo.get("error"):
                    fails.append("%s: 通用质检响度测量失败（%s）" % (eid, _clip(str(lo.get("error")), 80)))
                    checks.append({"level": "fail", "episode": eid, "msg": "响度测量失败"})
                else:
                    miss.append("%s（footage-gates.json 缺 general.loudness I/TP）" % eid)
                continue
            try:
                lufs, tp = float(lo["I"]), float(lo["TP"])
            except (TypeError, ValueError):
                miss.append("%s（loudness 不是数字）" % eid)
                continue
        else:
            data, why = _gates_of(root, ep)
            if data is None:
                miss.append("%s（%s）" % (eid, why))
                continue
            by = {str(it.get("id")): it for it in data.get("items") or [] if isinstance(it, dict)}
            it = by.get("G5")
            if not it:
                miss.append("%s（缺 G5）" % eid)
                continue
            m = _LOUD_RE.search(str(it.get("detail") or ""))
            if not m:
                if it.get("status") == "fail":
                    fails.append("%s: G5 响度门禁 fail（%s）" % (eid, it.get("detail")))
                    checks.append({"level": "fail", "episode": eid, "msg": "G5 fail"})
                else:
                    miss.append("%s（G5 无可解析实测）" % eid)
                continue
            lufs, tp = float(m.group(1)), float(m.group(2))
            gate_failed = it.get("status") == "fail"
            gate_detail = str(it.get("detail") or "")
        measured[eid] = {"lufs": lufs, "tp": tp}
        if isinstance(ep_rows.get(eid), dict):
            ep_rows[eid]["metrics"] = dict(ep_rows[eid].get("metrics") or {}, **measured[eid])
        if gate_failed:
            fails.append("%s: G5 fail（%.1f LUFS / %.1f dBTP；%s）" % (eid, lufs, tp, gate_detail))
            checks.append({"level": "fail", "episode": eid, "msg": "G5 fail"})
        elif not (float(qa["loudness_min"]) <= lufs <= float(qa["loudness_max"])) or tp > float(qa["true_peak_max"]) + 1e-9:
            fails.append("%s: 响度/真峰超系列范围（%.1f LUFS / %.1f dBTP；要求 %.1f~%.1f LUFS 且 ≤ %.1f dBTP）"
                          % (eid, lufs, tp, float(qa["loudness_min"]), float(qa["loudness_max"]), float(qa["true_peak_max"])))
            checks.append({"level": "fail", "episode": eid, "msg": "响度/真峰超范围"})
        else:
            checks.append({"level": "pass", "episode": eid, "msg": "%.1f LUFS / %.1f dBTP" % (lufs, tp)})
    if len(measured) < len(eps):
        missing = [m for m in miss]
    if fails:
        status = "fail"
    elif missing:
        status = "skipped"
    else:
        status = "pass"
    detail = "声线/配乐参数/音效一致；seed=%s" % seeds
    if missing:
        detail += "；缺响度实测：%s" % "、".join(missing[:4])
    if fails:
        detail += "；失败：" + "；".join(fails[:3])
    return {"id": "S2", "title": "声音一致（声线 / 配乐参数与 seed / 响度）", "status": status,
            "detail": detail, "checks": checks, "episodes": ep_rows, "missing": missing}


_ASS_TIME = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)")


def _ass_ts(text):
    m = _ASS_TIME.search(str(text or ""))
    if not m:
        return None
    h, mi, s, frac = m.groups()
    return int(h) * 3600 + int(mi) * 60 + int(s) + float("0." + frac)


def _parse_ass(path):
    """解析素材线 work/sub.ass 的 Main 字幕条（忽略片尾 Note 出处卡）。坏格式返回 None。"""
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    cues = []
    for ln in text.splitlines():
        if not ln.startswith("Dialogue:"):
            continue
        parts = ln[len("Dialogue:"):].strip().split(",", 9)
        if len(parts) < 10:
            continue
        style = parts[3].strip()
        if style != "Main":
            continue
        t0, t1 = _ass_ts(parts[1]), _ass_ts(parts[2])
        if t0 is None or t1 is None:
            continue
        body = re.sub(r"\{[^}]*\}", "", parts[9])
        body = body.replace("\\N", "").replace("\\n", "").strip()
        cues.append({"start": t0, "end": t1, "text": body})
    return cues


def _gate_s3(series, root, anchor_state):
    eps = _sorted_episodes(series)
    qa = _qa(series)
    checks, ep_rows, fails, missing = [], {}, [], []
    for ep in eps:
        eid = ep["id"]
        pp = _episode_paths(root, ep)
        mode = _episode_mode(ep)
        metrics = {}
        issues = []
        eff = None
        if mode in ("footage", "hybrid"):
            # 素材线 / hybrid：结构来自该集实际剧本（hybrid 形态 1 有 film.json；形态 3 读 footage.json 的 lines）；
            # 系列模板 intro/outro 不注入素材线（footage.py 不认模板行），因此不要求 hook/outro kind。
            foot_p = _episode_asset(root, ep, "footage.json")
            foot = _load_json_tolerant(foot_p) if os.path.isfile(foot_p) else None
            if not isinstance(foot, dict) or not isinstance(foot.get("lines"), list) or not foot.get("lines"):
                missing.append("%s（缺/坏 footage.json：素材线集先写 footage.json）" % eid)
            else:
                eff = {"lines": foot["lines"]}
        else:
            # 结构：首行 hook / 末行 outro（用内存有效剧本，不依赖磁盘残留）
            try:
                raw = _read_film(root, ep)
                eff = _effective_script(series, ep, eps, raw)
                lines = eff.get("lines") or []
                if not lines:
                    issues.append("有效剧本没有 lines")
                else:
                    if str(lines[0].get("kind") or "") != "hook":
                        issues.append("开场行 kind=%r 应为 hook" % lines[0].get("kind"))
                    if str(lines[-1].get("kind") or "") != "outro":
                        issues.append("收尾行 kind=%r 应为 outro（由模板或原剧本保证）" % lines[-1].get("kind"))
            except NeedUser as e:
                if "剧本不存在" in str(e):
                    missing.append("%s（缺剧本）" % eid)
                else:
                    issues.append(str(e))
        tl = _load_json_tolerant(pp["timeline"]) if os.path.isfile(pp["timeline"]) else None
        if mode in ("footage", "hybrid"):
            # 素材线 timeline 形态：{total, lines:[{id,start,end,shot_start,shot_end,voice/dur...}]}，镜头数看 edl.json
            rows = tl.get("lines") if isinstance(tl, dict) else None
            if not isinstance(rows, list) or not rows or float(tl.get("total") or 0.0) <= 0:
                missing.append("%s（缺/坏 work/timeline.json：先出片或跑 footage.py --stage edl）" % eid)
            else:
                total = float(tl.get("total") or 0.0)
                edl = _load_json_tolerant(os.path.join(pp["work"], "edl.json")) if os.path.isfile(os.path.join(pp["work"], "edl.json")) else None
                n_clips = len((edl or {}).get("shots") or []) if isinstance(edl, dict) else len(rows)
                n_clips = max(1, int(n_clips or len(rows)))
                avg_scene = total / n_clips
                speak_chars, speak_dur = 0, 0.0
                for s in rows:
                    if not isinstance(s, dict):
                        continue
                    speak_chars += _visible_len(s.get("text") or s.get("sub"))
                    if s.get("voice_start") is not None and s.get("voice_end") is not None:
                        d = float(s.get("voice_end") or 0.0) - float(s.get("voice_start") or 0.0)
                    else:
                        d = float(s.get("end") or 0.0) - float(s.get("start") or 0.0)
                    speak_dur += max(0.05, d)
                cps = speak_chars / speak_dur if speak_dur > 0 else 0.0
                metrics.update({"total": round(total, 2), "scenes": len(rows), "clips": n_clips,
                                "avgScene": round(avg_scene, 2), "cps": round(cps, 2)})
                if not (float(qa["duration_min"]) - 1e-6 <= total <= float(qa["duration_max"]) + 1e-6):
                    issues.append("时长 %.1fs 不在系列范围 [%.1f, %.1f]s" % (total, float(qa["duration_min"]), float(qa["duration_max"])))
                if not (float(qa["avg_scene_min"]) - 1e-6 <= avg_scene <= float(qa["avg_scene_max"]) + 1e-6):
                    issues.append("平均镜头时长 %.2fs 超出 [%.1f, %.1f]s" % (avg_scene, float(qa["avg_scene_min"]), float(qa["avg_scene_max"])))
                if not (float(qa["cps_min"]) - 1e-6 <= cps <= float(qa["cps_max"]) + 1e-6):
                    issues.append("语速 %.2f cps 超出 [%.1f, %.1f]" % (cps, float(qa["cps_min"]), float(qa["cps_max"])))
            # 字幕可读性：素材线实际落盘是 work/sub.ass（ASS），不是 sub.srt
            ass = os.path.join(pp["work"], "sub.ass")
            if not os.path.isfile(ass):
                missing.append("%s（缺 work/sub.ass）" % eid)
            else:
                cues = _parse_ass(ass)
                if not cues:
                    issues.append("work/sub.ass 解析不出任何 Main 字幕条")
                else:
                    min_dur = min(max(0.0, c["end"] - c["start"]) for c in cues)
                    max_cps = max((_visible_len(c["text"]) / max(0.05, c["end"] - c["start"])) for c in cues)
                    metrics.update({"cues": len(cues), "minSubDur": round(min_dur, 2), "maxSubCps": round(max_cps, 2)})
                    if min_dur < float(qa["sub_min_dur"]) - 1e-6:
                        issues.append("最短字幕停留 %.2fs < %.2fs" % (min_dur, float(qa["sub_min_dur"])))
                    if max_cps > float(qa["sub_cps_max"]) + 1e-6:
                        issues.append("字幕峰值阅读速度 %.1f cps > %.1f" % (max_cps, float(qa["sub_cps_max"])))
        else:
            if not isinstance(tl, dict) or not isinstance(tl.get("scenes"), list) or not tl.get("scenes"):
                missing.append("%s（缺/坏 work/timeline.json：先出片或跑 layout）" % eid)
            else:
                scenes = tl["scenes"]
                total = float(tl.get("total") or 0.0)
                avg_scene = total / max(1, len(scenes))
                speak_chars, speak_dur = 0, 0.0
                for s in scenes:
                    if not isinstance(s, dict):
                        continue
                    speak_chars += _visible_len(s.get("text") or s.get("sub"))
                    speak_dur += max(0.05, float(s.get("voice_end") or 0.0) - float(s.get("voice_start") or 0.0))
                cps = speak_chars / speak_dur if speak_dur > 0 else 0.0
                metrics.update({"total": round(total, 2), "scenes": len(scenes),
                                "avgScene": round(avg_scene, 2), "cps": round(cps, 2)})
                if not (float(qa["duration_min"]) - 1e-6 <= total <= float(qa["duration_max"]) + 1e-6):
                    issues.append("时长 %.1fs 不在系列范围 [%.1f, %.1f]s" % (total, float(qa["duration_min"]), float(qa["duration_max"])))
                if not (float(qa["avg_scene_min"]) - 1e-6 <= avg_scene <= float(qa["avg_scene_max"]) + 1e-6):
                    issues.append("平均镜头时长 %.2fs 超出 [%.1f, %.1f]s" % (avg_scene, float(qa["avg_scene_min"]), float(qa["avg_scene_max"])))
                if not (float(qa["cps_min"]) - 1e-6 <= cps <= float(qa["cps_max"]) + 1e-6):
                    issues.append("语速 %.2f cps 超出 [%.1f, %.1f]" % (cps, float(qa["cps_min"]), float(qa["cps_max"])))
            # 字幕可读性（基于实际落盘的 sub.srt）
            if not os.path.isfile(pp["sub"]):
                missing.append("%s（缺 work/sub.srt）" % eid)
            else:
                cues = _parse_srt(pp["sub"])
                if not cues:
                    issues.append("work/sub.srt 解析不出任何字幕条")
                else:
                    min_dur = min(max(0.0, c["end"] - c["start"]) for c in cues)
                    max_cps = max((_visible_len(c["text"]) / max(0.05, c["end"] - c["start"])) for c in cues)
                    metrics.update({"cues": len(cues), "minSubDur": round(min_dur, 2), "maxSubCps": round(max_cps, 2)})
                    if min_dur < float(qa["sub_min_dur"]) - 1e-6:
                        issues.append("最短字幕停留 %.2fs < %.2fs" % (min_dur, float(qa["sub_min_dur"])))
                    if max_cps > float(qa["sub_cps_max"]) + 1e-6:
                        issues.append("字幕峰值阅读速度 %.1f cps > %.1f" % (max_cps, float(qa["sub_cps_max"])))
        ep_rows[eid] = {"status": "fail" if issues else "pass", "metrics": metrics, "issues": issues, "mode": mode}
        if issues:
            fails.append("%s: %s" % (eid, "；".join(issues)))
            checks.append({"level": "fail", "episode": eid, "msg": "；".join(issues)})
        else:
            checks.append({"level": "pass", "episode": eid,
                           "msg": "时长 %.1fs · 均镜 %.1fs · %.1f cps · 字幕 %.2fs/%.1f cps"
                                  % (metrics.get("total", 0), metrics.get("avgScene", 0), metrics.get("cps", 0),
                                     metrics.get("minSubDur", 0), metrics.get("maxSubCps", 0))})
    if fails:
        status = "fail"
    elif missing:
        status = "skipped"
    else:
        status = "pass"
    detail = "时长范围 [%.1f, %.1f]s；语速 [%.1f, %.1f] cps" % (float(qa["duration_min"]), float(qa["duration_max"]), float(qa["cps_min"]), float(qa["cps_max"]))
    if missing:
        detail += "；缺证据：%s" % "、".join(missing[:4])
    if fails:
        detail += "；失败：" + "；".join(fails[:3])
    return {"id": "S3", "title": "节奏结构（时长 / 镜头密度 / 语速 / 字幕可读性）", "status": status,
            "detail": detail, "checks": checks, "episodes": ep_rows, "missing": missing}


def _gate_s4(series, root, anchor_state, strict=False, full_qa=False):
    eps = _sorted_episodes(series)
    fmt = series["format"]
    want_w, want_h, want_fps = int(fmt["video"]["width"]), int(fmt["video"]["height"]), float(fmt["video"]["fps"])
    checks, ep_rows, fails, missing = [], {}, [], []
    for ep in eps:
        eid = ep["id"]
        pp = _episode_paths(root, ep)
        mode = _episode_mode(ep)
        if mode in ("footage", "hybrid"):
            # 素材线 / hybrid：复用 F1–F9 门禁（footage-gates.json）+ 成片/QC 报告 + 输入指纹新鲜度 + 平台交付规格
            issues, ep_missing, ep_skips, ep_waived = [], [], [], []
            counts = {"pass": 0, "fail": 0, "skipped": 0}
            qc_f = os.path.join(os.path.dirname(pp["out"]), "QC-REPORT-footage.md")
            if not os.path.isfile(pp["out"]) or os.path.getsize(pp["out"]) <= 0:
                ep_missing.append("缺成片 %s" % _rel(root, pp["out"]))
            if not os.path.isfile(qc_f) or os.path.getsize(qc_f) <= 0:
                ep_missing.append("缺单集 QC-REPORT-footage.md")
            fg, why = _footage_gates_of(root, ep)
            if fg is None:
                ep_missing.append(why)
            else:
                foot_p = _episode_asset(root, ep, "footage.json")
                foot = _load_json_tolerant(foot_p) if os.path.isfile(foot_p) else None
                edl_p = os.path.join(pp["work"], "edl.json")
                edl = _load_json_tolerant(edl_p) if os.path.isfile(edl_p) else None
                if not isinstance(foot, dict) or not isinstance(edl, dict):
                    issues.append("缺可读的 footage.json / work/edl.json，无法复算 F 门禁内容指纹")
                else:
                    try:
                        import footageqa as FQ  # noqa: PLC0415
                        want_fp = FQ._fingerprint(foot, edl)
                    except Exception as e:  # noqa: BLE001
                        want_fp = ""
                        issues.append("无法复算 F 门禁内容指纹（%s: %s）" % (type(e).__name__, _clip(str(e), 80)))
                    if want_fp and str(fg.get("fingerprint") or "") != want_fp:
                        issues.append("footage-gates.fingerprint 与当前 footage.json/edl.json 不一致（旧 QA 已过期，重跑 footage.py --stage qa/all）")
                g_out = str(fg.get("out") or "")
                if g_out and os.path.abspath(g_out) != os.path.abspath(pp["out"]):
                    issues.append("footage-gates.out=%s 与系列成片路径 %s 不一致（旧 QA 对应别的成片）"
                                  % (_clip(g_out, 60), _rel(root, pp["out"])))
                items = [it for it in fg.get("gates") or [] if isinstance(it, dict)]
                for it in items:
                    st = it.get("status")
                    if st in counts:
                        counts[st] += 1
                by_f = {str(it.get("gate")): it for it in items}
                for gid in ["F%d" % n for n in range(1, 10)]:
                    it = by_f.get(gid)
                    if not it:
                        issues.append("footage-gates 缺 %s" % gid)
                        continue
                    st = it.get("status")
                    if st == "fail":
                        issues.append("%s 门禁 fail：%s" % (gid, _clip(it.get("detail"), 80)))
                    elif st == "skipped":
                        ep_skips.append(gid)
                    elif st != "pass":
                        issues.append("%s 门禁状态异常：%r" % (gid, st))
                # 平台交付规格（G17 同口径）：按系列 format.video 画布 + timeline.total 复核
                plat = fmt.get("platform") or ""
                if plat:
                    tl = _load_json_tolerant(pp["timeline"]) if os.path.isfile(pp["timeline"]) else None
                    total = float((tl or {}).get("total") or 0.0) if isinstance(tl, dict) else 0.0
                    try:
                        import platforms as PLT  # noqa: PLC0415
                        canonical = PLT.canonical_id(plat)
                        if canonical and total > 0:
                            res = PLT.check_delivery(canonical, width=want_w, height=want_h, duration_s=total)
                            if not res.get("ok"):
                                issues.append("平台 %s 交付规格不符：%s"
                                              % (plat, "；".join(f.get("code", "?") for f in (res.get("fails") or [])[:4])))
                    except ValueError as e:
                        issues.append("平台交付规格复核失败：%s" % e)
            if issues:
                status = "fail"
                fails.append("%s: %s" % (eid, "；".join(issues)))
                checks.append({"level": "fail", "episode": eid, "msg": "；".join(issues)})
            elif ep_missing or ep_skips:
                status = "skipped"
                why2 = "；".join((ep_missing + (["未执行：%s" % ",".join(ep_skips)] if ep_skips else []))[:5])
                missing.append("%s（%s）" % (eid, why2))
                checks.append({"level": "skipped", "episode": eid, "msg": why2})
            else:
                status = "pass"
                checks.append({"level": "pass", "episode": eid,
                               "msg": "素材线 F 门禁 pass %d / fail 0 / skipped 0" % counts.get("pass", 0)})
            ep_rows[eid] = {"status": status, "counts": counts, "mode": mode,
                            "fails": [c for c in checks if c.get("episode") == eid and c["level"] == "fail"],
                            "skipped": ep_skips, "waived": ep_waived,
                            "out": _rel(root, pp["out"]), "qc": _rel(root, qc_f)}
            continue
        issues, ep_missing, ep_skips, ep_waived = [], [], [], []
        counts = {"pass": 0, "fail": 0, "skipped": 0}
        if not os.path.isfile(pp["out"]) or os.path.getsize(pp["out"]) <= 0:
            ep_missing.append("缺成片 %s" % _rel(root, pp["out"]))
        if not os.path.isfile(pp["qc"]) or os.path.getsize(pp["qc"]) <= 0:
            ep_missing.append("缺单集 QC-REPORT.md")
        data, why = _gates_of(root, ep)
        if data is None:
            ep_missing.append(why)
        else:
            items = [it for it in data.get("items") or [] if isinstance(it, dict)]
            by = {str(it.get("id")): it for it in items}
            counts = _gates_counts(data.get("items"))
            # 输入指纹必须与当前有效剧本 / design / scenes 一致（防旧 QA 冒充）
            exp = {"script": _sha1_file(pp["effective"]), "design": _sha1_file(pp["design"]),
                   "scenes": _sha1_file(_resolved_scenes(root, ep))}
            got = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
            for k in ("script", "design", "scenes"):
                if exp[k] == "missing":
                    issues.append("缺当前输入（%s）" % {"script": "work/series-film.json", "design": "work/design.json", "scenes": "scenes.py"}[k])
                elif str(got.get(k) or "") != exp[k]:
                    issues.append("gates.inputs.%s 与当前输入不一致（旧 QA/旧成片已过期，需重渲或重跑 all）" % k)
            # 通知项：G16 是 advisory，不阻断也不计 skipped
            item_fails, item_skips, bad_items = [], [], []
            for raw_it in data.get("items") or []:
                if not isinstance(raw_it, dict):
                    bad_items.append("非对象条目"); continue
                gid = str(raw_it.get("id") or "?"); st = raw_it.get("status")
                if gid in ADVISORY_IDS:
                    continue
                if st == "fail":
                    item_fails.append(gid)
                elif st == "skipped":
                    item_skips.append(gid)
                elif st != "pass":
                    item_fails.append("%s(状态 %r)" % (gid, st))
            if bad_items:
                issues.append("gates 有损坏条目：%s" % "；".join(bad_items[:3]))
            if item_fails:
                issues.append("单集门禁 fail：%s" % "、".join(item_fails))
            g4 = by.get("G4")
            if not g4:
                issues.append("gates 缺 G4 容器门禁（qa 未完整执行）")
            elif g4.get("status") != "pass":
                issues.append("G4 容器门禁=%s：%s" % (g4.get("status"), _clip(g4.get("detail"), 60)))
            else:
                mm = _G4_RE.search(str(g4.get("detail") or ""))
                if not mm:
                    issues.append("G4 detail 解析不出分辨率/帧率：%s" % _clip(g4.get("detail"), 60))
                else:
                    gw, gh, gf = int(mm.group(1)), int(mm.group(2)), float(mm.group(3))
                    if (gw, gh) != (want_w, want_h) or abs(gf - want_fps) > 0.05:
                        issues.append("成片规格 %dx%d@%.2f 与系列 %dx%d@%.2f 不一致" % (gw, gh, gf, want_w, want_h, want_fps))
            plat = fmt.get("platform") or ""
            if plat:
                g17 = by.get("G17")
                if g17 is None:
                    ep_skips.append("G17"); ep_missing.append("缺 G17 平台门禁")
                elif g17.get("status") == "fail":
                    issues.append("G17 平台门禁 fail：%s" % _clip(g17.get("detail"), 80))
                elif g17.get("status") == "skipped":
                    ep_skips.append("G17")
            if full_qa:
                for gid in ("G11", "G12"):
                    it = by.get(gid)
                    if not it or it.get("status") != "pass":
                        issues.append("--full-qa 要求 %s=pass，当前=%s" % (gid, (it or {}).get("status") or "缺失"))
            for sid in item_skips:
                if full_qa and sid in ("G11", "G12"):
                    continue
                if sid in S4_SKIPPABLE_IDS:
                    ep_waived.append(sid)
                    continue
                ep_skips.append(sid)
        if issues:
            status = "fail"
            fails.append("%s: %s" % (eid, "；".join(issues)))
            checks.append({"level": "fail", "episode": eid, "msg": "；".join(issues)})
        elif ep_missing or ep_skips:
            status = "skipped"
            why = "；".join((ep_missing + (["未执行：%s" % ",".join(ep_skips)] if ep_skips else []))[:5])
            missing.append("%s（%s）" % (eid, why))
            checks.append({"level": "skipped", "episode": eid, "msg": why})
        else:
            status = "pass"
            checks.append({"level": "pass", "episode": eid,
                           "msg": "单集门禁 pass %d / fail 0 / skipped 0" % counts.get("pass", 0)})
        ep_rows[eid] = {"status": status, "counts": counts, "mode": "draw",
                        "fails": [c for c in checks if c.get("episode") == eid and c["level"] == "fail"],
                        "skipped": ep_skips, "waived": ep_waived,
                        "out": _rel(root, pp["out"]), "qc": _rel(root, pp["qc"])}
    if fails:
        status = "fail"
    elif missing:
        status = "skipped"
    else:
        status = "pass"
    detail = "交付规格 %dx%d@%d（%s）" % (want_w, want_h, int(want_fps), fmt["layout"])
    if fmt.get("platform"):
        detail += " · 平台 %s" % fmt["platform"]
    if full_qa:
        detail += " · 全量档（G11/G12 必须 pass）"
    waived = sorted({w for row in ep_rows.values() for w in (row.get("waived") or [])})
    if waived:
        detail += " · 已豁免 skipped：%s（按设计/非系列闸门，详见各集 QC）" % ",".join(waived)
    if missing:
        detail += "；未完成：%s" % "、".join(missing[:4])
    if fails:
        detail += "；失败：" + "；".join(fails[:3])
    return {"id": "S4", "title": "交付规格（单集门禁 / 画幅 / 平台 / 全量 QA）", "status": status,
            "detail": detail, "checks": checks, "episodes": ep_rows, "missing": missing}


def _gate_s5(series, root, anchor_state):
    eps = _sorted_episodes(series)
    qa = _qa(series)
    checks, ep_rows, fails, missing = [], {}, [], []
    orders = [int(e["order"]) for e in eps]
    if sorted(orders) != list(range(1, len(eps) + 1)):
        fails.append("集序不是从 1 开始连续：%s" % orders)
    else:
        checks.append({"level": "pass", "episode": "*", "msg": "集序连续：%s" % " → ".join(e["id"] for e in eps)})
    raws, effs = {}, {}
    for ep in eps:
        eid = ep["id"]
        if _episode_mode(ep) in ("footage", "hybrid"):
            # 素材线 / hybrid：台词以 footage.json 的 lines 为准；若同时有 film.json（hybrid 形态 1）一并纳入去重
            foot_p = _episode_asset(root, ep, "footage.json")
            foot = _load_json_tolerant(foot_p) if os.path.isfile(foot_p) else None
            if not isinstance(foot, dict) or not isinstance(foot.get("lines"), list) or not foot.get("lines"):
                missing.append("%s（缺/坏 footage.json）" % eid)
                continue
            lines = list(foot["lines"])
            film_p = _episode_paths(root, ep)["script"]
            if os.path.isfile(film_p):
                film_raw = _load_json_tolerant(film_p)
                if isinstance(film_raw, dict) and isinstance(film_raw.get("lines"), list):
                    lines += [ln for ln in film_raw["lines"] if isinstance(ln, dict)]
            raws[eid] = {"lines": lines}
            continue
        try:
            raw = _read_film(root, ep)
            raws[eid] = raw
            effs[eid] = _effective_script(series, ep, eps, raw)
        except NeedUser as e:
            if "剧本不存在" in str(e):
                missing.append("%s（缺剧本）" % eid)
            else:
                fails.append("%s: %s" % (eid, e))
                checks.append({"level": "fail", "episode": eid, "msg": str(e)})
    # 1) 重复标题
    titles = {}
    for ep in eps:
        titles.setdefault(_norm_text(ep["title"]), []).append(ep["id"])
    for t, ids in titles.items():
        if len(ids) > 1:
            fails.append("集标题重复：%s -> %s" % (t, ids))
            checks.append({"level": "fail", "episode": "*", "msg": "集标题重复：%s" % ids})
    # 2) 跨集重复台词（忽略模板注入行）
    groups = {}
    total_lines = 0
    for eid, raw in raws.items():
        for ln in raw.get("lines") or []:
            if not isinstance(ln, dict):
                continue
            if str(ln.get("id") or "") in RESERVED_IDS:
                continue
            nt = _norm_text(ln.get("text"))
            if not nt:
                continue
            total_lines += 1
            groups.setdefault(nt, {})
            groups[nt].setdefault(eid, 0)
            groups[nt][eid] += 1
    dup_groups = {k: v for k, v in groups.items() if len(v) > 1}
    dup_ratio = sum(sum(v.values()) for v in dup_groups.values()) / total_lines if total_lines else 0.0
    if len(dup_groups) > int(qa["duplicate_line_max"]):
        sample = [];
        for k, v in list(dup_groups.items())[:3]:
            sample.append("%s×%s" % (_clip(k, 16), list(v.keys())))
        fails.append("跨集重复台词 %d 组（允许 %d）：%s" % (len(dup_groups), int(qa["duplicate_line_max"]), "；".join(sample)))
        checks.append({"level": "fail", "episode": "*", "msg": "跨集重复台词 %d 组" % len(dup_groups)})
    else:
        checks.append({"level": "pass", "episode": "*", "msg": "无跨集重复台词（重复占比 %.1f%%）" % (dup_ratio * 100)})
    # 3) 开场第一句相似度
    openings = {}
    for eid, raw in raws.items():
        first = next((ln for ln in (raw.get("lines") or []) if isinstance(ln, dict) and _norm_text(ln.get("text"))), None)
        if first:
            openings[eid] = _norm_text(first.get("text"))
    sim_max = 0.0
    sim_pair = None
    ids = list(openings)
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            r = difflib.SequenceMatcher(None, openings[ids[i]], openings[ids[j]]).ratio()
            if r > sim_max:
                sim_max, sim_pair = r, (ids[i], ids[j])
    if sim_max > float(qa["opening_similarity_max"]) + 1e-9:
        fails.append("开场第一句过于相似：%s / %s（相似度 %.2f > %.2f）" % (sim_pair[0], sim_pair[1], sim_max, float(qa["opening_similarity_max"])))
        checks.append({"level": "fail", "episode": "*", "msg": "开场相似度 %.2f" % sim_max})
    elif len(openings) >= 2:
        checks.append({"level": "pass", "episode": "*", "msg": "开场第一句最大相似度 %.2f" % sim_max})
    # 4) 时长离散度
    totals = {}
    for ep in eps:
        tl = _load_json_tolerant(_episode_paths(root, ep)["timeline"])
        if isinstance(tl, dict) and float(tl.get("total") or 0) > 0:
            totals[ep["id"]] = round(float(tl["total"]), 2)
    spread = None
    if len(eps) >= 2:
        if len(totals) < len(eps):
            missing.append("时长离散度缺 %d 集 timeline" % (len(eps) - len(totals)))
        else:
            spread = max(totals.values()) / max(0.01, min(totals.values()))
            if spread > float(qa["duration_spread_max"]) + 1e-9:
                fails.append("集间时长差异过大：最长/最短=%.2f > %.2f（%s）" % (spread, float(qa["duration_spread_max"]), totals))
                checks.append({"level": "fail", "episode": "*", "msg": "时长离散度 %.2f" % spread})
            else:
                checks.append({"level": "pass", "episode": "*", "msg": "时长离散度 %.2f（上限 %.2f）" % (spread, float(qa["duration_spread_max"]))})
    # 5) 模板 / 下集预告 / 开场收尾结构（只对 draw 集：素材线 / hybrid 的台词由 footage.json 决定，不注入系列模板行）
    tpl = _templates(series)
    for idx, ep in enumerate(eps):
        eid = ep["id"]
        if _episode_mode(ep) in ("footage", "hybrid"):
            first_txt = next((ln.get("text") for ln in (raws.get(eid) or {}).get("lines") or [] if isinstance(ln, dict)), "")
            ep_rows[eid] = {"status": "pass" if eid in raws else "skipped", "issues": [],
                            "opening": _clip(first_txt, 30), "mode": _episode_mode(ep),
                            "note": "素材线 / hybrid 不注入系列片头/下集预告模板行"}
            if eid in raws:
                checks.append({"level": "pass", "episode": eid, "msg": "素材线 / hybrid：无系列模板行（按设计）"})
            continue
        eff = effs.get(eid)
        if not isinstance(eff, dict):
            continue
        lines = eff.get("lines") or []
        e_issues = []
        if not lines:
            e_issues.append("有效剧本没有 lines")
        else:
            first, last = lines[0], lines[-1]
            if str(first.get("kind") or "") != "hook":
                e_issues.append("开场 kind=%r 应为 hook" % first.get("kind"))
            if str(last.get("kind") or "") != "outro":
                e_issues.append("收尾 kind=%r 应为 outro" % last.get("kind"))
        intro = tpl.get("intro") if isinstance(tpl.get("intro"), dict) else {}
        outro = tpl.get("outro") if isinstance(tpl.get("outro"), dict) else {}
        if intro.get("enabled", True):
            if not lines or str(lines[0].get("id")) != INTRO_ID:
                e_issues.append("缺少系列片头行 %s（templates.intro 已开启）" % INTRO_ID)
        if outro.get("enabled", True):
            has_next = idx + 1 < len(eps)
            if has_next and outro.get("next_preview", True):
                nxt = eps[idx + 1]
                if not lines or str(lines[-1].get("id")) != NEXT_ID:
                    e_issues.append("缺少下集预告行 %s" % NEXT_ID)
                else:
                    blob = " ".join(str(lines[-1].get(k) or "") for k in ("text", "sub", "big"))
                    if _norm_text(nxt["title"]) and _norm_text(nxt["title"]) not in _norm_text(blob):
                        e_issues.append("下集预告没有指向下一集标题《%s》（检查 templates.outro.next_text/next_sub）" % nxt["title"])
            elif not has_next:
                if outro.get("end_text"):
                    if not lines or str(lines[-1].get("id")) != FINALE_ID:
                        e_issues.append("大结局缺少收束行 %s" % FINALE_ID)
                    else:
                        ctx, _n = _template_ctx(series, ep, eps)
                        want = _render_template(outro.get("end_text"), ctx, "templates.outro.end_text")
                        if str(lines[-1].get("text") or "") != want:
                            e_issues.append("大结局收束句与模板不一致（有效剧本过期？重跑 plan/render）")
        ep_rows[eid] = {"status": "fail" if e_issues else "pass", "issues": e_issues,
                        "opening": _clip(next((ln.get("text") for ln in (raws.get(eid) or {}).get("lines") or [] if isinstance(ln, dict)), ""), 30)}
        if e_issues:
            fails.append("%s: %s" % (eid, "；".join(e_issues)))
            checks.append({"level": "fail", "episode": eid, "msg": "；".join(e_issues)})
        else:
            checks.append({"level": "pass", "episode": eid, "msg": "开场/收尾/下集预告齐全"})
    if fails:
        status = "fail"
    elif missing:
        status = "skipped"
    else:
        status = "pass"
    detail = "集序连续 / 无重复台词 / 开场不雷同 / 时长离散度%s / 片头·下集预告·收尾模板齐全" % (("=%.2f" % spread) if spread is not None else "（单集不适用）")
    if missing:
        detail += "；缺证据：%s" % "、".join(missing[:4])
    if fails:
        detail += "；失败：" + "；".join(fails[:3])
    return {"id": "S5", "title": "观看体验（集序 / 去重 / 时长离散 / 片头·下集预告）", "status": status,
            "detail": detail, "checks": checks, "episodes": ep_rows, "missing": missing,
            "metrics": {"durationSpread": spread, "duplicateGroups": len(dup_groups),
                        "duplicateRatio": round(dup_ratio, 4), "openingSimMax": round(sim_max, 3),
                        "totals": totals}}


def _snapshot(series, root):
    """系列内容快照：任何会改变成片/证书的输入变化都会改变它（不含 series/gates 自身）。"""
    eps_out = []
    for ep in _sorted_episodes(series):
        pp = _episode_paths(root, ep)
        row = {
            "id": ep["id"], "order": ep["order"], "title": ep["title"],
            "script": _sha256_file(pp["script"]) if os.path.isfile(pp["script"]) else None,
            "effective": _sha256_file(pp["effective"]) if os.path.isfile(pp["effective"]) else None,
            "design": _sha256_file(pp["design"]) if os.path.isfile(pp["design"]) else None,
            "gates": _sha256_file(pp["gates"]) if os.path.isfile(pp["gates"]) else None,
            "out": _sha256_file(pp["out"]) if os.path.isfile(pp["out"]) else None,
        }
        if _episode_mode(ep) in ("footage", "hybrid"):
            # 素材线 / hybrid：脚本与门禁在 footage.json / overlay.json / footage-gates.json，必须进快照指纹
            fg_p = os.path.join(pp["work"], "footage-gates.json")
            ov_p = _episode_asset(root, ep, "overlay.json")
            ft_p = _episode_asset(root, ep, "footage.json")
            row.update({"mode": _episode_mode(ep),
                        "footage": _sha256_file(ft_p) if os.path.isfile(ft_p) else None,
                        "overlay": _sha256_file(ov_p) if os.path.isfile(ov_p) else None,
                        "footageGates": _sha256_file(fg_p) if os.path.isfile(fg_p) else None})
        eps_out.append(row)
    style = os.path.join(root, SERIES_DIR, STYLE_NAME)
    return {"schema": SCHEMA, "series": _sha256_file(os.path.join(root, SERIES_FILE)),
            "anchor": _sha256_file(style) if os.path.isfile(style) else None,
            "templates": _sha(_templates(series), 16), "episodes": eps_out}


def _snapshot_hash(series, root):
    return _sha(_snapshot(series, root), 16)


def evaluate_series(series, root, anchor_state, strict=False, full_qa=False):
    items = [
        _gate_s1(series, root, anchor_state),
        _gate_s2(series, root, anchor_state),
        _gate_s3(series, root, anchor_state),
        _gate_s4(series, root, anchor_state, strict=strict, full_qa=full_qa),
        _gate_s5(series, root, anchor_state),
    ]
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    for it in items:
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    snap = _snapshot_hash(series, root)
    payload = {"schema": SCHEMA, "at": _now(),
               "series": {"id": series["id"], "title": series["title"],
                          "level": series["level"], "format": series["format"]},
               "anchorHash": anchor_state.get("anchorHash") or "",
               "strict": bool(strict), "fullQa": bool(full_qa),
               "snapshotHash": snap, "counts": counts, "items": items, "byId": {it["id"]: it for it in items}}
    return payload


def _episode_report_rows(series, payload):
    eps = _sorted_episodes(series)
    by = payload.get("byId") or {}
    s1 = (by.get("S1") or {}).get("episodes") or {}
    s2 = (by.get("S2") or {}).get("episodes") or {}
    s3 = (by.get("S3") or {}).get("episodes") or {}
    s4 = (by.get("S4") or {}).get("episodes") or {}
    s5 = (by.get("S5") or {}).get("episodes") or {}
    rows = []
    for ep in eps:
        eid = ep["id"]
        m3 = (s3.get(eid) or {}).get("metrics") or {}
        m2 = (s2.get(eid) or {}).get("metrics") or {}
        g4 = s4.get(eid) or {}
        c = g4.get("counts") or {}
        rows.append({"id": eid, "order": ep["order"], "title": ep["title"],
                     "duration": m3.get("total"), "avgScene": m3.get("avgScene"), "cps": m3.get("cps"),
                     "minSubDur": m3.get("minSubDur"), "maxSubCps": m3.get("maxSubCps"),
                     "lufs": m2.get("lufs"), "tp": m2.get("tp"), "seed": (s2.get(eid) or {}).get("seed"),
                     "gates": c, "style": (s1.get(eid) or {}).get("status"),
                     "delivery": g4.get("status"), "experience": (s5.get(eid) or {}).get("status"),
                     "issues": (s1.get(eid) or {}).get("issues", []) + (s2.get(eid) or {}).get("issues", [])
                                + (s3.get(eid) or {}).get("issues", []) + (s5.get(eid) or {}).get("issues", [])})
    return rows


def _conclusion(payload, series):
    counts = payload.get("counts") or {}
    strict, full = bool(payload.get("strict")), bool(payload.get("fullQa"))
    fail_ids = [it["id"] for it in payload["items"] if it["status"] == "fail"]
    skip_ids = [it["id"] for it in payload["items"] if it["status"] == "skipped"]
    review = payload.get("review") if isinstance(payload.get("review"), dict) else None
    rv_bad = review is not None and not review.get("ok")
    if fail_ids:
        return "未通过：%s fail（%d 项）" % ("、".join(fail_ids), counts.get("fail", 0))
    if rv_bad and (strict or full):
        return "未通过（交付档）：系列评审包生成失败（%s）" % (review.get("error") or "未知原因")
    if skip_ids and strict:
        return "未通过（严格档）：skipped 视为失败，未完成 %s" % "、".join(skip_ids)
    if skip_ids:
        return "有条件通过：%s skipped（没执行 ≠ 通过；交付前用 --strict --full-qa）" % "、".join(skip_ids)
    if rv_bad:
        return "有条件通过：系列评审包生成失败（%s）" % (review.get("error") or "未知原因")
    if not full:
        return "通过（迭代档）：S1–S5 全部执行且通过；交付前请再跑 --strict --full-qa"
    return "通过：S1–S5 本次全部执行且通过（严格档 + 全量 QA）"


def _render_report_md(series, payload):
    counts = payload.get("counts") or {}
    L = []
    L.append("# 合集 QC 报告（系列一致性与质量）— 《%s》" % series["title"])
    L.append("")
    L.append("> 本报告由 `series.py verify` 自动生成，是**系列交付凭据**。")
    L.append("> 口径：`pass` = 查过且通过；`fail` = 查了没过；`skipped` = **本次没执行**（不等于通过）。")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append("| 合集 | %s（`%s`） |" % (series["title"], series["id"]))
    L.append("| 档位 | `%s` |" % series["level"])
    L.append("| 档数 / 范围 | %d 集 · 单集 %.1f~%.1fs |" % (len(series["episodes"]), float(_qa(series)["duration_min"]), float(_qa(series)["duration_max"])))
    L.append("| 规格 | %dx%d@%d · %s · 平台 %s |" % (series["format"]["video"]["width"], series["format"]["video"]["height"], series["format"]["video"]["fps"], series["format"]["layout"], series["format"].get("platform") or "未指定"))
    L.append("| 锚点指纹 | `%s` |" % (payload.get("anchorHash") or "-"))
    L.append("| 内容快照 | `%s` |" % (payload.get("snapshotHash") or "-"))
    L.append("| 生成时间 | %s |" % payload.get("at", "-"))
    L.append("| 严格档 | %s（skipped 视为失败） |" % ("是" if payload.get("strict") else "否"))
    L.append("| 全量 QA 要求 | %s（G11/G12 必须 pass） |" % ("是" if payload.get("fullQa") else "否"))
    L.append("| 门禁合计 | pass %d · fail %d · skipped %d |" % (counts.get("pass", 0), counts.get("fail", 0), counts.get("skipped", 0)))
    L.append("| 结论 | **%s** |" % _conclusion(payload, series))
    L.append("")
    L.append("## 一、系列门禁矩阵")
    L.append("")
    L.append("| 门禁 | 判据 | 结果 | 实测 / 说明 |")
    L.append("|---|---|---|---|")
    for it in payload.get("items") or []:
        L.append("| `%s` | %s | **%s** | %s |" % (it["id"], it["title"], it["status"], str(it.get("detail") or "-").replace("|", "\\|")))
    L.append("")
    L.append("## 二、分集指标")
    L.append("")
    L.append("| 集 | 标题 | 时长 s | 镜头/均长 s | 语速 cps | 响度 LUFS / 真峰 dBTP | 单集门禁 pass/fail/skip | 风格 | 体验 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for r in _episode_report_rows(series, payload):
        g = r.get("gates") or {}
        dur = ("%.1f" % r["duration"]) if isinstance(r.get("duration"), (int, float)) else "—"
        avg = ("%.1f" % r["avgScene"]) if isinstance(r.get("avgScene"), (int, float)) else "—"
        cps = ("%.2f" % r["cps"]) if isinstance(r.get("cps"), (int, float)) else "—"
        if isinstance(r.get("lufs"), (int, float)):
            loud = "%.1f / %.1f" % (r["lufs"], r.get("tp", 0.0))
        else:
            loud = "—（未测）"
        gtxt = ("%d / %d / %d" % (g.get("pass", 0), g.get("fail", 0), g.get("skipped", 0))) if g else "—"
        L.append("| `%s` | %s | %s | %s | %s | %s | %s | %s | %s |"
                 % (r["id"], str(r["title"]).replace("|", "\\|"), dur, avg, cps, loud, gtxt,
                    r.get("style") or "—", r.get("experience") or "—"))
    L.append("")
    L.append("## 三、失败 / 未完成明细")
    L.append("")
    any_row = False
    for it in payload.get("items") or []:
        for c in it.get("checks") or []:
            if c.get("level") in ("fail", "skipped"):
                L.append("- `%s` [%s] %s: %s" % (it["id"], c["level"], c.get("episode", "*"), c.get("msg", "")))
                any_row = True
    if not any_row:
        L.append("（无：所有已执行检查均通过）")
    L.append("")
    L.append("## 四、结论（照抄，别自己发挥）")
    L.append("")
    L.append("- **%s**" % _conclusion(payload, series))
    L.append("- 机器可读源：`series/gates.json`")
    review = payload.get("review") if isinstance(payload.get("review"), dict) else None
    if review:
        L.append("- 系列评审包：`%s`（生成包 ≠ 评审完成；须由干净上下文评审者逐条给结论）" % (review.get("packet") or "series/review/PACKET.md"))
    L.append("")
    return "\n".join(L)


# ============================================================================
# 八、render：全量预检 + 逐集隔离执行 + 增量复用
# ============================================================================

def _select_episodes(series, spec):
    eps = _sorted_episodes(series)
    s = str(spec or "").strip()
    if not s or s.lower() in ("all", "*"):
        return eps
    want = [x.strip() for x in s.split(",") if x.strip()]
    if not want:
        return eps
    by = {e["id"]: e for e in eps}
    unknown = [x for x in want if x not in by]
    if unknown:
        raise NeedUser("--episodes 里有不存在的集：%s（现有：%s）" % (",".join(unknown), ",".join(e["id"] for e in eps)))
    wset = set(want)
    return [e for e in eps if e["id"] in wset]


def _scenes_consistency_issue(root, eps):
    seen = {}
    for ep in eps:
        seen.setdefault(_resolved_scenes(root, ep), []).append(ep["id"])
    if len(seen) <= 1:
        return ""
    hashes = {" ... ".join(parts): _sha1_file(p) for p, parts in seen.items()}
    if len(set(hashes.values())) <= 1:
        return ""
    return ("各集 scenes.py 不一致：%s。系列画面逻辑必须统一：把共用绘制器放合集根 scenes.py（全系列共用），"
            "或删除单集 scenes.py 统一用内置渲染器" % hashes)


def _render_fingerprint(series, eff_hash, design_sha, scenes_sha, qa_mode, engine):
    fmt = series["format"]
    return _sha({"v": 1, "qaMode": qa_mode, "engine": engine or "pil",
                 "layout": fmt["layout"], "video": fmt["video"], "platform": fmt.get("platform") or "",
                 "eff": eff_hash, "design": design_sha, "scenes": scenes_sha}, 16)


def _infer_qa_mode(by_id):
    """从单集 gates 推断 QA 档位：G11/G12 均 pass => full；两者都存在且未全 pass => quick；
    证据缺失（缺条目）=> unknown（缺失不等于 quick，不能据此复用成片）。"""
    g11, g12 = by_id.get("G11"), by_id.get("G12")
    if not g11 or not g12:
        return "unknown"
    if g11.get("status") == "pass" and g12.get("status") == "pass":
        return "full"
    return "quick"


def _episode_asset_hash(root, ep, anchor_state):
    """素材线 / hybrid 集的输入指纹：footage.json + overlay.json + 锚点指纹。"""
    ft_p = _episode_asset(root, ep, "footage.json")
    ov_p = _episode_asset(root, ep, "overlay.json")
    return _sha({"mode": _episode_mode(ep), "footage": _sha256_file(ft_p),
                 "overlay": _sha256_file(ov_p) if os.path.isfile(ov_p) else "",
                 "anchor": anchor_state.get("anchorHash") or ""}, 16)


def _episode_render_inputs(series, root, ep, eff_hash, design_sha, scenes_sha, anchor_state=None):
    """核对一集成片是否对应当前输入（不看耗时；缺失返回原因）。素材线 / hybrid 走素材线产物核对。"""
    pp = _episode_paths(root, ep)
    if not os.path.isfile(pp["out"]) or os.path.getsize(pp["out"]) <= 0:
        return False, "缺成片", None, ""
    if _episode_mode(ep) in ("footage", "hybrid"):
        qc_f = os.path.join(os.path.dirname(pp["out"]), "QC-REPORT-footage.md")
        if not os.path.isfile(qc_f) or os.path.getsize(qc_f) <= 0:
            return False, "缺单集 QC-REPORT-footage.md", None, ""
        fg, why = _footage_gates_of(root, ep)
        if fg is None:
            return False, why, None, ""
        foot_p = _episode_asset(root, ep, "footage.json")
        edl_p = os.path.join(pp["work"], "edl.json")
        foot = _load_json_tolerant(foot_p) if os.path.isfile(foot_p) else None
        edl = _load_json_tolerant(edl_p) if os.path.isfile(edl_p) else None
        if not isinstance(foot, dict) or not isinstance(edl, dict):
            return False, "缺可读的 footage.json / edl.json", fg, ""
        try:
            import footageqa as FQ  # noqa: PLC0415
            if str(fg.get("fingerprint") or "") != FQ._fingerprint(foot, edl):
                return False, "footage-gates.fingerprint 已变（素材/EDL 改了）", fg, ""
        except Exception:  # noqa: BLE001
            return False, "无法复算 F 门禁指纹", fg, ""
        return True, "", fg, "full"
    if not os.path.isfile(pp["qc"]) or os.path.getsize(pp["qc"]) <= 0:
        return False, "缺单集 QC-REPORT.md", None, ""
    data, why = _gates_of(root, ep)
    if data is None:
        return False, why, None, ""
    got = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
    for k, want in (("script", eff_hash), ("design", design_sha), ("scenes", scenes_sha)):
        if str(got.get(k) or "") != want:
            return False, "gates.inputs.%s 已变" % k, data, ""
    by = {str(it.get("id")): it for it in data.get("items") or [] if isinstance(it, dict)}
    return True, "", data, _infer_qa_mode(by)


def _footage_render_cmds(series, root, ep, pp, qa_mode, a):
    """素材线 / hybrid 单集的出片子命令列表（按序执行，任一失败即该集失败）：
      footage: footage.py --footage <footage.json> --work <work> --out <out> --stage all
      hybrid : 先 footage.py --stage all（出底片 cut/mix/时间轴/字幕/F 门禁），
               再 compose.py --footage <footage.json> --overlay <overlay.json> --work <work> --out <out> --root <ep.dir> --stage all
    找不到 footage.json / overlay.json 直接抛 NeedUser，不会带着缺件去跑子进程。"""
    mode = _episode_mode(ep)
    foot_p = _episode_asset(root, ep, "footage.json")
    if not os.path.isfile(foot_p):
        raise NeedUser("单集 %s 是 %s 模式但找不到 footage.json（应放 episodes/%s/footage.json 或 work/footage.json）"
                       % (ep["id"], mode, ep["id"]))
    cmds = []
    base = [sys.executable, os.path.join(HERE, "footage.py"),
            "--footage", foot_p, "--work", pp["work"], "--out", pp["out"], "--stage", "all"]
    cmds.append(base)
    if mode == "hybrid":
        ov_p = _episode_asset(root, ep, "overlay.json")
        if not os.path.isfile(ov_p):
            raise NeedUser("单集 %s 是 hybrid 模式但找不到 overlay.json（形态 3 必须写 overlay.json；见 references/hybrid-overlay.md）" % ep["id"])
        comp = [sys.executable, os.path.join(HERE, "compose.py"),
                "--footage", foot_p, "--overlay", ov_p, "--work", pp["work"], "--out", pp["out"],
                "--root", pp["dir"], "--stage", "all"]
        if getattr(a, "force", False):
            comp.append("--force")
        cmds.append(comp)
    return cmds


def _render_cmd(series, root, ep, pp, qa_mode, a):
    fmt = series["format"]
    cmd = [sys.executable, os.path.join(HERE, "render.py"),
           "--script", pp["effective"], "--work", pp["work"], "--out", pp["out"],
           "--stage", "all", "--layout", fmt["layout"], "--require-proposal"]
    plat = fmt.get("platform") or ""
    if plat:
        cmd += ["--platform", plat]
    sc = _scenes_path(root, ep)
    if sc:
        cmd += ["--scenes", sc]
    if qa_mode == "quick":
        cmd += ["--qa-quick", "--vmaf", "off"]
    jobs = int(getattr(a, "jobs", 0) or 0)
    if jobs > 0:
        cmd += ["--jobs", str(jobs)]
    for flag, attr in (("--resume", "resume"), ("--strict-gates", "strict_gates"),
                       ("--no-publish", "no_publish"), ("--no-subs", "no_subs"),
                       ("--reset-segments", "reset_segments")):
        if getattr(a, attr, False):
            cmd.append(flag)
    eng = getattr(a, "engine", "") or ""
    if eng:
        cmd += ["--engine", eng]
    return cmd


def _diag_text(e):
    """把 filmcheck/precheck 的诊断条目转成一行：兼容 {path,message} / {msg} / 纯字符串。"""
    if isinstance(e, dict):
        path = str(e.get("path") or "")
        msg = e.get("message") if e.get("message") is not None else e.get("msg")
        msg = "" if msg is None else str(msg)
        return ("%s: %s" % (path, msg)) if path and msg else (msg or path)
    return "" if e is None else str(e)


def _preflight_episode(root, series, ep, pp):
    """返回 (errors, warnings)；调用前已写入有效剧本（draw）。素材线 / hybrid 做素材线预检，不跑 filmcheck/precheck。"""
    errors, warnings = [], []
    if _episode_mode(ep) in ("footage", "hybrid"):
        st = _anchor_state(series, root)
        issues = _episode_asset_issues(series, root, st, ep) if st.get("ok") else ["锚点未就绪"]
        errors.extend(issues[:8])
        return errors, warnings
    plat = series["format"].get("platform") or ""
    sc = _scenes_path(root, ep)
    fc = os.path.join(HERE, "filmcheck.py")
    p = subprocess.run([sys.executable, fc, pp["effective"], "--json"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        d = json.loads((p.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        d = {}
    ok = bool(d.get("ok", p.returncode == 0)) and isinstance(d, dict)
    if not ok:
        errs = [_diag_text(e) for e in (d.get("errors") or [])][:6]
        errors.append("filmcheck 未通过：%s%s" % ("；".join([e for e in errs if e]), "" if any(errs) else _clip((p.stdout or p.stderr or "").strip(), 160)))
    else:
        nw = len(d.get("warnings") or []) if isinstance(d, dict) else 0
        if nw:
            warnings.append("filmcheck 有 %d 条 warning（详见 filmcheck 输出）" % nw)
    pc = os.path.join(HERE, "precheck.py")
    cmd = [sys.executable, pc, pp["effective"], "--design", pp["design"], "--work", pp["work"], "--json"]
    if plat:
        cmd += ["--platform", plat]
    if sc:
        cmd += ["--scenes", sc]
    p2 = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        d2 = json.loads((p2.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        d2 = {}
    ok2 = bool(d2.get("ok", p2.returncode == 0)) and isinstance(d2, dict)
    if not ok2:
        errs = [_diag_text(e) for e in (d2.get("errors") or [])][:6]
        if not errs and d2.get("error"):
            errs = [str(d2["error"])]
        errors.append("precheck 未通过：%s%s" % ("；".join(errs), "" if errs else _clip((p2.stdout or p2.stderr or "").strip(), 160)))
    else:
        nw = len(d2.get("warnings") or []) if isinstance(d2, dict) else 0
        if nw:
            warnings.append("precheck 有 %d 条 warning（Tier 0 允许 warning，但交付前请处理）" % nw)
    return errors, warnings


def cmd_render(a):
    sp, root, series = _load_series(a.series)
    anchor_state = _anchor_state(series, root)
    if not anchor_state["ok"]:
        raise NeedUser("系列锚点尚未就绪：%s。先 propose/confirm 再 plan" % anchor_state.get("reason"))
    qa_mode = "full" if bool(getattr(a, "full", False) or getattr(a, "full_qa", False)) else "quick"
    if qa_mode == "full" and getattr(a, "qa_quick", False):
        raise NeedUser("--full 与 --qa-quick 冲突，只能选一个")
    all_eps = _sorted_episodes(series)
    sel = _select_episodes(series, getattr(a, "episodes", ""))
    if not sel:
        raise NeedUser("没有选中任何集")
    sc_issue = _scenes_consistency_issue(root, all_eps)
    if sc_issue:
        raise NeedUser(sc_issue)
    # 1) 设计 / 提案必须已由 plan 同步；否则要求先 plan（不在 render 里偷偷改设计）
    plan_errs = []
    eff_by = {}
    for ep in sel:
        res = _style_issue_for_episode(series, root, anchor_state, ep)
        if res["issues"]:
            plan_errs.append("单集 %s：%s" % (ep["id"], "；".join(res["issues"][:3])))
    if plan_errs:
        raise NeedUser("以下集的 design / proposal（素材线为 footage.json/overlay.json/锚点参数）未与系列锚点同步（先跑 python series.py plan）：\n  - %s" % "\n  - ".join(plan_errs))
    for ep in sel:
        if _episode_mode(ep) in ("footage", "hybrid"):
            continue   # 素材线 / hybrid 没有 series-film.json；台词在 footage.json / 叠层在 overlay.json
        eff = _effective_script(series, ep, all_eps, _read_film(root, ep))
        eff_by[ep["id"]] = eff
    # 2) 写有效剧本（plan 已写过同样的内容；这里再写一次保证与当前剧本/模板一致）
    for ep in sel:
        if _episode_mode(ep) in ("footage", "hybrid"):
            continue
        pp = _episode_paths(root, ep)
        os.makedirs(pp["work"], exist_ok=True)
        _atomic_write(pp["effective"], _effective_text(eff_by[ep["id"]]))
    # 3) 全量预检（一条不过 -> 一条都不跑）
    preflight = []
    bad = 0
    for ep in sel:
        pp = _episode_paths(root, ep)
        errs, warns = _preflight_episode(root, series, ep, pp)
        if errs:
            bad += 1
        preflight.append({"id": ep["id"], "ok": not errs, "errors": errs, "warnings": warns})
    os.makedirs(os.path.join(root, SERIES_DIR, "logs"), exist_ok=True)
    rep_p = os.path.join(root, SERIES_DIR, RENDER_REPORT_NAME)
    if bad:
        _write_json(rep_p, {"schema": SCHEMA, "phase": "preflight", "at": _now(),
                            "episodes": preflight, "summary": {"total": len(sel), "bad": bad}})
        print("== 合集预检未通过：%d/%d 集有错误，**一条都没跑**（先修复再 render）" % (bad, len(sel)))
        for row in preflight:
            for e in row["errors"]:
                print("   FAIL %s: %s" % (row["id"], e))
        print("   明细：%s" % rep_p)
        return 1
    print("== 合集预检通过（%d 集），开始逐集渲染（单集失败不阻断其余）" % len(sel))
    # 4) 增量复用 + 逐集执行
    state_p = os.path.join(root, SERIES_DIR, STATE_NAME)
    state = _load_json_tolerant(state_p) or {}
    state = state if isinstance(state, dict) else {}
    state.setdefault("schema", SCHEMA)
    state["episodes"] = state.get("episodes") if isinstance(state.get("episodes"), dict) else {}
    results = []
    okn = reused = 0
    for ep in sel:
        eid = ep["id"]
        pp = _episode_paths(root, ep)
        mode = _episode_mode(ep)
        eff_sha = _sha1_file(pp["effective"])
        design_sha = _sha1_file(pp["design"])
        scenes_sha = _sha1_file(_resolved_scenes(root, ep))
        engine = (getattr(a, "engine", "") or "pil")
        asset_hash = _episode_asset_hash(root, ep, anchor_state) if mode in ("footage", "hybrid") else ""
        if mode in ("footage", "hybrid"):
            fp = _sha({"v": 1, "mode": mode, "asset": asset_hash, "qaMode": qa_mode}, 16)
        else:
            fp = _render_fingerprint(series, eff_sha, design_sha, scenes_sha, qa_mode, engine)
        span = state["episodes"].get(eid) if isinstance(state["episodes"].get(eid), dict) else {}
        rec = span.get("render") if isinstance(span.get("render"), dict) else None
        inputs_ok, why, gdata, inferred = _episode_render_inputs(series, root, ep, eff_sha, design_sha, scenes_sha,
                                                                anchor_state=anchor_state)
        fresh = False
        if mode in ("footage", "hybrid"):
            # 素材线 / hybrid：成片与 F 门禁新鲜 + state 记录的素材指纹一致即可复用（无 QA 档之分：--full 不影响素材线）
            fresh = bool(not getattr(a, "force", False) and inputs_ok and rec
                         and rec.get("fingerprint") == fp)
        else:
            # 已交付档（full）对快速档请求也算最新：full 是 quick 的超集。
            # 反之 quick 的成片不能冒充 full：请求 full 时必须重渲/补全量 QA。
            existing_mode = ""
            if not getattr(a, "force", False) and inputs_ok:
                if rec and rec.get("qaMode") in ("quick", "full") and rec.get("engine") == engine:
                    want_fp = _render_fingerprint(series, eff_sha, design_sha, scenes_sha, rec["qaMode"], engine)
                    if rec.get("fingerprint") == want_fp:
                        existing_mode = rec["qaMode"]
                if not existing_mode and engine == "pil" and inferred in ("quick", "full"):
                    existing_mode = inferred
                fresh = existing_mode == "full" or existing_mode == qa_mode
        if fresh:
            reused += 1
            results.append({"id": eid, "title": ep["title"], "status": "reused", "out": _rel(root, pp["out"]),
                            "qaMode": qa_mode, "wall_s": 0.0, "log": "", "mode": mode})
            print("   -- %s  已是最新（输入/门禁一致），复用 %s" % (eid, _rel(root, pp["out"])))
            continue
        if mode in ("footage", "hybrid"):
            cmds = _footage_render_cmds(series, root, ep, pp, qa_mode, a)
        else:
            cmds = [_render_cmd(series, root, ep, pp, qa_mode, a)]
        log_p = os.path.join(root, SERIES_DIR, "logs", "%s-render.log" % eid)
        os.makedirs(os.path.dirname(log_p), exist_ok=True)
        print("\n---- [series] %s 第%d集《%s》（%s QA / %s）----" % (eid, ep["order"], ep["title"], qa_mode, mode))
        t0 = time.time()
        rc = 0
        try:
            with open(log_p, "w", encoding="utf-8", errors="replace") as lf:
                for cmd in cmds:
                    lf.write("$ " + " ".join(cmd) + "\n\n")
                    lf.flush()
                    p = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
                    rc = p.returncode
                    if rc != 0:
                        break
        except OSError as e:
            rc = 1
            with open(log_p, "a", encoding="utf-8", errors="replace") as lf:
                lf.write("\n[series] 启动子进程失败：%s\n" % e)
        wall = round(time.time() - t0, 1)
        tail = []
        try:
            with open(log_p, "r", encoding="utf-8", errors="replace") as lf:
                tail = lf.read().strip().splitlines()[-6:]
        except OSError:
            pass
        ok = rc == 0
        if ok:
            okn += 1
            span = state["episodes"].setdefault(eid, {})
            span["render"] = {"fingerprint": fp, "qaMode": qa_mode,
                             "engine": (mode if mode in ("footage", "hybrid") else engine),
                             "renderedAt": _now(), "out": _rel(root, pp["out"]), "wall_s": wall}
            if mode in ("footage", "hybrid"):
                span["assetHash"] = asset_hash
            _write_json(state_p, state)
        results.append({"id": eid, "title": ep["title"], "status": "rendered" if ok else "failed",
                        "exit": rc, "out": _rel(root, pp["out"]), "qaMode": qa_mode, "mode": mode,
                        "wall_s": wall, "log": _rel(root, log_p), "tail": tail})
        print("   %s 用时 %.1fs -> %s（日志 %s）" % ("OK" if ok else "FAIL", wall, pp["out"], _rel(root, log_p)))
        if not ok:
            for ln in tail:
                print("     | " + ln)
    failed = len(sel) - okn - reused
    report = {"schema": SCHEMA, "phase": "render", "at": _now(), "strict": bool(getattr(a, "strict_gates", False)),
              "qaMode": qa_mode, "preflight": preflight, "results": results,
              "summary": {"total": len(sel), "ok": okn, "reused": reused, "failed": failed}}
    _write_json(rep_p, report)
    print("\n== 合集渲染汇总：%d/%d 成功，%d 复用，%d 失败" % (okn, len(sel), reused, failed))
    print("   台账：%s" % rep_p)
    if failed:
        for r in results:
            if r.get("status") == "failed":
                print("   FAIL %s（日志 %s）" % (r["id"], r.get("log")))
    if getattr(a, "json", False):
        print(json.dumps({"ok": failed == 0, "summary": report["summary"], "report": _rel(root, rep_p)}, ensure_ascii=False))
    return 0 if failed == 0 else 1


# ============================================================================
# 九、系列评审包（干净上下文终检材料；生成包 ≠ 评审完成）
# ============================================================================

def _ffmpeg_bin():
    env = os.environ.get("FILMKIT_FFMPEG") or ""
    if env and os.path.isfile(env):
        return env
    try:
        import exec_locate  # noqa: PLC0415
        p = exec_locate.resolve("ffmpeg")
        if p:
            return p
    except Exception:  # noqa: BLE001
        pass
    try:
        return shutil.which("ffmpeg") or ""
    except Exception:  # noqa: BLE001
        return ""


def _extract_episode_frames(root, series, ep, total, dest_dir):
    """取一集的评审帧：优先复用 work/review/frames 或 work/stills，其次用 ffmpeg 从成片抽 3 帧。"""
    pp = _episode_paths(root, ep)
    picked = []
    for sub in (os.path.join(pp["work"], "review", "frames"),
                os.path.join(pp["work"], "stills")):
        if os.path.isdir(sub):
            for name in sorted(os.listdir(sub)):
                if name.lower().endswith(".png") and not name.startswith("_"):
                    picked.append(os.path.join(sub, name))
        if picked:
            break
    os.makedirs(dest_dir, exist_ok=True)
    out_files = []
    if picked:
        for i, src in enumerate(picked[:4]):
            dst = os.path.join(dest_dir, "%s_%02d_%s" % (ep["id"], i + 1, os.path.basename(src)))
            try:
                shutil.copyfile(src, dst)
                out_files.append(dst)
            except OSError:
                pass
    if out_files:
        return out_files, "reuse"
    ff = _ffmpeg_bin()
    if ff and os.path.isfile(pp["out"]) and total and total > 0.2:
        # 优先按时间轴各场景中段取点（lookrange.plan_range）：固定 12%/50%/88% 会撞上
        # 场景边界/wash 转场空窗（2026-12-28 serif 变体独立评审实测 50% 抽帧全空）。
        # 段中点天然避开段边界与过渡带；拿不到合法 timeline 就回退原来的分位点。
        times = []
        try:
            import lookrange as LR  # noqa: PLC0415
            tl_obj = _load_json_tolerant(pp["timeline"])
            scenes = tl_obj.get("scenes") if isinstance(tl_obj, dict) else None
            if isinstance(scenes, list) and scenes:
                for pt in LR.plan_range(scenes, 0.0, float(total), want=3):
                    times.append(float(pt["abs"]))
        except Exception:  # noqa: BLE001 - timeline 缺失/非法时退回固定分位
            times = []
        if not times:
            times = [max(0.0, min(float(total) - 0.12, float(total) * frac))
                     for frac in (0.12, 0.5, 0.88)]
        for i, t in enumerate(times[:3]):
            dst = os.path.join(dest_dir, "%s_%02d_%05.2fs.png" % (ep["id"], i + 1, t))
            try:
                p = subprocess.run([ff, "-y", "-ss", "%.3f" % t, "-i", pp["out"],
                                    "-frames:v", "1", "-q:v", "2", dst],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
                if p.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0:
                    out_files.append(dst)
            except Exception:  # noqa: BLE001
                pass
    return out_files, "ffmpeg" if out_files else "missing"


def _tile_images(paths, out_path, cols=3, thumb_w=480):
    from PIL import Image  # noqa: PLC0415
    imgs = []
    for p in paths:
        try:
            im = Image.open(p).convert("RGB")
            h = max(1, int(round(im.height * thumb_w / max(1, im.width))))
            imgs.append(im.resize((thumb_w, h)))
        except Exception:  # noqa: BLE001
            pass
    if not imgs:
        return ""
    c = max(1, int(cols))
    rows = (len(imgs) + c - 1) // c
    gap = 10
    cell_h = max(im.height for im in imgs)
    canvas = Image.new("RGB", (c * thumb_w + (c + 1) * gap, rows * cell_h + (rows + 1) * gap), (16, 16, 20))
    for i, im in enumerate(imgs):
        r, k = divmod(i, c)
        canvas.paste(im, (gap + k * (thumb_w + gap), gap + r * (cell_h + gap)))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    canvas.save(out_path)
    return out_path


def _review_checklist():
    return [
        "X1 风格身份一致：各集配色 / 字体 / 母题 / 转场 / 字幕样式是否与系列锚点一致，一眼像同一系列（证据：各集 design.json + 抽帧/联系表）",
        "X2 声音身份一致：声线、语速、配乐风格与参数、音效密度是否统一；响度 / 真峰是否达标（证据：各集 QC-REPORT 的 G5、design.json）",
        "X3 节奏统一：各集时长、镜头密度、字幕阅读速度是否在系列范围，有无赶读或拖沓（证据：S3 指标、timeline、各集 QC）",
        "X4 有变化不过界：版式轮换 / 配乐 seed 带来的差异是否让各集有新鲜感，又没有破坏系列辨识度（证据：各集 design 与抽帧）",
        "X5 开场与收尾识别：统一片头、集尾下集预告（或大结局收束）是否齐全，且预告指向正确的下一集标题（证据：剧集表、work/series-film.json）",
        "X6 内容不重复：跨集无重复台词 / 雷同开场 / 重复标题；集序与下集预告顺序一致（证据：S5 指标、各集 film.json）",
        "X7 单集质量完整：每集 QC 无未解释的 fail；skipped 是否逐条说明；交付档下 VMAF / ASR / 帧级 / 版式 / 字幕都已执行（证据：各集 QC-REPORT + gates.json）",
        "X8 画面亲眼看：每集抽帧 / 联系表是否截断、遮挡、空窗、字幕压字越界、暗底 wipe 闪烁（证据：frames/ 下图片）",
        "X9 发布物料一致：系列封面 / 标题 / 简介 / 分集顺序 / 时长与成片一致（证据：out/publish/series-publish.json 与成片）",
        "X10 可复现与指纹：本包 snapshotHash / anchorHash 与成片、报告一致；重跑命令可复现（证据：series/QC-REPORT.md、series/gates.json）",
    ]


def _clean_review_frames(root, revdir, frames_root):
    """只删除本工具上次生成的评审帧，返回被保留的外来文件列表（相对 root）。

    受控范围：旧 packet.json 的 episodes[].frames / generatedFrames 明确列出的文件；
    旧包没有这些字段时，只删按本工具命名约定 `frames/<epId>/<epId>_NN_*.png` 的生成物。
    用户手工放进 frames/ 的任意文件（含同名但不是本工具记录的）不会被删除。
    """
    preserved = []
    if not os.path.isdir(frames_root):
        return preserved
    old_pk = _load_json_tolerant(os.path.join(revdir, "packet.json"))
    owned = set()
    if isinstance(old_pk, dict):
        for rec in (old_pk.get("generatedFrames") or []):
            if isinstance(rec, str):
                owned.add(os.path.normcase(os.path.abspath(os.path.join(root, rec))))
        for ep in (old_pk.get("episodes") or []):
            if isinstance(ep, dict):
                for rel in (ep.get("frames") or []):
                    if isinstance(rel, str):
                        owned.add(os.path.normcase(os.path.abspath(os.path.join(root, rel))))
    # 本工具生成帧的命名约定（_extract_episode_frames 写入）：<epId>_<NN>_<src或秒数>.png
    # 只删除落在 frames/<epId>/ 目录下且文件名以 `<epId>_NN_` 开头的 png（以及旧 packet 明确记录的帧）；
    # 其余任何文件——包括用户自命名/自放置的——一律保留。
    gen_re = re.compile(r"^([a-z0-9][a-z0-9._-]*)_\d{2}_.*\.png$", re.I)
    for dirpath, _dirs, files in os.walk(frames_root):
        for fn in files:
            full = os.path.abspath(os.path.join(dirpath, fn))
            rel = _rel(root, full)
            nk = os.path.normcase(full)
            try:
                inside = os.path.commonpath([os.path.abspath(frames_root), full]) == os.path.abspath(frames_root)
            except ValueError:
                inside = False
            m = gen_re.match(fn)
            parent = os.path.basename(os.path.dirname(full))
            by_pattern = bool(m and m.group(1).lower() == parent.lower())
            if inside and (nk in owned or by_pattern):
                try:
                    os.remove(full)
                except OSError:
                    pass
            else:
                preserved.append(rel)
    # 向上清理空目录（不删 frames_root 本身）
    for dirpath, _dirs, _files in os.walk(frames_root, topdown=False):
        if os.path.abspath(dirpath) == os.path.abspath(frames_root):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass
    return sorted(preserved)


def _build_review_packet(root, series, payload):
    """生成 series/review/{PACKET.md,packet.json,frames/,_sheet.png}；不代评审。"""
    revdir = os.path.join(root, SERIES_DIR, "review")
    frames_root = os.path.join(revdir, "frames")
    os.makedirs(revdir, exist_ok=True)
    # 只清理本工具上次生成的评审帧；用户自行放入 frames/ 的文件一律保留（见 _clean_review_frames）。
    preserved = _clean_review_frames(root, revdir, frames_root)
    os.makedirs(frames_root, exist_ok=True)
    eps = _sorted_episodes(series)
    ep_info, all_frames, missing = [], [], []
    for ep in eps:
        pp = _episode_paths(root, ep)
        tl = _load_json_tolerant(pp["timeline"])
        total = float(tl.get("total") or 0.0) if isinstance(tl, dict) else 0.0
        fdir = os.path.join(frames_root, ep["id"])
        frames, source = _extract_episode_frames(root, series, ep, total, fdir)
        if not frames:
            missing.append(ep["id"])
        rel_frames = [_rel(root, p) for p in frames]
        all_frames.extend(frames)
        ep_info.append({"id": ep["id"], "order": ep["order"], "title": ep["title"],
                        "out": _rel(root, pp["out"]), "outExists": os.path.isfile(pp["out"]),
                        "qc": _rel(root, pp["qc"]), "qcExists": os.path.isfile(pp["qc"]),
                        "duration": round(total, 2) if total else None,
                        "frames": rel_frames, "frameSource": source})
    sheet = ""
    if all_frames:
        try:
            sheet = _tile_images(all_frames, os.path.join(revdir, "_sheet.png"), cols=3)
            sheet = _rel(root, sheet) if sheet else ""
        except Exception:  # noqa: BLE001
            sheet = ""
    conclusion = _conclusion(payload, series)
    counts = payload.get("counts") or {}
    gates_rows = []
    for it in payload.get("items") or []:
        gates_rows.append({"id": it["id"], "status": it["status"], "detail": it.get("detail") or ""})
    packet = {
        "schema": SCHEMA, "kind": "series-review", "generatedAt": _now(),
        "series": {"id": series["id"], "title": series["title"], "level": series["level"],
                   "format": series["format"]},
        "anchorHash": payload.get("anchorHash"), "snapshotHash": payload.get("snapshotHash"),
        "strict": bool(payload.get("strict")), "fullQa": bool(payload.get("fullQa")),
        "gates": {"counts": counts, "conclusion": conclusion, "items": gates_rows},
        "episodes": ep_info, "sheet": sheet, "checklist": _review_checklist(),
        "reviewRule": "生成包 ≠ 评审完成；须由未参与制作的干净上下文评审者逐条给 ✓/✗/无法验证 并附证据，写入 series/review/REVIEW.md；回执须绑定当前 snapshotHash/anchorHash，旧回执会被判 stale",
        "framesMissing": missing,
        "generatedFrames": [_rel(root, p) for p in all_frames],
        "preservedFrames": preserved,
    }
    _write_json(os.path.join(revdir, "packet.json"), packet)
    L = []
    L.append("# 合集独立终检评审包 — 《%s》" % series["title"])
    L.append("")
    L.append("> 本包只准备材料，**不代替评审**。评审者应是未参与本合集制作的干净上下文；"
             "只读这个目录与其中引用的证据，不看制作过程与辩解。")
    L.append("> 缺证据的项写「无法验证」，不许猜；禁止只写整体感觉不错。逐条 ✗ / 无法验证 都要给证据（集 id + 帧文件名 / 报告行 / 实测数值）。")
    L.append("")
    L.append("## 一、这一版是什么")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append("| 合集 | 《%s》（`%s`） |" % (series["title"], series["id"]))
    L.append("| 档位 / 规格 | %s · %dx%d@%d · %s · 平台 %s |" % (series["level"], series["format"]["video"]["width"], series["format"]["video"]["height"], series["format"]["video"]["fps"], series["format"]["layout"], series["format"].get("platform") or "未指定"))
    L.append("| 锚点指纹 | `%s` |" % (payload.get("anchorHash") or "-"))
    L.append("| 内容快照 | `%s` |" % (payload.get("snapshotHash") or "-"))
    L.append("| 系列门禁 | pass %d · fail %d · skipped %d（严格档=%s / 全量QA=%s） |"
             % (counts.get("pass", 0), counts.get("fail", 0), counts.get("skipped", 0),
                "是" if payload.get("strict") else "否", "是" if payload.get("fullQa") else "否"))
    L.append("| 机器结论（待你复核，不当作已通过） | %s |" % conclusion)
    L.append("| 抽帧缺失 | %s |" % ("、".join(missing) if missing else "无"))
    L.append("")
    L.append("## 二、逐集证据")
    L.append("")
    L.append("| 集 | 标题 | 时长 | 成片 | 单集 QC | 评审帧 |")
    L.append("|---|---|---|---|---|---|")
    for e in ep_info:
        L.append("| `%s` | %s | %s | %s | %s | %d 张（%s） |"
                 % (e["id"], str(e["title"]).replace("|", "\\|"), ("%.1fs" % e["duration"]) if e.get("duration") else "—",
                    e["out"] if e["outExists"] else "缺失", e["qc"] if e["qcExists"] else "缺失",
                    len(e["frames"]), e["frameSource"]))
    L.append("")
    if sheet:
        L.append("总联系表：`%s`（全部抽帧缩略图）" % sheet)
        L.append("")
    for e in ep_info:
        if e["frames"]:
            L.append("- `%s` 评审帧：%s" % (e["id"], "、".join("`%s`" % f for f in e["frames"])))
    L.append("")
    L.append("## 三、系列门禁摘要（机器判定，供交叉核对）")
    L.append("")
    L.append("| 门禁 | 状态 | 说明 |")
    L.append("|---|---|---|")
    for r in gates_rows:
        L.append("| `%s` | **%s** | %s |" % (r["id"], r["status"], str(r["detail"]).replace("|", "\\|")))
    L.append("")
    L.append("完整指标与逐条明细：`series/QC-REPORT.md`；机器可读：`series/gates.json`。")
    L.append("")
    L.append("## 四、审查清单（逐条给结论；缺证据写「无法验证」）")
    L.append("")
    L.append("> 规则：每条必须写 ✓ / ✗ / 无法验证；✗ 与「无法验证」都要给帧文件名/报告行/实测值做证据。")
    L.append("")
    for item in _review_checklist():
        L.append("- [ ] %s" % item)
    L.append("")
    L.append("### 每集画面亲眼看（逐集）")
    L.append("")
    for e in ep_info:
        L.append("- [ ] `%s`：抽帧 / 联系表有无截断、遮挡、空窗、字幕压字越界、单帧闪烁（证据：%s）"
                 % (e["id"], ("、".join(e["frames"]) if e["frames"] else "无抽帧→无法验证")))
    L.append("")
    L.append("## 五、回执格式（写入 `series/review/REVIEW.md`）")
    L.append("")
    L.append("```markdown")
    L.append("# 系列终检回执 — %s" % series["title"])
    L.append("- 评审者 / 上下文：<name or clean-context>；日期：YYYY-MM-DD")
    L.append("- 被审快照：%s；锚点：%s" % (payload.get("snapshotHash"), payload.get("anchorHash")))
    L.append("## 逐条结论")
    L.append("- X1 结论：✓/✗/无法验证 — 证据：...")
    L.append("...（X2–X10 与逐集画面项全部写全）")
    L.append("## 阻断问题")
    L.append("- 无 / 列出问题与证据")
    L.append("## 结论")
    L.append("- [ ] 通过交付 / [ ] 需修订后再审（原因：...）")
    L.append("```")
    L.append("")
    L.append("> 评审完成前，不得宣称系列已通过独立终检；`verify` 的门禁通过只代表机器检查通过。")
    L.append("")
    if preserved:
        L.append("")
        L.append("> 保留了用户自行放入 `series/review/frames/` 的 %d 个文件（本工具未删除/未纳入机读证据）：%s" % (len(preserved), "、".join("`%s`" % p for p in preserved[:8])))
        L.append("")
    _atomic_write(os.path.join(revdir, "PACKET.md"), "\n".join(L))
    tpl = _review_template_text(series, payload)
    tpath = os.path.join(revdir, "REVIEW.template.md")
    _atomic_write(tpath, tpl)
    packet["receiptTemplate"] = _rel(root, tpath)
    _write_json(os.path.join(revdir, "packet.json"), packet)
    return {"ok": True, "packet": _rel(root, os.path.join(revdir, "PACKET.md")),
            "packetJson": _rel(root, os.path.join(revdir, "packet.json")),
            "receiptTemplate": _rel(root, tpath),
            "sheet": sheet, "frames": len(all_frames), "framesMissing": missing,
            "preservedFrames": preserved, "at": _now()}


def _review_template_text(series, payload):
    """生成可填写的 REVIEW.template.md（不代替评审；不得由制作方代填/伪造）。"""
    L = [
        "# 系列终检回执 — %s" % series["title"],
        "",
        "- 评审者 / 上下文：<name or clean-context>",
        "- 日期：<YYYY-MM-DD>",
        "- 被审快照：%s" % (payload.get("snapshotHash") or ""),
        "- 锚点：%s" % (payload.get("anchorHash") or ""),
        "",
        "## 逐条结论",
        "",
    ]
    for item in _review_checklist():
        code = item.split(" ", 1)[0]
        L.append("- [ ] %s 结论：<✓/✗/无法验证> — 证据：<集 id + 帧文件名或报告行>" % code)
    L += ["", "## 逐集画面亲眼看", ""]
    for ep in _sorted_episodes(series):
        L.append("- [ ] %s 结论：<✓/✗/无法验证> — 证据：<帧文件名或报告行>" % ep["id"])
    L += [
        "",
        "## 阻断问题",
        "",
        "- <无 / 列出问题与证据>",
        "",
        "## 总结论",
        "",
        "- 结论：<通过交付 | 需修订后再审（原因：...）>",
        "",
        "> 填完后另存为 series/review/REVIEW.md（把方括号尖括号包住的占位内容全部替换成真实结论与证据），再跑 python series.py next。",
        "",
    ]
    return "\n".join(L)


_RECEIPT_SNAP_RE = re.compile(r"被审快照\s*[:：]\s*`?([0-9a-fA-F]{8,64})`?")
_RECEIPT_ANCHOR_RE = re.compile(r"(?m)^.*锚点\s*[:：]\s*`?([0-9a-fA-F]{8,64})`?")
_RECEIPT_PLACEHOLDER_RE = re.compile(r"<[^>\n]+>")


def _review_receipt_state(series, root, current_snapshot=None, current_anchor=None):
    """校验 series/review/REVIEW.md 是否与当前快照/锚点绑定并逐条给出结论。只读。

    status ∈ missing / unbound / stale / incomplete / complete。
    校验顺序：缺文件 -> 缺哈希（模板未填）-> 哈希不匹配（旧回执，stale）-> 占位符/缺清单结论 -> complete。
    """
    rvdir = os.path.join(root, SERIES_DIR, "review")
    rpath = os.path.join(rvdir, "REVIEW.md")
    exp_snap = current_snapshot or _snapshot_hash(series, root)
    ast = _anchor_state(series, root)
    exp_anchor = current_anchor or (ast.get("anchorHash") or "")
    out = {"status": "missing", "path": _rel(root, rpath), "exists": os.path.isfile(rpath),
           "snapshotHash": "", "anchorHash": "", "items": [], "expectedSnapshot": exp_snap,
           "expectedAnchor": exp_anchor, "reason": ""}
    if not os.path.isfile(rpath):
        out["reason"] = "还没有独立终检回执 series/review/REVIEW.md（先跑 python series.py receipt 生成模板）"
        return out
    try:
        with open(rpath, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as e:
        out["status"] = "unbound"
        out["reason"] = "REVIEW.md 读不出来：%s" % e
        return out
    ms = _RECEIPT_SNAP_RE.search(text)
    ma = _RECEIPT_ANCHOR_RE.search(text)
    snap = ms.group(1).lower() if ms else ""
    anchor = ma.group(1).lower() if ma else ""
    out["snapshotHash"], out["anchorHash"] = snap, anchor
    # 模板占位符未删 -> 视为尚未完成绑定（unbound）；优先于哈希/清单判断。
    if _RECEIPT_PLACEHOLDER_RE.search(text):
        out["status"] = "unbound"
        out["reason"] = "回执里仍有未填写的 <...> 占位符（请从 REVIEW.template.md 填写后另存为 REVIEW.md）"
        return out
    if not snap or not anchor:
        out["status"] = "unbound"
        out["reason"] = "回执没有写明被审快照与锚点（未从 PACKET/template 填入当前 16 位哈希）"
        return out
    if snap != str(exp_snap).lower() or (exp_anchor and anchor != str(exp_anchor).lower()):
        out["status"] = "stale"
        out["reason"] = ("回执绑定的快照/锚点与当前不一致（回执 %s/%s，当前 %s/%s）：旧回执不算数，需按当前 PACKET 重新评审"
                         % (snap, anchor, exp_snap, exp_anchor))
        return out
    items, bad = [], []
    for n in range(1, 11):
        code = "X%d" % n
        line = next((ln.strip() for ln in text.splitlines() if re.search(r"(?:^|[^A-Za-z0-9])%s(?:[^0-9]|$)" % code, ln)), "")
        if not line:
            bad.append("缺 %s 结论行" % code)
            items.append({"id": code, "verdict": "", "evidence": ""})
            continue
        verdict = ""
        if re.search(r"<[^>]*✓|✓/✗", line):
            verdict = ""
        elif "无法验证" in line:
            verdict = "无法验证"
        elif "✗" in line or re.search(r"\bFAIL\b", line):
            verdict = "✗"
        elif "✓" in line or re.search(r"\bPASS\b", line):
            verdict = "✓"
        ev = ""
        if "证据" in line:
            ev = line.split("证据", 1)[1].lstrip("：: ")
        if not verdict:
            bad.append("%s 未给出 ✓/✗/无法验证" % code)
        elif verdict in ("✗", "无法验证") and (not ev or ev.startswith("<") or ev.startswith("...")):
            bad.append("%s 为 %s 但没写证据" % (code, verdict))
        items.append({"id": code, "verdict": verdict, "evidence": _clip(ev, 120)})
    out["items"] = items
    if bad:
        out["status"] = "incomplete"
        out["reason"] = "回执未按清单逐条给结论/证据：%s" % "；".join(bad[:5])
        return out
    concl_lines = [ln for ln in text.splitlines() if ("通过交付" in ln or "需修订" in ln)]
    verdict_line = concl_lines[-1] if concl_lines else ""
    if (not verdict_line) or ("需修订" in verdict_line and "通过交付" not in verdict_line):
        out["status"] = "incomplete"
        out["reason"] = "总结论缺失或为需修订（必须由评审者明确写「结论：通过交付」）"
        return out
    if "通过交付" not in verdict_line:
        out["status"] = "incomplete"
        out["reason"] = "总结论未明确写「通过交付」"
        return out
    out["status"] = "complete"
    out["reason"] = "回执已回收且与当前快照/锚点一致"
    return out


def cmd_receipt(a):
    sp, root, series = _load_series(a.series)
    ast = _anchor_state(series, root)
    if not ast["ok"]:
        raise NeedUser("系列锚点尚未就绪：%s" % ast.get("reason"))
    rvdir = os.path.join(root, SERIES_DIR, "review")
    os.makedirs(rvdir, exist_ok=True)
    gates = _load_json_tolerant(os.path.join(root, SERIES_DIR, GATES_NAME)) or {}
    snap = str(gates.get("snapshotHash") or _snapshot_hash(series, root))
    payload = {"snapshotHash": snap, "anchorHash": ast["anchorHash"]}
    tpl = _review_template_text(series, payload)
    tpath = os.path.join(rvdir, "REVIEW.template.md")
    _atomic_write(tpath, tpl)
    st = _review_receipt_state(series, root, snap, ast["anchorHash"])
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "template": _rel(root, tpath),
                          "receipt": _rel(root, os.path.join(rvdir, "REVIEW.md")),
                          "snapshotHash": snap, "anchorHash": ast["anchorHash"],
                          "status": st["status"], "reason": st["reason"]}, ensure_ascii=False))
        return 0
    print("== 独立终检回执模板：%s" % tpath)
    print("   被审快照：%s · 锚点：%s" % (snap, ast["anchorHash"]))
    print("   当前回执状态：%s（%s）" % (st["status"], st["reason"]))
    print("   请由未参与制作的干净上下文评审者按 PACKET.md 逐条填写并另存为 series/review/REVIEW.md；制作方不得代评")
    print("   完成后：python series.py next")
    return 0

# ============================================================================
# 十、verify / status / next / report / publish
# ============================================================================

def cmd_verify(a):
    sp, root, series = _load_series(a.series)
    anchor_state = _anchor_state(series, root)
    if not anchor_state["ok"]:
        raise NeedUser("系列锚点尚未就绪：%s\n  先 python series.py propose 再 confirm，再 plan / render" % anchor_state.get("reason"))
    strict = bool(getattr(a, "strict", False) or getattr(a, "strict_gates", False))
    full_qa = bool(getattr(a, "full_qa", False))
    payload = evaluate_series(series, root, anchor_state, strict=strict, full_qa=full_qa)
    do_review = bool(getattr(a, "review", False)) or (full_qa and not getattr(a, "no_review", False))
    if do_review:
        try:
            payload["review"] = _build_review_packet(root, series, payload)
        except Exception as e:  # noqa: BLE001
            payload["review"] = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    counts = payload["counts"]
    rv_failed = bool(do_review) and not bool((payload.get("review") or {}).get("ok"))
    passed = (counts.get("fail", 0) == 0 and not (strict and counts.get("skipped", 0) > 0)
              and not (rv_failed and (strict or full_qa)))
    payload["reviewFailed"] = rv_failed
    payload["passed"] = passed
    payload["reviewReceipt"] = _review_receipt_state(series, root, payload.get("snapshotHash"), payload.get("anchorHash"))
    payload["conclusion"] = _conclusion(payload, series)
    # 落盘：gates.json（去掉内部索引）、QC-REPORT.md、state.verify
    gout = dict(payload)
    gout.pop("byId", None)
    _write_json(os.path.join(root, SERIES_DIR, GATES_NAME), gout)
    _atomic_write(os.path.join(root, SERIES_DIR, REPORT_NAME), _render_report_md(series, payload))
    state_p = os.path.join(root, SERIES_DIR, STATE_NAME)
    state = _load_json_tolerant(state_p) or {}
    state = state if isinstance(state, dict) else {}
    state.setdefault("schema", SCHEMA)
    state["verify"] = {"at": payload["at"], "snapshotHash": payload["snapshotHash"],
                       "anchorHash": payload["anchorHash"], "strict": strict, "fullQa": full_qa,
                       "counts": counts, "conclusion": payload["conclusion"],
                       "passed": passed, "review": payload.get("review") or {}}
    _write_json(state_p, state)
    if getattr(a, "json", False):
        print(json.dumps({"ok": passed, "passed": passed, "conclusion": payload["conclusion"],
                          "counts": counts, "strict": strict, "fullQa": full_qa,
                          "gates": [{"id": it["id"], "status": it["status"], "detail": it.get("detail") or ""}
                                     for it in payload["items"]],
                          "snapshotHash": payload["snapshotHash"], "anchorHash": payload["anchorHash"],
                          "report": _rel(root, os.path.join(root, SERIES_DIR, REPORT_NAME)),
                          "gatesPath": _rel(root, os.path.join(root, SERIES_DIR, GATES_NAME)),
                          "review": payload.get("review") or None}, ensure_ascii=False))
        return 0 if passed else 1
    print("== 合集验收《%s》 锚点 %s  快照 %s" % (series["title"], payload["anchorHash"], payload["snapshotHash"]))
    for it in payload["items"]:
        print("   %s  %-8s  %s" % (it["id"], it["status"], _clip(it.get("detail") or "", 100)))
    print("   门禁合计：pass %d · fail %d · skipped %d%s%s"
          % (counts.get("pass", 0), counts.get("fail", 0), counts.get("skipped", 0),
             " · 严格档" if strict else "", " · 全量 QA" if full_qa else ""))
    print("   结论：" + payload["conclusion"])
    print("   报告：%s" % os.path.join(root, SERIES_DIR, REPORT_NAME))
    rv = payload.get("review") if isinstance(payload.get("review"), dict) else None
    if rv is not None:
        if rv.get("ok"):
            print("   系列评审包：%s（抽帧 %d 张%s）"
                  % (os.path.join(root, rv.get("packet") or ""), int(rv.get("frames") or 0),
                     "；缺抽帧：%s" % "、".join(rv.get("framesMissing") or []) if rv.get("framesMissing") else ""))
        else:
            print("   [WARN] 系列评审包生成失败：%s" % rv.get("error"))
    if do_review:
        rcpt = payload.get("reviewReceipt") or {}
        print("   终检回执：%s（%s）" % (rcpt.get("status") or "?", rcpt.get("reason") or ""))
    return 0 if passed else 1


def _episode_state(series, root, anchor_state, ep):
    all_eps = _sorted_episodes(series)
    pp = _episode_paths(root, ep)
    mode = _episode_mode(ep)
    is_asset = mode in ("footage", "hybrid")
    foot_p = _episode_asset(root, ep, "footage.json") if is_asset else ""
    script_exists = os.path.isfile(pp["script"]) or (isinstance(foot_p, str) and os.path.isfile(foot_p))
    es = {"id": ep["id"], "order": ep["order"], "title": ep["title"], "mode": mode,
          "script": _rel(root, pp["script"] if not is_asset else foot_p), "out": _rel(root, pp["out"]),
          "scriptExists": script_exists,
          "todo": _episode_todo(root, ep) if script_exists else False,
          "outExists": os.path.isfile(pp["out"]) and os.path.getsize(pp["out"]) > 0,
          "styleOk": None, "styleIssues": [], "overrides": [],
          "effectiveOk": False, "effectiveError": "", "renderState": "unknown",
          "renderWhy": "", "qaMode": "", "gatesCounts": None}
    if not anchor_state["ok"]:
        return es
    res = _style_issue_for_episode(series, root, anchor_state, ep)
    es["styleOk"] = not res["issues"]
    es["styleIssues"] = res["issues"]
    es["overrides"] = res["paths"]
    if is_asset:
        # 素材线 / hybrid：没有 design / series-film / proposal；有效剧本 = footage.json（+ overlay.json）
        es["effectiveOk"] = True
        es["effectiveHash"] = _episode_asset_hash(root, ep, anchor_state)
        es["assetOk"] = not res["issues"]
        if not es["styleOk"]:
            es["renderState"] = "blocked"
            return es
        fg, why_g = _footage_gates_of(root, ep)
        ok, why, gdata, qa_mode = _episode_render_inputs(series, root, ep, "", "", "", anchor_state=anchor_state)
        if ok:
            es["renderState"] = "fresh"
            es["qaMode"] = "full"
            es["gatesCounts"] = _gates_counts(fg.get("gates") if isinstance(fg, dict) else None)
        else:
            es["renderState"] = "stale" if (es["outExists"] or gdata is not None) else "missing"
            es["renderWhy"] = why
        return es
    eff = None
    if es["scriptExists"]:
        try:
            raw = _read_film(root, ep)
            eff = _effective_script(series, ep, all_eps, raw)
        except NeedUser as e:
            es["effectiveError"] = str(e)
    else:
        es["effectiveError"] = "剧本不存在"
    eff_hash = _effective_hash(eff) if eff is not None else ""
    es["effectiveHash"] = eff_hash
    disk_sha = _sha1_file(pp["effective"])
    es["effectiveOk"] = bool(eff is not None and disk_sha == eff_hash)
    if eff is None or not es["styleOk"]:
        es["renderState"] = "blocked"
        return es
    eff_sha = _sha1_file(pp["effective"])
    design_sha = _sha1_file(pp["design"])
    scenes_sha = _sha1_file(_resolved_scenes(root, ep))
    ok, why, gdata, qa_mode = _episode_render_inputs(series, root, ep, eff_sha, design_sha, scenes_sha,
                                                    anchor_state=anchor_state)
    if ok:
        es["renderState"] = "fresh"
        es["qaMode"] = qa_mode
        es["gatesCounts"] = _gates_counts(gdata.get("items"))
    else:
        es["renderState"] = "stale" if (es["outExists"] or gdata is not None) else "missing"
        es["renderWhy"] = why
    return es


def _publish_dir(root):
    return os.path.join(root, "out", "publish")


def _publish_state(root, series):
    d = _publish_dir(root)
    p = os.path.join(d, "series-publish.json")
    if not os.path.isfile(p):
        return {"status": "missing", "reason": "系列发布物料还没生成（out/publish/series-publish.json 不存在）"}
    data = _load_json_tolerant(p)
    if not isinstance(data, dict):
        return {"status": "missing", "reason": "out/publish/series-publish.json 读不出来（坏 JSON）"}
    ver = data.get("verification") if isinstance(data.get("verification"), dict) else {}
    cur = _snapshot_hash(series, root)
    if str(ver.get("snapshotHash") or "") != cur:
        return {"status": "stale", "reason": "发布物料与当前合集内容不一致（快照 %s != %s；重跑 python series.py publish）" % (ver.get("snapshotHash"), cur)}
    files = data.get("files") if isinstance(data.get("files"), list) else []
    miss = [f for f in files if not os.path.isfile(os.path.join(root, str(f)))]
    if miss:
        return {"status": "stale", "reason": "发布物料缺文件：%s（重跑 publish）" % "、".join(miss[:4])}
    # 带校验清单（多平台/系列矩阵发布）时，清单也必须完整对得上：文件被改/成片变化即过期
    if os.path.isfile(os.path.join(d, "series-publish-manifest.json")):
        mv = verify_series_manifest(root, series)
        if mv.get("state") != "verified":
            return {"status": "stale", "reason": mv.get("reason") or "系列发布校验清单不一致", "manifest": mv}
    return {"status": "verified", "dir": _rel(root, d), "data": data}


def _next_info(series, root):
    state_p = os.path.join(root, SERIES_DIR, STATE_NAME)
    state = _load_json_tolerant(state_p) or {}
    if not isinstance(state, dict):
        state = {}
    pst = _proposal_state(root)
    ast = _anchor_state(series, root)
    episodes = [_episode_state(series, root, ast, ep) for ep in _sorted_episodes(series)]
    if pst["status"] == "draft" and pst.get("candidates"):
        cid = pst["candidates"][0].get("id") or "A"
        cmds = " / ".join(str(c.get("id")) for c in pst["candidates"][:6])
        return {"step": "confirm", "why": "系列提案 rev%s 已出候选（%s），尚未确认风格锚点" % (pst.get("rev"), cmds),
                "cmd": "python series.py confirm --candidate %s" % cid,
                "detail": "先看 series/proposals/rev%s/_compare.png（多集并排）；换候选改 --candidate" % pst.get("rev"),
                "episodes": episodes}
    if pst["status"] == "broken":
        return {"step": "propose", "why": "series/proposal.json 损坏（%s）" % pst.get("reason"),
                "cmd": "python series.py propose --brief \"%s\"" % _clip(series.get("brief") or series["title"], 60),
                "detail": "重新出一版候选（旧 rev 目录仍保留）", "episodes": episodes}
    if not ast["ok"]:
        if ast["status"] == "absent" and pst["status"] != "confirmed":
            return {"step": "propose", "why": "合集还没有确认风格锚点",
                    "cmd": "python series.py propose --brief \"%s\"" % _clip(series.get("brief") or series["title"], 60),
                    "detail": "一次确认锚点后，所有集按同一锚点派生；先看多集并排候选图再 confirm", "episodes": episodes}
        return {"step": "propose", "why": "系列锚点不可用/已过期：%s" % ast.get("reason"),
                "cmd": "python series.py propose --brief \"%s\"" % _clip(series.get("brief") or series["title"], 60),
                "detail": "level/format 或 series/style.json 变更后需重新提案确认，再用 plan 重新派生", "episodes": episodes}
    missing_scripts = [e["id"] for e in episodes if not e["scriptExists"]]
    if missing_scripts:
        return {"step": "script", "why": "单集剧本缺失：%s" % "、".join(missing_scripts),
                "cmd": "python series.py next", "detail": "先为缺失集创建 film.json（可用 python make.py new --script <路径>），放回后重跑该命令",
                "episodes": episodes}
    todo = [e["id"] for e in episodes if e["todo"]]
    if todo:
        return {"step": "script", "why": "单集剧本仍是 TODO 占位：%s" % "、".join(todo),
                "cmd": "python series.py next",
                "detail": "编辑 episodes/<id>/film.json，把 text/sub/big 换成真实内容（只写台词与画面数据；不要写 voice/music/sfx/design 等锚点字段），保存后重跑该命令",
                "episodes": episodes}
    plan_ids = [e["id"] for e in episodes if not e["styleOk"] or not e["effectiveOk"]]
    if plan_ids:
        return {"step": "plan", "why": "design / 有效剧本尚未与锚点同步：%s" % "、".join(plan_ids),
                "cmd": "python series.py plan",
                "detail": "plan 会校验 override 并派生每集 design.json、work/series-film.json、work/proposal.json",
                "episodes": episodes}
    stale = [e["id"] for e in episodes if e["renderState"] != "fresh"]
    if stale:
        cmd = "python series.py render" + ((" --episodes " + ",".join(stale)) if len(stale) < len(episodes) else "")
        whys = []
        for e in episodes:
            if e["renderState"] != "fresh":
                whys.append("%s（%s）" % (e["id"], e.get("renderWhy") or ("尚未出片" if e["renderState"] == "missing" else "需重渲")))
        return {"step": "render", "why": "这些集还没出片或成片对应旧输入：%s" % "；".join(whys[:4]),
                "cmd": cmd, "detail": "默认快速档；交付前用 --full 或随后 verify --strict --full-qa。--resume 可断点续渲",
                "episodes": episodes}
    snap = _snapshot_hash(series, root)
    verify = state.get("verify") if isinstance(state.get("verify"), dict) else {}
    if not verify or str(verify.get("snapshotHash") or "") != snap:
        why = "还没对当前内容跑合集验收" if not verify else "上次验收对应旧快照（%s != %s）" % (verify.get("snapshotHash"), snap)
        return {"step": "verify", "why": why, "cmd": "python series.py verify --strict --full-qa --review",
                "detail": "交付档：严格档（skipped 算失败）+ 全量 QA（G11 VMAF / G12 ASR 必须 pass）+ 系列评审包",
                "episodes": episodes}
    counts = verify.get("counts") if isinstance(verify.get("counts"), dict) else {}
    if counts.get("fail", 0) > 0:
        fails = [it["id"] for it in ((_load_json_tolerant(os.path.join(root, SERIES_DIR, GATES_NAME)) or {}).get("items") or []) if isinstance(it, dict) and it.get("status") == "fail"]
        return {"step": "fix", "why": "上次合集验收未通过：%s fail（%s）" % (counts.get("fail"), "、".join(fails)),
                "cmd": "python series.py report",
                "detail": "按 series/QC-REPORT.md 第三、四节修复后重跑 python series.py verify --strict --full-qa --review",
                "episodes": episodes}
    rv = verify.get("review") if isinstance(verify.get("review"), dict) else {}
    rv_ok = bool(rv.get("ok")) and bool(rv.get("packet")) and os.path.isfile(os.path.join(root, rv.get("packet") or ""))
    if not verify.get("strict") or not verify.get("fullQa") or not verify.get("passed") or not rv_ok:
        return {"step": "verify", "why": "当前验收不是交付档（严格档 + 全量 QA + 评审包）或尚未通过",
                "cmd": "python series.py verify --strict --full-qa --review",
                "detail": "迭代期快速档可以过；交付前必须补这一条。评审包生成后还需干净上下文评审者按 PACKET.md 逐条给结论",
                "episodes": episodes}
    pub = _publish_state(root, series)
    if pub["status"] != "verified":
        return {"step": "publish", "why": "系列发布物料未就绪/已过期：%s" % pub.get("reason"),
                "cmd": "python series.py publish",
                "detail": "生成系列封面、简介、分集索引、播放顺序与发布 JSON（带快照校验）", "episodes": episodes}
    rcpt = _review_receipt_state(series, root, snap, verify.get("anchorHash") or None)
    if rcpt["status"] != "complete":
        hint = {
            "missing": "生成并填写 series/review/REVIEW.md",
            "unbound": "把 PACKET/template 里的当前快照与锚点填入 REVIEW.md，并逐条写结论",
            "stale": "旧回执绑定的是旧快照/锚点：按当前 PACKET 重新评审，勿沿用旧回执",
            "incomplete": "补全 X1–X10 结论/证据与「结论：通过交付」，删除所有 <...> 占位符",
        }.get(rcpt["status"], "补全独立终检回执")
        return {"step": "review", "why": "独立终检回执未就绪（%s）：%s" % (rcpt["status"], rcpt.get("reason")),
                "cmd": "python series.py receipt",
                "detail": "%s；必须由未参与制作的干净上下文评审者按 series/review/PACKET.md 逐条给 ✓/✗/无法验证 并附证据后另存为 series/review/REVIEW.md（制作方不得代评/伪造）" % hint,
                "episodes": episodes, "reviewReceipt": rcpt}
    return {"step": "done", "why": "合集已出片、通过严格全量验收、生成发布物料，且独立终检回执已回收并与当前快照/锚点一致",
            "cmd": "python series.py report", "detail": "交付摘要见 series/QC-REPORT.md；回执绑定校验见 series/review/REVIEW.md",
            "episodes": episodes, "reviewReceipt": rcpt}


def cmd_next(a):
    sp, root, series = _load_series(a.series)
    info = _next_info(series, root)
    if getattr(a, "json", False):
        print(json.dumps(info, ensure_ascii=False))
        return 0
    print("next: %s —— %s" % (info["step"], info["why"]))
    print("  " + info["cmd"])
    if info.get("detail"):
        print("  " + info["detail"])
    return 0


def cmd_status(a):
    sp, root, series = _load_series(a.series)
    ast = _anchor_state(series, root)
    pst = _proposal_state(root)
    info = _next_info(series, root)
    pub = _publish_state(root, series)
    state = _load_json_tolerant(os.path.join(root, SERIES_DIR, STATE_NAME)) or {}
    payload = {
        "schema": SCHEMA, "series": {"id": series["id"], "title": series["title"], "level": series["level"],
                                       "format": series["format"], "episodeCount": len(series["episodes"])},
        "anchor": {"ok": ast["ok"], "status": ast["status"], "anchorHash": ast.get("anchorHash"),
                   "candidate": ast.get("candidate"), "reason": ast.get("reason", "")},
        "proposal": {"status": pst["status"], "rev": pst.get("rev"),
                     "candidates": [c.get("id") for c in (pst.get("candidates") or []) if isinstance(c, dict)],
                     "chosen": pst.get("chosen"), "reason": pst.get("reason", "")},
        "episodes": info.get("episodes") or [],
        "verify": state.get("verify") if isinstance(state.get("verify"), dict) else None,
        "publish": {"status": pub["status"], "reason": pub.get("reason", "")},
        "reviewReceipt": _review_receipt_state(series, root),
        "next": {k: info.get(k) for k in ("step", "why", "cmd", "detail")},
    }
    if getattr(a, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    print("== 合集《%s》（%s） 档位=%s  画幅=%dx%d@%d @ %s" % (
        series["title"], series["id"], series["level"], series["format"]["video"]["width"],
        series["format"]["video"]["height"], series["format"]["video"]["fps"],
        _rel(root, sp)))
    if ast["ok"]:
        print("   锚点：%s（候选 %s，%s 确认）" % (ast["anchorHash"], ast.get("candidate") or "-", ast.get("confirmedBy") or "-"))
    else:
        print("   锚点：%s —— %s" % (ast["status"], ast.get("reason") or ""))
    print("   提案：%s（rev %s，候选 %s）" % (pst["status"], pst.get("rev") or "-", "/".join(c.get("id") for c in (pst.get("candidates") or []) if isinstance(c, dict)) or "-"))
    for e in payload["episodes"]:
        bits = []
        if not e["scriptExists"]:
            bits.append("缺剧本")
        elif e["todo"]:
            bits.append("TODO 占位")
        if ast["ok"]:
            bits.append("设计=" + ("OK" if e["styleOk"] else "需 plan"))
            bits.append("有效剧本=" + ("OK" if e["effectiveOk"] else "需 plan"))
            if e["renderState"] == "fresh":
                gc = e.get("gatesCounts") or {}
                bits.append("成片=最新(%s QA；pass %d/fail %d/skip %d)" % (e.get("qaMode") or "?", gc.get("pass", 0), gc.get("fail", 0), gc.get("skipped", 0)))
            elif e["renderState"] == "missing":
                bits.append("成片=未出")
            elif e["renderState"] == "stale":
                bits.append("成片=过期(%s)" % (e.get("renderWhy") or "输入已变"))
            else:
                bits.append("成片=阻塞(先 plan)")
        if e.get("overrides"):
            bits.append("override=" + ",".join(e["overrides"]))
        print("   %s 第%d集《%s》  %s" % (e["id"], e["order"], e["title"], " · ".join(bits)))
    v = payload.get("verify")
    if v:
        print("   验收：%s · 严格=%s 全量=%s · pass %d/fail %d/skip %d · %s" % (
            v.get("at") or "-", "是" if v.get("strict") else "否", "是" if v.get("fullQa") else "否",
            (v.get("counts") or {}).get("pass", 0), (v.get("counts") or {}).get("fail", 0),
            (v.get("counts") or {}).get("skipped", 0), v.get("conclusion") or ""))
    else:
        print("   验收：还没跑 series.py verify")
    print("   发布物料：%s%s" % (pub["status"], (" —— " + pub["reason"]) if pub.get("reason") else ""))
    print("   终检回执：%s（%s）" % (payload["reviewReceipt"]["status"], payload["reviewReceipt"].get("reason") or ""))
    print("next: %s —— %s" % (info["step"], info["why"]))
    print("  " + info["cmd"])
    if info.get("detail"):
        print("  " + info["detail"])
    return 0


def cmd_report(a):
    sp, root, series = _load_series(a.series)
    gpath = os.path.join(root, SERIES_DIR, GATES_NAME)
    gates = _load_json_tolerant(gpath)
    pub = _publish_state(root, series)
    if not isinstance(gates, dict) or not gates.get("items"):
        payload = {"ok": False, "need": "verify", "why": "还没有 series/gates.json：先跑 python series.py verify --strict --full-qa --review"}
        if getattr(a, "json", False):
            print(json.dumps(payload, ensure_ascii=False))
        else:
            print("[series] " + payload["why"])
        return 0
    counts = gates.get("counts") or {}
    rows = _episode_report_rows(series, dict(gates, byId={it["id"]: it for it in gates.get("items") or []}))
    payload = {"ok": True, "series": {"id": series["id"], "title": series["title"]},
               "snapshotHash": gates.get("snapshotHash"), "anchorHash": gates.get("anchorHash"),
               "strict": gates.get("strict"), "fullQa": gates.get("fullQa"), "counts": counts,
               "conclusion": gates.get("conclusion"), "episodes": rows,
               "gates": [{"id": it["id"], "status": it["status"], "detail": it.get("detail")} for it in gates.get("items") or []],
               "review": gates.get("review") if isinstance(gates.get("review"), dict) else None,
               "reviewReceipt": _review_receipt_state(series, root),
               "publish": {"status": pub["status"], "reason": pub.get("reason", "")}}
    if getattr(a, "json", False):
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    print("== 合集交付摘要《%s》" % series["title"])
    print("   快照 %s · 锚点 %s · 严格=%s 全量=%s" % (gates.get("snapshotHash"), gates.get("anchorHash"), "是" if gates.get("strict") else "否", "是" if gates.get("fullQa") else "否"))
    print("   门禁：pass %d · fail %d · skipped %d" % (counts.get("pass", 0), counts.get("fail", 0), counts.get("skipped", 0)))
    print("   结论：%s" % gates.get("conclusion"))
    for r in rows:
        print("   %s 第%d集《%s》 时长=%s 均镜=%s cps=%s LUFS/TP=%s 门禁=%s" % (
            r["id"], r["order"], r["title"], r.get("duration") if r.get("duration") is not None else "—",
            r.get("avgScene") if r.get("avgScene") is not None else "—",
            r.get("cps") if r.get("cps") is not None else "—",
            ("%.1f/%.1f" % (r["lufs"], r.get("tp", 0.0))) if isinstance(r.get("lufs"), (int, float)) else "—",
            (r.get("gates") or {})))
    print("   发布物料：%s%s" % (pub["status"], (" —— " + pub["reason"]) if pub.get("reason") else ""))
    if gates.get("review"):
        rv = gates["review"]
        print("   评审包：%s" % (rv.get("packet") or rv.get("error") or "-"))
    rcpt = payload["reviewReceipt"]
    tail = "" if rcpt["status"] == "complete" else " → python series.py receipt"
    print("   终检回执：%s（%s）%s" % (rcpt["status"], rcpt.get("reason") or "", tail))
    print("   完整报告：%s" % os.path.join(root, SERIES_DIR, REPORT_NAME))
    return 0


def _fmt_mmss(sec):
    try:
        t = max(0.0, float(sec or 0.0))
    except (TypeError, ValueError):
        return "00:00"
    mm, ss = divmod(int(round(t)), 60)
    return "%02d:%02d" % (mm, ss)


def _series_description(series, rows):
    pub = _publish_cfg(series)
    if str(pub.get("description") or "").strip():
        return str(pub["description"]).strip()
    lines = ["《%s》是一个 %d 集系列视频合集。" % (series["title"], len(rows))]
    if series.get("brief"):
        lines.append(str(series["brief"]).strip())
    lines += ["", "【分集】"]
    for r in rows:
        lines.append("%d. 第%02d集《%s》— %s" % (r["order"], r["order"], r["title"], _fmt_mmss(r.get("duration"))))
    lines += ["", "【制作说明】",
              "本合集使用 video-studio 系列管线制作：一次确认系列风格锚点（%s 档），各集从锚点派生并独立成片；统一画幅、字幕、声线、配乐参数与响度目标，配乐 seed 按集区分，统一片头与下集预告。" % series["level"]]
    return "\n".join(lines).strip()


def _series_platform_keys(series, override=""):
    """系列发布矩阵平台键：--platforms > series.publish.platforms > format.platform > [bilibili]。"""
    import publishkit as PK  # noqa: PLC0415
    raw = str(override or "").strip()
    if raw:
        return PK._platform_keys(raw)
    cfg = _publish_cfg(series)
    if isinstance(cfg.get("platforms"), list) and cfg.get("platforms"):
        return PK._platform_keys(cfg["platforms"])
    plat = str(series["format"].get("platform") or "").strip()
    if plat:
        try:
            return PK._platform_keys(plat)
        except PK.PublishError:
            return list(PK.MATRIX_PLATFORMS)
    return ["bilibili"]


def _series_publish_platforms(series, root, rows, total_dur, pub_dir, ast, fonts, override=""):
    """为系列生成多平台发布物料（P1-8 系列侧）：每平台一本文案 + 封面 + 规格表 + 校验清单。
    只生成到 out/publish/，不上传；封面沿用锚点调色板/字体。返回 (files, platform_doc, spec_path, manifest_path, covers)。"""
    import publishkit as PK  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    import platforms as PLT  # noqa: PLC0415
    keys = _series_platform_keys(series, override)
    fmt = series["format"]
    W, H, fps = int(fmt["video"]["width"]), int(fmt["video"]["height"]), int(fmt["video"]["fps"])
    title = series["title"]
    line_kind = "series"
    chapters = []
    acc = 0.0
    for r in rows:
        chapters.append(("第%02d集 · %s" % (r["ep"]["order"], r["ep"]["title"]), acc))
        acc += round(r["duration"], 2)
    base_desc = _series_description(series, [{"order": r["ep"]["order"], "title": r["ep"]["title"],
                                             "duration": r["duration"]} for r in rows])
    film_like = {"title": title, "lines": [{"kicker": "系列合集 · 共 %d 集" % len(rows),
                                          "sub": _clip(series.get("brief") or "", 60)}],
                 "publish": {"description": base_desc}}
    # 话题候选：系列标题与各集标题切段（确定性启发式）
    topics_all = []
    for part in [title] + [r["ep"]["title"] for r in rows]:
        for seg in re.split(r"[，。！？、：:;；·|—\-\s/]+", str(part or "")):
            seg = seg.strip()
            if 2 <= len(seg) <= 12 and seg not in topics_all:
                topics_all.append(seg)
    plat_dir = os.path.join(pub_dir, "series-platforms")
    os.makedirs(plat_dir, exist_ok=True)
    platform_doc, files, manifest_entries, covers_all = {}, [], [], {}
    for key in keys:
        spec_src = PK._platform_spec_block(key)
        canonical = spec_src["id"]
        ed = dict(PK.EDITORIAL.get(key) or {})
        max_t = ed.get("title_max", 80)
        title_cands = [title]
        if key != "bilibili":
            short = PK._short_title(title, max_t)
            if short and short != title:
                title_cands.append(short)
        topics = ["#" + re.sub(r"\s+", "", t) for t in topics_all[:int(ed.get("topics_max", 5))]]
        # 封面：按 platforms.py 画布尺寸；B 站沿用横屏尺寸，其余平台取各自画布；另对竖屏系列补 1080x1920
        plan = []
        sw, sh = int(spec_src["size"][0]), int(spec_src["size"][1])
        plan.append(("cover-series-%s-%dx%d" % (key, sw, sh), (sw, sh), "%s · %s" % (spec_src.get("name") or key, spec_src.get("aspect") or "")))
        if key == "bilibili" and fmt["layout"] == "portrait":
            plan.append(("cover-series-bilibili-1080x1920", (1080, 1920), "BILIBILI · 9:16"))
        covers = []
        for name, size, kick in plan:
            png = os.path.join(pub_dir, name + ".png")
            jpg = os.path.join(pub_dir, name + ".jpg")
            sa = spec_src.get("safe_area") if size[1] > size[0] else None
            PK.render_cover(film_like, ast["design"], {"total": total_dur}, size, title_override=title,
                            out_path=png, fonts=fonts, work=root, kicker=kick, safe_area=sa)
            Image.open(png).convert("RGB").save(jpg, quality=92)
            covers += [png, jpg]
            files += [_rel(root, png), _rel(root, jpg)]
            manifest_entries.append({"path": _rel(root, png), "sha256": _sha256_file(png), "bytes": os.path.getsize(png), "role": "cover", "platform": key})
            manifest_entries.append({"path": _rel(root, jpg), "sha256": _sha256_file(jpg), "bytes": os.path.getsize(jpg), "role": "cover", "platform": key})
        covers_all[key] = [_rel(root, c) for c in covers]
        # 交付规格核对（G17 同口径）
        try:
            res = PLT.check_delivery(canonical, width=W, height=H, duration_s=total_dur)
            delivery = {"ok": bool(res.get("ok")), "checked": True, "fails": res.get("fails") or [],
                        "warns": res.get("warns") or [], "measured": {"width": W, "height": H, "duration_s": round(total_dur, 2)}}
            wc = [w.get("code") for w in delivery["warns"]]
            delivery["unverified"] = ["duration_limit_unverified"] if "duration_limit_unverified" in wc else []
            delivery["verdict"] = ("pass_with_unverified" if (delivery["ok"] and delivery["unverified"]) else ("pass" if delivery["ok"] else "fail"))
        except ValueError as exc:
            delivery = {"ok": None, "checked": False, "checked_error": str(exc), "fails": [], "warns": [],
                        "unverified": [], "verdict": "unchecked"}
        if key == "bilibili":
            desc = base_desc
            if topics:
                desc = desc.rstrip() + "\n\n" + " ".join(topics) + "\n"
        else:
            pub_film = {"publish": {"description": base_desc, "topics": [t.lstrip("#") for t in topics]}}
            desc = PK._platform_description(key, title, pub_film, line_kind, 
                                            [], chapters if ed.get("chapters_in_desc") else [], topics, ed)
        doc = {"schema": SCHEMA, "kind": "series-platform", "seriesId": series["id"], "title": title,
               "platform": key, "platform_id": canonical, "platform_name": spec_src["name"],
               "title_candidates": title_cands, "description": desc, "topics": topics,
               "chapters": [{"title": c, "start": round(t, 2)} for c, t in chapters],
               "durationSeconds": round(total_dur, 2),
               "episodes": [{"order": r["ep"]["order"], "id": r["ep"]["id"], "title": r["ep"]["title"],
                             "duration": round(r["duration"], 2)} for r in rows],
               "covers": covers_all[key], "spec": spec_src, "delivery": delivery,
               "editorial": {"profile": key, "heuristic": True, "title_max_heuristic": max_t,
                             "topics_max_heuristic": ed.get("topics_max", 5), "note": PK.EDITORIAL_NOTE},
               "verification": {"schema": SCHEMA, "snapshotHash": _snapshot_hash(series, root),
                                "anchorHash": ast.get("anchorHash") or "", "kind": "series-platform"},
               "note": "本地生成发布物料，不自动上传、不调用平台 API；平台规格来自 platforms.py，编辑建议为启发式。"}
        jp = os.path.join(plat_dir, key + "-series-publish.json")
        mp = os.path.join(plat_dir, key + "-series-publish.md")
        _atomic_write(jp, json.dumps(doc, ensure_ascii=False, indent=2))
        md = ["# 《%s》%s 系列发布文案" % (title, doc["platform_name"]), "",
              "- 平台规格：%s · %s · 来源 `%s`（%s）" % (spec_src.get("name"), spec_src.get("aspect"), spec_src.get("source"), spec_src.get("verified_at")),
              "- 编辑档位：标题建议 ≤%s 字 / 话题 ≤%s 个（%s）" % (max_t, ed.get("topics_max", 5), PK.EDITORIAL_NOTE),
              "- 交付核对：%s" % ("pass" if delivery.get("ok") else ("FAIL" if delivery.get("checked") else "未判定")),
              "", "## 标题候选", ""] + ["- " + t for t in title_cands] + ["", "## 简介", "", desc, ""]
        _atomic_write(mp, "\n".join(md))
        platform_doc[key] = doc
        files += [_rel(root, jp), _rel(root, mp)]
        for path_p, role in ((jp, "series-platform-kit"), (mp, "series-platform-kit-md")):
            manifest_entries.append({"path": _rel(root, path_p), "sha256": _sha256_file(path_p),
                                     "bytes": os.path.getsize(path_p), "role": role, "platform": key})
    # 单页规格表（系列版）
    rows_md = ["| 平台 | 画布 | 画幅 | 时长上限 | source | verified_at | 交付核对 |", "|---|---|---|---|---|---|---|"]
    for key in keys:
        d = platform_doc[key]
        s = d["spec"]
        dv = d["delivery"].get("verdict") or "未判定"
        if d["delivery"].get("unverified"):
            dv += "（未核对：%s）" % ",".join(d["delivery"]["unverified"])
        lim = "未核对" if s.get("max_duration_s") is None else ("%gs" % float(s["max_duration_s"]))
        src = ("⚠️" + s["source"]) if s.get("source") == "inferred" else s.get("source")
        rows_md.append("| %s（%s） | %dx%d | %s | %s | %s | %s | %s |" % (s["name"], key, int(s["size"][0]), int(s["size"][1]), s["aspect"], lim, src, s.get("verified_at"), dv))
    spec_md = ["# 系列发布规格表 — 《%s》" % title, "",
               "- 合集：`%s`（%s 档，%d 集，总时长 %.2fs）" % (series["id"], series["level"], len(rows), total_dur),
               "- 交付画布：%dx%d@%d（%s）" % (W, H, fps, fmt["layout"]),
               "- 快照：`%s` · 锚点：`%s`" % (_snapshot_hash(series, root), ast.get("anchorHash") or ""),
               "- 数值来自 platforms.py（不编造官方规格）；安全区为经验值；编辑档位为启发式。", ""] + rows_md + ["",
               "## 产物", ""]
    for key in keys:
        spec_md.append("- **%s**：`series-platforms/%s-series-publish.json/.md` · 封面 %s" % (platform_doc[key]["platform_name"], key, "、".join("`%s`" % os.path.basename(c) for c in covers_all[key])))
    spec_md.append("")
    spec_path = os.path.join(pub_dir, "publish-spec.md")
    _atomic_write(spec_path, "\n".join(spec_md))
    files.append(_rel(root, spec_path))
    manifest_entries.append({"path": _rel(root, spec_path), "sha256": _sha256_file(spec_path), "bytes": os.path.getsize(spec_path), "role": "spec-sheet"})
    manifest_entries.sort(key=lambda e: e["path"])
    manifest = {"schema": SCHEMA, "kind": "series-publish-manifest", "generatedAt": _now(),
                "title": title, "platforms": keys, "files": manifest_entries,
                "verification": {"schema": SCHEMA, "snapshotHash": _snapshot_hash(series, root),
                                 "anchorHash": ast.get("anchorHash") or "",
                                 "episodes": [{"id": r["ep"]["id"], "sha256": _sha256_file(r["paths"]["out"])} for r in rows]},
                "note": "系列发布物料校验清单：每文件 sha256+大小；合集快照变化即过期。"}
    manifest_path = os.path.join(pub_dir, "series-publish-manifest.json")
    _atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
    files += [_rel(root, spec_path), _rel(root, manifest_path)]
    return files, platform_doc, spec_path, manifest_path, covers_all


def verify_series_manifest(root, series):
    """校验 series-publish-manifest.json 与当前快照/文件一致 -> {state, stale, reason}。只读。"""
    pub = _publish_dir(root)
    p = os.path.join(pub, "series-publish-manifest.json")
    if not os.path.isfile(p):
        return {"state": "missing", "stale": ["series-publish-manifest.json(缺失)"], "reason": "系列发布校验清单不存在"}
    data = _load_json_tolerant(p)
    if not isinstance(data, dict):
        return {"state": "stale", "stale": ["series-publish-manifest.json(不可读)"], "reason": "系列发布校验清单不是合法 JSON"}
    v = data.get("verification") if isinstance(data.get("verification"), dict) else {}
    cur = _snapshot_hash(series, root)
    stale = []
    if str(v.get("snapshotHash") or "") != cur:
        stale.append("series-publish-manifest.json(快照已变化)")
    if str(v.get("anchorHash") or "") != _anchor_state(series, root).get("anchorHash"):
        stale.append("series-publish-manifest.json(锚点已变化)")
    eps = v.get("episodes") if isinstance(v.get("episodes"), list) else []
    for e in eps:
        if not isinstance(e, dict):
            stale.append("series-publish-manifest.json(episodes 条目损坏)"); continue
        pp = _episode_paths(root, next((x for x in _sorted_episodes(series) if x["id"] == e.get("id")), {"id": str(e.get("id"))}))
        if not os.path.isfile(pp["out"]) or _sha256_file(pp["out"]) != e.get("sha256"):
            stale.append("成片已变化/缺失：%s" % e.get("id"))
    for ent in data.get("files") or []:
        if not isinstance(ent, dict) or not ent.get("path"):
            stale.append("series-publish-manifest.json(文件条目损坏)"); continue
        fp = os.path.join(root, str(ent["path"]))
        if not os.path.isfile(fp):
            stale.append("%s(缺失)" % ent["path"])
        elif ent.get("bytes") is not None and os.path.getsize(fp) != ent.get("bytes"):
            stale.append("%s(大小已变化)" % ent["path"])
        elif ent.get("sha256") and _sha256_file(fp) != ent.get("sha256"):
            stale.append("%s(内容已变化)" % ent["path"])
    if stale:
        return {"state": "stale", "stale": stale,
                "reason": "系列发布物料与校验清单不一致（重跑 python series.py publish）：%s" % "；".join(stale[:6])}
    return {"state": "verified", "stale": [], "reason": ""}


def cmd_publish(a):
    sp, root, series = _load_series(a.series)
    ast = _anchor_state(series, root)
    if not ast["ok"]:
        raise NeedUser("系列锚点尚未就绪：%s" % ast.get("reason"))
    eps = _sorted_episodes(series)
    rows = []
    missing = []
    for ep in eps:
        pp = _episode_paths(root, ep)
        if not os.path.isfile(pp["out"]) or os.path.getsize(pp["out"]) <= 0:
            missing.append(ep["id"]); rows.append({"ep": ep, "paths": pp, "duration": 0.0})
            continue
        tl = _load_json_tolerant(pp["timeline"])
        dur = float(tl.get("total") or 0.0) if isinstance(tl, dict) else 0.0
        rows.append({"ep": ep, "paths": pp, "duration": dur})
    if missing:
        raise NeedUser("这些集还没有成片，不能生成系列发布物料：%s（先 python series.py render）" % "、".join(missing))
    pub = _publish_dir(root)
    os.makedirs(pub, exist_ok=True)
    pubcfg = _publish_cfg(series)
    # 与 playlist / 索引里逐集显示的两位小数对齐：各集先四舍五入再求和，
    # 否则 34.07+35.39=69.46 但合集显示 69.45（独立评审 2026-12-28 指出 0.01s 差）。
    total_dur = sum(round(r["duration"], 2) for r in rows)
    description = _series_description(series, [{"order": r["ep"]["order"], "title": r["ep"]["title"], "duration": r["duration"]} for r in rows])
    files = []
    # 系列索引 / 播放顺序
    playlist = {"schema": SCHEMA, "title": series["title"], "seriesId": series["id"],
                "platform": series["format"].get("platform") or "", "totalDuration": round(total_dur, 2),
                "episodes": [{"order": r["ep"]["order"], "id": r["ep"]["id"], "title": r["ep"]["title"],
                              "duration": round(r["duration"], 2), "path": _rel(root, r["paths"]["out"]),
                              "qc": _rel(root, r["paths"]["qc"])} for r in rows]}
    _write_json(os.path.join(pub, "playlist.json"), playlist)
    files.append(_rel(root, os.path.join(pub, "playlist.json")))
    idx = ["# 系列分集索引 — 《%s》" % series["title"], "",
           "- 合集：`%s`（%s）" % (series["id"], series["level"]),
           "- 风格锚点：`%s`" % ast["anchorHash"],
           "- 总时长：%s（%d 集）" % (_fmt_mmss(total_dur), len(rows)), "",
           "| 顺序 | 集 | 标题 | 时长 | 成片 | 单集 QC |", "|---|---|---|---|---|---|"]
    for r in rows:
        ep, pp = r["ep"], r["paths"]
        out_rel = os.path.relpath(pp["out"], pub).replace("\\", "/")
        qc_rel = os.path.relpath(pp["qc"], pub).replace("\\", "/")
        idx.append("| %d | `%s` | %s | %s | [成片](%s) | [QC](%s) |"
                   % (ep["order"], ep["id"], str(ep["title"]).replace("|", "\\|"), _fmt_mmss(r["duration"]), out_rel, qc_rel))
    idx.append("")
    _atomic_write(os.path.join(pub, "series-index.md"), "\n".join(idx))
    files.append(_rel(root, os.path.join(pub, "series-index.md")))
    # 系列封面（复用 publishkit.render_cover；沿用锚点调色板/字体，不另造风格）
    covers = []
    fonts = None
    if pubcfg.get("cover", True) and not getattr(a, "no_cover", False):
        _layout_env(series["format"]["layout"])
        try:
            import publishkit as PK  # noqa: PLC0415
            from PIL import Image  # noqa: PLC0415
            film_like = {"title": series["title"],
                         "lines": [{"kicker": "系列合集 · 共 %d 集" % len(rows),
                                    "sub": _clip(series.get("brief") or "", 60)}]}
            fonts = PK._cover_font_paths(root, ast["design"])
            cover_specs = [("series-cover-bilibili-1920x1080", (1920, 1080)),
                           ("series-cover-bilibili-1146x717", (1146, 717))]
            if series["format"]["layout"] == "portrait":
                # 竖屏系列：保留旧 4 个 B 站横屏文件（向后兼容），另出 1080x1920 竖屏封面
                cover_specs.append(("series-cover-portrait-1080x1920", (1080, 1920)))
            for name, size in cover_specs:
                png = os.path.join(pub, name + ".png")
                jpg = os.path.join(pub, name + ".jpg")
                PK.render_cover(film_like, ast["design"], {"total": total_dur}, size,
                                title_override=series["title"], out_path=png, fonts=fonts, work=root,
                                kicker=("竖屏合集 · 9:16" if size[1] > size[0] else ""))
                Image.open(png).convert("RGB").save(jpg, quality=92)
                covers += [png, jpg]
                files += [_rel(root, png), _rel(root, jpg)]
        except Exception as e:  # noqa: BLE001
            raise Failure("系列封面渲染失败：%s: %s（可设置 series.publish.cover=false 或加 --no-cover 跳过）"
                          % (type(e).__name__, e)) from e
    # 多平台发布矩阵（P1-8）：series.publish.platforms 显式开启，或 CLI --platforms 显式指定
    plat_doc, spec_path, manifest_path = {}, "", ""
    plat_override = str(getattr(a, "platforms", "") or "").strip()
    want_plat = bool(plat_override) or bool((pubcfg.get("platforms") or []))
    if want_plat:
        try:
            pf, plat_doc, spec_path, manifest_path, p_covers = _series_publish_platforms(
                series, root, rows, total_dur, pub, ast, fonts, plat_override)
            files += pf
        except Exception as e:  # noqa: BLE001
            raise Failure("系列多平台发布物料生成失败：%s: %s" % (type(e).__name__, e)) from e
    # 发布 JSON / Markdown
    snap_hash = _snapshot_hash(series, root)
    payload = {
        "schema": SCHEMA, "kind": "series", "title": series["title"], "seriesId": series["id"],
        "platform": series["format"].get("platform") or "", "generatedAt": _now(),
        "durationSeconds": round(total_dur, 2), "description": description,
        "episodes": [{"order": r["ep"]["order"], "id": r["ep"]["id"], "title": r["ep"]["title"],
                      "duration": round(r["duration"], 2), "out": _rel(root, r["paths"]["out"]),
                      "qc": _rel(root, r["paths"]["qc"])} for r in rows],
        "covers": [_rel(root, p) for p in covers],
        "files": sorted(set(files + [_rel(root, os.path.join(pub, "series-publish.md")), "out/publish/series-publish.json"])),
        "verification": {"snapshotHash": snap_hash, "anchorHash": ast["anchorHash"],
                         "episodes": [{"id": r["ep"]["id"], "out": _rel(root, r["paths"]["out"]),
                                       "sha256": _sha256_file(r["paths"]["out"])} for r in rows]},
        "note": "本地生成发布物料，不自动上传、不调用平台 API。",
    }
    if plat_doc:
        payload["platforms"] = {k: {"name": v.get("platform_name"), "covers": v.get("covers") or [],
                                  "delivery": (v.get("delivery") or {}).get("verdict"),
                                  "kit": "out/publish/series-platforms/%s-series-publish.json" % k} for k, v in plat_doc.items()}
        payload["publishSpec"] = "out/publish/publish-spec.md"
        payload["manifest"] = "out/publish/series-publish-manifest.json"
    _write_json(os.path.join(pub, "series-publish.json"), payload)
    _atomic_write(os.path.join(pub, "series-publish.md"), "# 《%s》系列发布文案\n\n%s\n" % (series["title"], description))
    state_p = os.path.join(root, SERIES_DIR, STATE_NAME)
    state = _load_json_tolerant(state_p) or {}
    state = state if isinstance(state, dict) else {}
    state.setdefault("schema", SCHEMA)
    state["publish"] = {"at": _now(), "snapshotHash": snap_hash, "dir": _rel(root, pub)}
    _write_json(state_p, state)
    verify = state.get("verify") if isinstance(state.get("verify"), dict) else {}
    gate_warn = ""
    if not verify or verify.get("snapshotHash") != snap_hash or not verify.get("passed") or not verify.get("strict") or not verify.get("fullQa"):
        gate_warn = "注意：当前快照尚未通过交付档验收（verify --strict --full-qa --review）；发布前请先补验收。"
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "dir": _rel(root, pub), "files": payload["files"],
                          "platforms": sorted(plat_doc) if plat_doc else [],
                          "snapshotHash": snap_hash, "warning": gate_warn}, ensure_ascii=False))
        return 0
    print("== 已生成系列发布物料：%s" % pub)
    for f in payload["files"]:
        print("   - " + f)
    if gate_warn:
        print("   " + gate_warn)
    print("   下一步：python series.py verify --strict --full-qa --review；交付摘要用 python series.py report")
    return 0


# ---------------------------------------------------------------- 从一集已验收成片反提锚点候选（P1-9）
def build_anchor_candidate_from_episode(series, ep, root):
    """只读：从一集已验收成片的 work/design.json + film.json 反提系列锚点候选（不改任何文件）。
    返回候选 dict（含 anchorHash、design、source、diff 路径）；不满足「已验收」前置条件抛 NeedUser。"""
    if _episode_mode(ep) != "draw":
        raise NeedUser("反提锚点只支持 draw（零素材自绘）集：单集 %s 的 mode=%s 没有 design.json 可反提"
                       % (ep["id"], _episode_mode(ep)))
    pp = _episode_paths(root, ep)
    if not os.path.isfile(pp["design"]):
        raise NeedUser("单集 %s 缺 work/design.json：先完成该集提案/出片" % ep["id"])
    design = _load_json_tolerant(pp["design"])
    if not isinstance(design, dict):
        raise NeedUser("单集 %s 的 work/design.json 不是合法 JSON 对象" % ep["id"])
    if not os.path.isfile(pp["out"]) or os.path.getsize(pp["out"]) <= 0:
        raise NeedUser("单集 %s 还没有成片：反提要求这一集已验收（先 render）" % ep["id"])
    # 已验收 = 本集 gates 无 fail 且系列最近一次 verify 未 fail / 已通过
    g, why_g = _gates_of(root, ep)
    if g is None:
        raise NeedUser("单集 %s 没有可读的门禁台账（%s）：反提要求这一集已验收" % (ep["id"], why_g))
    item_fail = [str(it.get("id")) for it in g.get("items") or [] if isinstance(it, dict)
                 and it.get("status") == "fail" and str(it.get("id")) not in ADVISORY_IDS]
    if item_fail:
        raise NeedUser("单集 %s 的门禁有 fail（%s）：反提要求这一集已验收通过" % (ep["id"], ",".join(item_fail)))
    sg_p = os.path.join(root, SERIES_DIR, GATES_NAME)
    sg = _load_json_tolerant(sg_p) if os.path.isfile(sg_p) else None
    if isinstance(sg, dict):
        if sg.get("passed") is False:
            raise NeedUser("系列最近一次 verify 未通过：先把系列修到通过再反提（避免从有问题的集提取锚点）")
        snap = _snapshot_hash(series, root)
        if sg.get("snapshotHash") and str(sg.get("snapshotHash")) != snap:
            raise NeedUser("单集 %s 验收后系列内容已变化（快照不一致）：先重跑 series.py verify 再反提" % ep["id"])
    DK = _import_designkit(series)
    # 反提候选：规整成系列锚点形状（id/画幅/去掉 target_sec），但保留被反提设计的其余字段
    anchor = _normalize_anchor(design, series, "R")
    bad = DK.validate_design(anchor)
    if bad:
        raise NeedUser("单集 %s 的 design.json 反提为锚点后未过校验：%s" % (ep["id"], "；".join(bad[:4])))
    try:
        DK.design_to_plan(anchor)
    except Exception as e:  # noqa: BLE001
        raise NeedUser("单集 %s 的 design.json 反提为锚点后无法解析成主题：%s" % (ep["id"], e)) from e
    old = _anchor_state(series, root)
    diff = []
    if old.get("ok") and isinstance(old.get("design"), dict):
        diff = _diff_paths(old["design"], anchor)[:20]
    ep_info = {"id": ep["id"], "order": int(ep["order"]), "title": ep["title"]}
    return {"anchor": anchor, "anchorHash": _anchor_hash(series, anchor), "diffPaths": diff,
            "sourceEpisode": ep_info,
            "source": {"episode": ep["id"], "designSha256": _sha256_file(pp["design"]),
                       "scriptSha256": _sha256_file(pp["script"]), "outSha256": _sha256_file(pp["out"])}}


def cmd_from_episode(a):
    """只读反提 + 生成待人工确认的提案：写 series/proposal.json（draft，候选 R），绝不覆盖 series/style.json。"""
    sp, root, series = _load_series(a.series)
    ast = _anchor_state(series, root)
    eps = _sorted_episodes(series)
    by = {e["id"]: e for e in eps}
    eid = str(a.from_episode or "").strip()
    if eid not in by:
        raise NeedUser("--from-episode=%r 不是合集里的集：现有 %s" % (eid, ",".join(e["id"] for e in eps)))
    cand = build_anchor_candidate_from_episode(series, by[eid], root)
    if getattr(a, "dry_run", False):
        if getattr(a, "json", False):
            print(json.dumps({"ok": True, "dryRun": True, "candidate": "R",
                              "anchorHash": cand["anchorHash"], "sourceEpisode": cand["sourceEpisode"],
                              "diffPaths": cand["diffPaths"], "design": cand["anchor"]}, ensure_ascii=False))
        else:
            print("== 反提候选（只读，未写盘）：来自单集 %s 的 design.json" % eid)
            print("   候选 R  anchorHash=%s  与当前锚点差异 %d 项：%s"
                  % (cand["anchorHash"], len(cand["diffPaths"]), "、".join(cand["diffPaths"][:8]) or "（无）"))
        return 0
    pst = _proposal_state(root)
    prev_rev = int(pst.get("rev") or 0) if pst.get("status") != "absent" else 0
    rev = prev_rev + 1
    revdir = os.path.join(root, SERIES_DIR, PROPOSALS_DIR_NAME, "rev%d" % rev)
    os.makedirs(revdir, exist_ok=True)
    cid = "R"
    row = {"id": cid, "label": _clip("反提自 %s" % eid, 40), "pitch": "从单集 %s 的已验收设计反提的锚点候选（需人工确认）" % eid,
           "design": cand["anchor"], "anchorHash": cand["anchorHash"],
           "preview": {"sheet": "", "episodes": [], "frames": 0, "secs": 0.0},
           "episodeDesigns": [], "diversity": {"min_n": 0, "detail": {}},
           "source": cand["source"], "diffFromCurrent": cand["diffPaths"]}
    payload = {
        "schema": SCHEMA, "rev": rev, "parentRev": prev_rev or None, "at": _now(),
        "status": "draft", "chosen": None,
        "series": {"id": series["id"], "title": series["title"], "level": series["level"],
                   "format": {"layout": series["format"]["layout"], "video": series["format"]["video"],
                              "platform": series["format"].get("platform") or ""}},
        "brief": str(series.get("brief") or ""), "briefText": str(series.get("brief") or ""),
        "seed": None, "n": 1, "episodePreview": [], "wall_s": 0.0, "candidates": [row],
        "compare": "", "unmatched": [], "preview": {"enabled": False, "framesPerEpisode": 0},
        "fromEpisode": {"episode": eid, "source": cand["source"], "diffFromCurrent": cand["diffPaths"],
                         "note": "只读反提：未自动覆盖 series/style.json；请人工核对候选 R 后 confirm --candidate R"},
    }
    _write_json(os.path.join(revdir, PROPOSAL_NAME), payload)
    _write_json(os.path.join(root, SERIES_DIR, PROPOSAL_NAME), payload)
    if getattr(a, "json", False):
        print(json.dumps({"ok": True, "rev": rev, "candidate": cid, "anchorHash": cand["anchorHash"],
                          "sourceEpisode": cand["sourceEpisode"], "diffPaths": cand["diffPaths"],
                          "styleTouched": False, "next": "python series.py confirm --candidate R"},
                         ensure_ascii=False))
        return 0
    print("== 反提提案 rev%d：候选 R 来自单集 %s 的已验收 design.json" % (rev, eid))
    print("   anchorHash=%s" % cand["anchorHash"])
    if cand["diffPaths"]:
        print("   与当前锚点差异（%d 项）：%s" % (len(cand["diffPaths"]), "、".join(cand["diffPaths"][:10])))
    else:
        print("   与当前锚点无差异")
    print("   注意：series/style.json 未被覆盖；确认后才切换锚点（旧锚点自动备份）。")
    print("   下一步：python series.py confirm --candidate R" + ("（当前已有锚点 %s，确认会备份旧锚点）" % ast.get("anchorHash") if ast.get("ok") else ""))
    return 0


# ============================================================================
# 十一、CLI
# ============================================================================

def _common(p):
    p.add_argument("--series", default=argparse.SUPPRESS, help="合集配置路径（默认 series.json）")
    p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="机读输出")
    return p


def build_parser():
    ap = argparse.ArgumentParser(
        prog="series.py",
        description="视频合集（系列）生产：一次确认风格锚点，每集派生/出片/验收（S1–S5 一致性门禁）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("常用流程：\n"
                "  python series.py new --title \"合集标题\" --episodes 3 --brief \"系列风格要求\"\n"
                "  python series.py propose --brief \"系列风格要求\"    # 看多集并排候选图\n"
                "  python series.py confirm --candidate A\n"
                "  python series.py plan\n"
                "  python series.py render --full\n"
                "  python series.py verify --strict --full-qa --review\n"
                "  python series.py publish\n"))
    ap.add_argument("--series", default=SERIES_FILE, help="合集配置路径（默认 series.json）")
    ap.add_argument("--json", action="store_true", help="机读输出")
    # 只读反提（P1-9）：也支持顶层写法 `python series.py --from-episode ep01 [--dry-run]`
    ap.add_argument("--from-episode", default="", metavar="EPISODE",
                    help="只读反提：从指定已验收集的 work/design.json+film.json 生成锚点候选（写提案待人工 confirm，绝不覆盖 style.json）")
    ap.add_argument("--dry-run", action="store_true", help="配合 --from-episode：只打印候选与差异，不写任何文件")
    sub = ap.add_subparsers(dest="cmd")
    # new
    p = _common(sub.add_parser("new", help="创建合集目录、series.json 与分集 film.json 骨架"))
    p.add_argument("--title", default="", help="合集标题（必填）")
    p.add_argument("--id", default="", help="合集 id（默认由标题派生）")
    p.add_argument("--brief", default="", help="系列风格 / 题材要求（提案件用）")
    p.add_argument("--episodes", type=int, default=3, help="初始集数（默认 3）")
    p.add_argument("--episode-ids", default="", help="逗号分隔集 id（覆盖 --episodes），如 ep01,ep02")
    p.add_argument("--episode-titles", default="", help="逗号分隔分集标题（缺省占位）")
    p.add_argument("--episode-seconds", type=float, default=45.0, help="名义单集秒数（默认 45；只用于推导 QA 范围与采样，不设 G15 硬下限）")
    p.add_argument("--duration-min", type=float, default=None, help="成片允许最短秒数（含片头/预告；缺省 ep*0.6）")
    p.add_argument("--duration-max", type=float, default=None, help="成片允许最长秒数（含片头/预告；缺省 ep*1.5）")
    p.add_argument("--level", default="balanced", choices=LEVELS, help="一致性档位（默认 balanced）")
    p.add_argument("--layout", default="landscape", choices=("landscape", "portrait"), help="画幅（默认 landscape）")
    p.add_argument("--width", type=int, default=0, help="输出宽（默认 1920 / 竖屏 1080）")
    p.add_argument("--height", type=int, default=0, help="输出高（默认 1080 / 竖屏 1920）")
    p.add_argument("--fps", type=int, default=0, help="帧率（默认 30；允许 24/25/30/50/60）")
    p.add_argument("--platform", default="bilibili", help="投放平台 id（默认 bilibili；传空串表示不指定）")
    p.add_argument("--dir", default=".", help="合集根目录（默认当前目录）")
    p.add_argument("--force", action="store_true", help="覆盖已有 series.json（先备份）")
    p.set_defaults(func=cmd_new)
    # add / remove / reorder
    p = _common(sub.add_parser("add", help="向合集追加一集（可插入到指定集之后）"))
    p.add_argument("--id", required=True, help="集 id（小写，如 ep04）")
    p.add_argument("--title", required=True, help="本集标题")
    p.add_argument("--script", default="", help="剧本相对路径（默认 episodes/<id>/film.json）")
    p.add_argument("--work", default="", help="work 相对路径（默认 episodes/<id>/work）")
    p.add_argument("--out", default="", help="成片相对路径（默认 episodes/<id>/out/<id>.mp4）")
    p.add_argument("--insert-after", default="", help="插入到该集 id 之后（缺省追加到末尾）")
    p.set_defaults(func=cmd_add)
    p = _common(sub.add_parser("remove", help="从合集移出一集（文件保留，不删盘）"))
    p.add_argument("--id", required=True, help="要移出的集 id")
    p.set_defaults(func=cmd_remove)
    p = _common(sub.add_parser("reorder", help="重排集序（集序会改变配乐 seed / 版式轮换）"))
    p.add_argument("ids", help="逗号分隔全部集 id，按新顺序，如 ep02,ep01,ep03")
    p.set_defaults(func=cmd_reorder)
    # propose / confirm / plan
    p = _common(sub.add_parser("propose", help="生成系列风格锚点候选（多集样例预览 + 并排对比）"))
    p.add_argument("--brief", default=None, help="系列风格/题材要求（不写用 series.json 的 brief）")
    p.add_argument("--n", type=int, default=3, help="候选数（默认 3）")
    p.add_argument("--seed", default="", help="采样种子（复现同一组候选）")
    p.add_argument("--frames", type=int, default=3, help="每个预览集每个候选的静帧数（默认 3：首/中/尾）")
    p.add_argument("--preview-episodes", type=int, default=0, help="参与预览的集数（默认 min(3, 总集数)）")
    p.add_argument("--no-preview", action="store_true", help="跳过离线预览（无 Pillow 时的逃生口；不推荐）")
    p.set_defaults(func=cmd_propose)
    p = _common(sub.add_parser("confirm", help="确认候选并冻结 series/style.json 锚点"))
    p.add_argument("--candidate", required=True, help="候选 id（A/B/C…）")
    p.add_argument("--by", default="user", help="确认人（默认 user）")
    p.set_defaults(func=cmd_confirm)
    p = _common(sub.add_parser("from-episode", help="只读反提：从一集已验收成片的 design.json+film.json 生成锚点候选提案（不改 style.json）"))
    p.add_argument("episode", help="已验收的集 id（如 ep01）")
    p.add_argument("--dry-run", action="store_true", help="只读：只打印候选与差异，不写提案文件")
    p.set_defaults(func=cmd_from_episode, from_episode="")
    p = _common(sub.add_parser("plan", help="从锚点派生每集 design.json / proposal.json / 有效剧本"))
    p.set_defaults(func=cmd_plan)
    # render
    p = _common(sub.add_parser("render", help="预检全部选中集后逐集出片（单集失败不阻断其余；默认快速 QA）"))
    p.add_argument("--episodes", default="", help="只渲染指定集（逗号分隔，缺省全部）")
    p.add_argument("--jobs", type=int, default=0, help="渲染并行度（传给 render.py；0=自动）")
    p.add_argument("--full", action="store_true", help="全量 QA（VMAF/ASR）；缺省快速档（跳过 G11/G12）")
    p.add_argument("--full-qa", action="store_true", dest="full_qa", help="--full 的别名")
    p.add_argument("--qa-quick", action="store_true", help="快速档（默认；与 --full 冲突）")
    p.add_argument("--resume", action="store_true", help="透传 --resume（断点续渲）")
    p.add_argument("--force", action="store_true", help="忽略增量复用，强制重渲选中集")
    p.add_argument("--strict-gates", action="store_true", help="透传 --strict-gates 给 render.py")
    p.add_argument("--no-publish", action="store_true", help="透传 --no-publish（不生成单集 B 站物料）")
    p.add_argument("--no-subs", action="store_true", help="透传 --no-subs（烧录字幕关闭）")
    p.add_argument("--reset-segments", action="store_true", help="透传 --reset-segments")
    p.add_argument("--engine", default="", help="渲染引擎（默认用 film.json / pil；web 需自备页面）")
    p.set_defaults(func=cmd_render)
    # verify / next / status / report / publish
    p = _common(sub.add_parser("verify", help="跑 S1–S5 系列门禁，写 series/gates.json 与 QC-REPORT.md；--full-qa 默认生成评审包"))
    p.add_argument("--strict", action="store_true", help="严格档：skipped 也算失败（交付用）")
    p.add_argument("--strict-gates", action="store_true", dest="strict_gates", help="--strict 的别名")
    p.add_argument("--full-qa", action="store_true", dest="full_qa", help="要求每集 G11 VMAF 与 G12 ASR 为 pass")
    p.add_argument("--review", action="store_true", help="生成系列独立终检评审包 series/review/")
    p.add_argument("--no-review", action="store_true", dest="no_review", help="即使 --full-qa 也不自动生成评审包")
    p.set_defaults(func=cmd_verify)
    p = _common(sub.add_parser("next", help="只读：合集现在到哪一步 + 唯一该跑的命令"))
    p.set_defaults(func=cmd_next)
    p = _common(sub.add_parser("receipt", help="生成独立终检回执模板 series/review/REVIEW.template.md 并显示回执绑定状态"))
    p.set_defaults(func=cmd_receipt)
    p = _common(sub.add_parser("status", help="只读：合集/锚点/分集/验收/发布物料状态"))
    p.set_defaults(func=cmd_status)
    p = _common(sub.add_parser("report", help="只读：合集交付摘要（照抄 QC 报告数字）"))
    p.set_defaults(func=cmd_report)
    p = _common(sub.add_parser("publish", help="生成系列封面/简介/分集索引/播放顺序/多平台发布矩阵（本地，不上传）"))
    p.add_argument("--no-cover", action="store_true", help="跳过系列封面渲染")
    p.add_argument("--platforms", default="", help="多平台发布矩阵（逗号分隔，如 douyin,xiaohongshu,bilibili；缺省读 series.publish.platforms / format.platform）")
    p.set_defaults(func=cmd_publish)
    return ap


def main(argv=None):
    try:
        from stdio_setup import setup_stdio  # noqa: PLC0415
        setup_stdio()
    except Exception:  # noqa: BLE001
        pass
    ap = build_parser()
    a = ap.parse_args(list(sys.argv[1:] if argv is None else argv))
    if not getattr(a, "cmd", None):
        if getattr(a, "from_episode", ""):
            try:
                return int(cmd_from_episode(a) or 0)
            except NeedUser as e:
                sys.stderr.write("[series] %s\n" % e)
                return 2
            except Failure as e:
                sys.stderr.write("[series] %s\n" % e)
                return 1
        ap.print_help()
        return 2
    # 子命令 from-episode 的位置参数 episode -> 统一存进 a.from_episode
    if getattr(a, "cmd", "") == "from-episode" and not getattr(a, "from_episode", ""):
        a.from_episode = str(getattr(a, "episode", "") or "")
    try:
        return int(a.func(a) or 0)
    except NeedUser as e:
        sys.stderr.write("[series] %s\n" % e)
        return 2
    except Failure as e:
        sys.stderr.write("[series] %s\n" % e)
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("[series] 已中断\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
