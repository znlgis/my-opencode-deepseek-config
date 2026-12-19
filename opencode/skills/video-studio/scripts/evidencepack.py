# -*- coding: utf-8 -*-
"""evidencepack.py — 只读审片证据包（EVIDENCE.json / EVIDENCE.md）与按场景/时间查询。

定位
----
review 阶段由另一个人（或干净上下文评审者）只看 work/review/。本模块把**已经存在**的
项目产物整理成一份有界、可机读、带指纹的证据索引，供评审者与只读入口按场景/时间
取用。它不渲染、不抽帧、不评审、不调用任何模型 API、不读密钥，也不修改原产物；
唯一会写的两个文件是 <review>/EVIDENCE.json 与 <review>/EVIDENCE.md。

证据来源（存在才算，不存在就标 skipped，绝不编造）
--------------------------------------------------
    work/timeline.json         场景 id / start / end / 时间码
    reviewkit.review_marks     每段 enter / settle 帧号 -> 秒 -> 场景（纯函数现算）
    work/review/frames/*       实际存在的验收帧文件（逐个核对，不按预期造路径）
    work/review/_sheet.png     实际存在的联系表
    work/review/packet.json    标题 / 内容指纹 / frameSource / 预期帧数
    work/review/_source.json   成片 size/mtime 登记（与当前 mp4 对账，防旧帧绑定新片）
    work/gates.json            门禁 pass/fail/skipped 与失败/跳过明细
    work/qa/deep.json          帧级深检 errors / warnings（尽量把文本里的时间点归到场景）
    work/qa/text_layout.json   版式冲突 errors / warnings / skipped / failed
    precheck.json              预检 errors / warnings
    out/QC-REPORT.md           只做索引与摘要；门禁以 gates.json 为准（缺 gates 时才从表里兜底解析）

命令
----
    python evidencepack.py build --work work --json      写/刷新 EVIDENCE.json + EVIDENCE.md
    python evidencepack.py query --work work --json      只读；EVIDENCE.json 过期时返回 state=stale
    python evidencepack.py query --work work --scene s2 --json
    python evidencepack.py query --work work --at 12.5 --json

退出码（--json 时 stdout 始终是一个 JSON 对象）：0 可用（ready/partial 且未过期）/ 1 不可用
（missing/stale/invalid/empty/查询无匹配）/ 2 参数不合法或写盘失败。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

SCHEMA = 1
KIND = "video-studio.evidence"
GENERATOR = "evidencepack.py"

MAX_EVIDENCE = 100
MAX_SCENES = 300
MAX_GATES = 60
MAX_MSG = 300
MAX_PER_SOURCE_LEVEL = 20
MAX_MATCH_FILES = 3000
_FRAME_EXTS = (".png", ".jpg", ".jpeg", ".webp")
_LEVELS = ("error", "warning", "skipped")


# ---------------------------------------------------------------- 基础工具
def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _finite(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def timecode(seconds):
    """秒 -> HH:MM:SS.mmm（非法/负数/非有限数返回 None，不编造）。"""
    if not _finite(seconds):
        return None
    ms = int(round(max(0.0, float(seconds)) * 1000.0))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d.%03d" % (h, m, s, ms)


def _clip(text, limit=MAX_MSG):
    raw = str(text if text is not None else "")
    raw = re.sub(r"\s+", " ", raw).strip()
    if len(raw) <= limit:
        return raw, False
    return raw[:max(0, limit - 1)] + "…", True


def _as_message(value):
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:                                   # noqa: BLE001
        return str(value)


def _rel(path, root):
    """项目相对路径（正斜杠）；在项目外才给绝对路径（也不改盘）。"""
    p = os.path.abspath(str(path))
    r = os.path.abspath(str(root))
    try:
        rel = os.path.relpath(p, r)
    except ValueError:
        rel = p
    out = rel.replace("\\", "/")
    if out == ".." or out.startswith("../"):
        return p.replace("\\", "/")
    return out


def _sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                block = fh.read(1 << 20)
                if not block:
                    break
                h.update(block)
    except OSError:
        return None
    return h.hexdigest()


def _atomic_write_text(path, text):
    target = os.path.abspath(str(path))
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.%d.tmp" % (target, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return target


def _read_json_file(path):
    """-> (data, status, error)；status in ok / missing / invalid，不抛异常。"""
    if not os.path.isfile(path):
        return None, "missing", "文件不存在"
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeError) as exc:
        return None, "invalid", "读取失败：%s" % exc
    try:
        return json.loads(text), "ok", ""
    except (ValueError, RecursionError) as exc:
        return None, "invalid", "不是合法 JSON：%s" % exc


# ---------------------------------------------------------------- 路径与来源清点
def _resolve(work="work", film=None, review_dir=None, out=None):
    work_abs = os.path.abspath(str(work or "work"))
    root = os.path.dirname(work_abs)
    review_abs = os.path.abspath(str(review_dir)) if review_dir else os.path.join(work_abs, "review")
    film_abs = os.path.abspath(str(film)) if film else os.path.join(root, "film.json")
    out_abs = os.path.abspath(str(out)) if out else ""
    return {"work": work_abs, "root": root, "review": review_abs,
            "film": film_abs, "out": out_abs}


def _precheck_path(paths):
    root = paths["root"]
    for cand in (os.path.join(root, "precheck.json"),
                 os.path.join(paths["work"], "precheck.json")):
        if os.path.isfile(cand):
            return cand
    return os.path.join(root, "precheck.json")


def _qc_report_path(paths):
    root = paths["root"]
    if paths.get("out"):
        return os.path.join(os.path.dirname(paths["out"]), "QC-REPORT.md")
    cands = []
    meta_path = os.path.join(paths["review"], "_source.json")
    meta, status, _err = _read_json_file(meta_path)
    if status == "ok" and isinstance(meta, dict) and isinstance(meta.get("mp4"), str) and meta["mp4"]:
        mp4 = meta["mp4"]
        if not os.path.isabs(mp4):
            mp4 = os.path.join(paths["review"], mp4)
        cands.append(os.path.join(os.path.dirname(os.path.abspath(mp4)), "QC-REPORT.md"))
    cands += [os.path.join(root, "out", "QC-REPORT.md"),
              os.path.join(paths["work"], "QC-REPORT.md")]
    for cand in cands:
        if os.path.isfile(cand):
            return cand
    return cands[0]


def _inventory(paths):
    """清点所有证据源（含实际存在的帧文件）；-> (公开 sources, id->绝对路径)。"""
    root = paths["root"]
    review = paths["review"]
    fixed = [
        ("timeline", "json", os.path.join(paths["work"], "timeline.json")),
        ("gates", "json", os.path.join(paths["work"], "gates.json")),
        ("deep", "json", os.path.join(paths["work"], "qa", "deep.json")),
        ("text_layout", "json", os.path.join(paths["work"], "qa", "text_layout.json")),
        ("precheck", "json", _precheck_path(paths)),
        ("qc_report", "markdown", _qc_report_path(paths)),
        ("packet", "json", os.path.join(review, "packet.json")),
        ("source_meta", "json", os.path.join(review, "_source.json")),
        ("film", "json", paths["film"]),
        ("sheet", "image", os.path.join(review, "_sheet.png")),
    ]
    fdir = os.path.join(review, "frames")
    frame_names = []
    if os.path.isdir(fdir):
        try:
            frame_names = sorted(n for n in os.listdir(fdir)
                                 if n.lower().endswith(_FRAME_EXTS)
                                 and os.path.isfile(os.path.join(fdir, n)))
        except OSError:
            frame_names = []
    entries = [(sid, role, abspath) for sid, role, abspath in fixed]
    for name in frame_names[:MAX_MATCH_FILES]:
        entries.append(("frame:" + name, "image", os.path.join(fdir, name)))
    sources = []
    abs_map = {}
    for sid, role, abspath in entries:
        present = os.path.isfile(abspath)
        size = None
        sha = None
        if present:
            try:
                size = int(os.stat(abspath).st_size)
            except OSError:
                size = None
            sha = _sha256_file(abspath)
        sources.append({"id": sid, "role": role, "path": _rel(abspath, root),
                        "present": bool(present), "bytes": size, "sha256": sha})
        abs_map[sid] = abspath
    return sources, abs_map


def _fingerprint(sources):
    items = [[s.get("id"), s.get("role"), s.get("path"), bool(s.get("present")),
              s.get("bytes"), s.get("sha256")] for s in sources]
    payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _snapshot_digest(snapshot):
    """EVIDENCE.json 内容自校验摘要：除 snapshotSha256 自身外的全部字段规范化后 sha256。"""
    payload = dict((k, v) for k, v in (snapshot or {}).items() if k != "snapshotSha256")
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _changed_sources(stored, current):
    old = dict((s.get("id"), s) for s in stored if isinstance(s, dict))
    new = dict((s.get("id"), s) for s in current if isinstance(s, dict))

    def sig(row):
        return (row.get("path"), bool(row.get("present")), row.get("bytes"), row.get("sha256"))

    changed = []
    for sid in sorted(set(old) | set(new)):
        if sid not in old or sid not in new or sig(old[sid]) != sig(new[sid]):
            changed.append(sid)
    return changed


def _mp4_state(paths):
    """把 _source.json 登记的成片 size/mtime 与当前 mp4 对账。-> {hints, changed, status}。"""
    meta, status, err = _read_json_file(os.path.join(paths["review"], "_source.json"))
    if status == "missing":
        return {"hints": ["缺少 _source.json：无法核对验收帧对应哪一版成片"],
                "changed": False, "status": "missing"}
    if status != "ok" or not isinstance(meta, dict):
        return {"hints": ["_source.json 读不了（%s）：无法核对验收帧对应哪一版成片" % (err or "不是对象")],
                "changed": False, "status": "failed"}
    mp4 = meta.get("mp4")
    if not isinstance(mp4, str) or not mp4.strip():
        return {"hints": ["_source.json 缺 mp4 字段：无法核对验收帧对应哪一版成片"],
                "changed": True, "status": "failed"}
    if not os.path.isabs(mp4):
        mp4 = os.path.join(paths["review"], mp4)
    root = paths["root"]
    hints = []
    changed = False
    if not os.path.isfile(mp4):
        hints.append("成片不存在：%s（验收帧可能已过期）" % _rel(mp4, root))
        changed = True
    else:
        try:
            st = os.stat(mp4)
        except OSError as exc:
            hints.append("成片状态读不了（%s）：无法核对验收帧版本" % exc)
            changed = True
        else:
            rec_size = meta.get("size")
            rec_mtime = meta.get("mtime")
            if isinstance(rec_size, (int, float)) and not isinstance(rec_size, bool) and int(st.st_size) != int(rec_size):
                hints.append("成片大小已变（登记 %s / 现在 %s）：验收帧对应旧版成片，需重跑 render.py --stage review"
                             % (int(rec_size), int(st.st_size)))
                changed = True
            if _finite(rec_mtime) and abs(round(float(st.st_mtime), 3) - float(rec_mtime)) > 0.0005:
                hints.append("成片修改时间已变（登记 %.3f / 现在 %.3f）：验收帧对应旧版成片，需重跑 render.py --stage review"
                             % (float(rec_mtime), round(float(st.st_mtime), 3)))
                changed = True
    return {"hints": hints, "changed": changed, "status": "ok"}


# ---------------------------------------------------------------- 文本定位
def _scene_at(scenes, at):
    """秒 -> 场景 id（段区间 [start,end)；片尾整点归最后一段，边界外返回 None）。"""
    if not _finite(at):
        return None
    t = float(at)
    for s in scenes or []:
        if s["start"] - 1e-9 <= t < s["end"] - 1e-9:
            return s["id"]
    if scenes and abs(t - scenes[-1]["end"]) <= 1e-6:
        return scenes[-1]["id"]
    return None


def _time_from_text(text):
    """从深检/版式提示文本里尽力找一个秒数（只认带 s / 秒 / t= / @ 的数字）。"""
    raw = str(text or "")
    for pattern in (r"t\s*=\s*([0-9]+(?:\.[0-9]+)?)",
                    r"@\s*([0-9]+(?:\.[0-9]+)?)",
                    r"([0-9]+(?:\.[0-9]+)?)\s*(?:s\b|秒)"):
        m = re.search(pattern, raw)
        if m:
            try:
                val = float(m.group(1))
            except ValueError:
                continue
            if math.isfinite(val):
                return round(val, 3)
    return None


def _locate_layout(text, scenes):
    """版式报告的多条消息形如 's2@4.20s ...'：能对上真实场景 id 才挂场景。"""
    raw = str(text or "")
    head = re.match(r"^([A-Za-z0-9_.-]+)@([0-9]+(?:\.[0-9]+)?)s(?:\s|$)", raw)
    if head:
        sid = head.group(1)
        if any(s["id"] == sid for s in scenes or []):
            return {"scene": sid, "at": round(float(head.group(2)), 3)}
    return {"scene": None, "at": _time_from_text(raw)}


def _row(source, level, code, message, scenes=None, scene=None, at=None, **extra):
    msg, clipped = _clip(message)
    at_val = round(float(at), 3) if _finite(at) else None
    scene_val = scene
    if scene_val is None and at_val is not None:
        scene_val = _scene_at(scenes or [], at_val)
    row = {"source": source, "level": level, "code": code, "message": msg,
           "scene": scene_val, "at": at_val,
           "timecode": timecode(at_val) if at_val is not None else None}
    if clipped:
        row["truncated"] = True
    for key in sorted(extra):
        row[key] = extra[key]
    return row


def _push(raw, dropped, row):
    """每个 (source, level) 有上限；只把超限被拒绝的行计入 dropped，保证输出有界。

    dropped 记录的是「丢了多少条」，不是「尝试了多少条」。上限要按「已接受 + 已丢弃」
    计算：曾经把接受数也写进 dropped 导致未截断的工程被标成截断；只改写成只在超限时
    累加则 dropped.get(key) 恒为 0，上限永远不会触发（大批量会一路到全局 MAX_EVIDENCE）。
    """
    key = (row["source"], row["level"])
    accepted = sum(1 for r in raw if r["source"] == row["source"] and r["level"] == row["level"])
    if accepted + dropped.get(key, 0) >= MAX_PER_SOURCE_LEVEL:
        dropped[key] = dropped.get(key, 0) + 1
        return False
    raw.append(row)
    return True


# ---------------------------------------------------------------- 提取器
def _timeline(frame_names, tl_data, tl_status, tl_err, raw, dropped, truncated):
    """timeline -> scene_rows + marks_by_index + meta。失败也返回结构，不抛。"""
    out = {"scene_rows": [], "marks_all": [], "marks_ok": False,
           "timeline_ok": False, "detail": ""}
    if tl_status != "ok":
        level = "skipped" if tl_status == "missing" else "error"
        code = "MISSING_SOURCE:timeline" if tl_status == "missing" else "EXTRACTION_FAILED:timeline"
        msg = ("没有 timeline.json：场景/时间码/验收帧映射无证据（skipped != 通过）" if tl_status == "missing"
               else "timeline.json 读不了：%s" % tl_err)
        _push(raw, dropped, _row("timeline", level, code, msg, scenes=[]))
        return out
    if not isinstance(tl_data, dict) or not isinstance(tl_data.get("scenes"), list):
        _push(raw, dropped, _row("timeline", "error", "EXTRACTION_FAILED:timeline",
                                 "timeline.json 顶层必须是对象且含 scenes 数组", scenes=[]))
        return out
    raw_scenes = tl_data["scenes"]
    if len(raw_scenes) > MAX_SCENES:
        truncated["scenes"] = True
    for i, sc in enumerate(raw_scenes[:MAX_SCENES]):
        bad = None
        if not isinstance(sc, dict):
            bad = "不是对象"
        else:
            sid = sc.get("id")
            if isinstance(sid, bool) or not isinstance(sid, (str, int)) or not str(sid).strip():
                bad = "缺 id"
            else:
                start, end = sc.get("start"), sc.get("end")
                if not _finite(start) or not _finite(end) or float(end) < float(start):
                    bad = "start/end 缺失、非数字或倒挂"
        if bad:
            _push(raw, dropped, _row("timeline", "warning", "INVALID_SCENE:%d" % i,
                                     "timeline.scenes[%d] %s，已跳过（不猜时间）" % (i, bad), scenes=out["scene_rows"]))
            continue
        start_f, end_f = float(sc["start"]), float(sc["end"])
        out["scene_rows"].append({
            "id": str(sc["id"]).strip(), "index": i,
            "start": round(start_f, 3), "end": round(end_f, 3),
            "dur": round(end_f - start_f, 3), "timecode": timecode(start_f),
            "marks": [], "frames": [],
        })
    if not out["scene_rows"]:
        _push(raw, dropped, _row("timeline", "skipped", "TIMELINE_EMPTY",
                                 "timeline.json 里没有可用的 scenes：场景/时间码无证据", scenes=[]))
        return out
    out["timeline_ok"] = True
    out["detail"] = "%d 段" % len(out["scene_rows"])
    try:
        import reviewkit as RK
        rk = RK.review_marks(tl_data)
        marks = rk.get("marks") if isinstance(rk, dict) else None
        if not isinstance(marks, list):
            raise ValueError("reviewkit.review_marks 返回结构不对")
        out["marks_all"] = [m for m in marks if isinstance(m, dict)]
        out["marks_ok"] = True
    except Exception as exc:                             # noqa: BLE001
        _push(raw, dropped, _row("timeline", "error", "EXTRACTION_FAILED:review_marks",
                                 "验收帧号映射失败（reviewkit.review_marks）：%s: %s"
                                 % (type(exc).__name__, exc), scenes=out["scene_rows"]))
    return out


def _match_frame(frame_names, index, sid, kind, sec):
    """按 render.st_review 的命名规则找**实际存在**的帧文件；找不到返回 None。"""
    prefix = "%02d_" % index
    cands = [n for n in frame_names if n.startswith(prefix) and ("_%s_" % kind) in n]
    if not cands:
        return None
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(sid))
    try:
        exact = "%02d_%s_%s_%05.2fs.png" % (index, safe, kind, float(sec))
    except (TypeError, ValueError):
        exact = ""
    if exact in frame_names:
        return exact
    return sorted(cands)[0]


def _attach_frames(tl, frame_names, paths, raw, dropped):
    root = paths["root"]
    review = paths["review"]
    scene_rows = tl["scene_rows"]
    marks_by_index = {}
    for i, m in enumerate(tl["marks_all"]):
        idx = m.get("index", i)
        try:
            marks_by_index[int(idx)] = m
        except (TypeError, ValueError):
            marks_by_index[i] = m
    fps = None
    try:
        for m in tl["marks_all"]:
            if m.get("enter_s") is not None and m.get("enter") is not None and float(m["enter"]) > 0:
                fps = float(m["enter"]) / float(m["enter_s"])
                break
    except (TypeError, ValueError, ZeroDivisionError):
        fps = None
    seen = set()
    for scene in scene_rows:
        idx = scene["index"]
        m = marks_by_index.get(idx)
        if not m:
            continue
        for kind in ("enter", "settle"):
            frame_no = m.get(kind)
            sec = m.get(kind + "_s")
            if sec is None and _finite(frame_no) and fps:
                sec = float(frame_no) / fps
            if not _finite(sec):
                continue
            sec_f = round(float(sec), 3)
            name = _match_frame(frame_names, idx, scene["id"], kind, sec_f)
            mark = {"kind": kind,
                    "frame": int(frame_no) if _finite(frame_no) else None,
                    "sec": sec_f, "timecode": timecode(sec_f),
                    "path": None, "exists": False}
            if name:
                rel = _rel(os.path.join(review, "frames", name), root)
                mark["path"] = rel
                mark["exists"] = True
                scene["frames"].append({"path": rel, "kind": kind,
                                        "frame": mark["frame"], "sec": sec_f})
                seen.add(name)
            scene["marks"].append(mark)
    unmatched = [n for n in frame_names if n not in seen]
    sheet_exists = os.path.isfile(os.path.join(review, "_sheet.png"))
    sheet_rel = _rel(os.path.join(review, "_sheet.png"), root) if sheet_exists else None
    expected = len(tl["marks_all"]) * 2
    found = len(seen)
    if not frame_names and not sheet_exists:
        vstatus = "missing"
    elif expected > 0 and found >= expected and sheet_exists:
        vstatus = "ready"
    else:
        vstatus = "partial"
    visual = {
        "available": bool(frame_names or sheet_exists),
        "status": vstatus,
        "expectedFrames": expected,
        "foundFrames": found,
        "frameFiles": len(frame_names),
        "sheet": {"path": sheet_rel, "exists": bool(sheet_exists)},
        "unmatched": [_rel(os.path.join(review, "frames", n), root) for n in unmatched[:10]],
        "unmatchedCount": len(unmatched),
    }
    if expected > 0 and found < expected:
        _push(raw, dropped, _row("review", "skipped", "VISUAL_FRAMES_MISSING",
                                 "逐镜验收帧只找到 %d/%d 张（缺 %d）：缺的帧不能当作已验证"
                                 % (found, expected, expected - found), scenes=scene_rows))
    if not frame_names and not sheet_exists:
        _push(raw, dropped, _row("review", "skipped", "VISUAL_EVIDENCE_UNAVAILABLE",
                                 "没有逐镜验收帧与 _sheet.png：无视觉证据，视觉项无法验证（skipped != 通过）",
                                 scenes=scene_rows))
    if not sheet_exists:
        _push(raw, dropped, _row("review", "skipped", "VISUAL_SHEET_MISSING",
                                 "缺少 _sheet.png：联系表不可用（不伪造路径）", scenes=scene_rows))
    if unmatched:
        _push(raw, dropped, _row("review", "warning", "UNMATCHED_REVIEW_FRAMES",
                                 "有 %d 张验收帧没有对上当前帧号（可能来自旧版）：%s"
                                 % (len(unmatched), "、".join(unmatched[:4])), scenes=scene_rows))
    return visual


def _extract_plain_list(source, code, items, level, raw, dropped, scenes, locate=None):
    for item in items or []:
        msg = _as_message(item)
        loc = locate(msg) if locate else {}
        _push(raw, dropped, _row(source, level, code, msg,
                                 scenes=scenes, scene=loc.get("scene"), at=loc.get("at")))


def _extract_gates(data, raw, dropped, scenes):
    """-> (gate_counts, gate_rows, gates_hash)；结构不对抛 ValueError。"""
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("gates.json 顶层必须是对象且含 items 数组")
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    rows = []
    for item in data["items"]:
        if not isinstance(item, dict):
            _push(raw, dropped, _row("gates", "warning", "INVALID_GATE_ITEM",
                                     "gates.json 有非对象条目，无法判定：%r" % (str(item)[:80],), scenes=scenes))
            continue
        gid = str(item.get("id") or "?").strip() or "?"
        gtitle = str(item.get("title") or "").strip()
        st = str(item.get("status") or "?").strip()
        detail, _clipped = _clip(item.get("detail") or "", 180)
        if st not in counts:
            _push(raw, dropped, _row("gates", "warning", "GATE_STATUS_UNKNOWN:" + gid,
                                     "门禁 %s 的 status=%r 不认识（不是 pass/fail/skipped）" % (gid, st),
                                     scenes=scenes))
            continue
        counts[st] += 1
        if st == "pass":
            continue
        if len(rows) < MAX_GATES:
            rows.append({"id": gid, "status": st, "title": gtitle, "detail": detail})
        level = "error" if st == "fail" else "skipped"
        code = ("GATE_FAIL:" if st == "fail" else "GATE_SKIPPED:") + gid
        _push(raw, dropped, _row("gates", level, code,
                                 "%s %s：%s" % (gid, gtitle, detail or "（无说明）"), scenes=scenes))
    ch = data.get("contentHash")
    return counts, rows, (ch if isinstance(ch, str) else "")


def _extract_text_layout(data, raw, dropped, scenes):
    if not isinstance(data, dict):
        raise ValueError("text_layout.json 顶层必须是对象")
    groups = (("errors", "error", "text_layout.error"),
              ("warnings", "warning", "text_layout.warning"),
              ("skipped", "skipped", "text_layout.skipped"),
              ("failed", "skipped", "text_layout.failed"))
    if not any(k in data for k, _l, _c in groups):
        raise ValueError("text_layout.json 没有 errors/warnings/skipped/failed 字段")
    summary = []
    for key, level, code in groups:
        items = data.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            raise ValueError("text_layout.json 的 %s 不是数组" % key)
        summary.append("%s %d" % (key, len(items)))
        if key != "failed":
            _extract_plain_list("text_layout", code, items, level, raw, dropped, scenes,
                                locate=lambda msg: _locate_layout(msg, scenes))
        if key == "failed":
            for item in items:
                _push(raw, dropped, _row("text_layout", "skipped", "text_layout.failed",
                                         "版式采集失败，这些段没有查成：%s" % _as_message(item), scenes=scenes))
    return " / ".join(summary)


# ---------------------------------------------------------------- 收集
def collect(work="work", film=None, review_dir=None, out=None):
    """只读扫描项目产物 -> 证据包快照 dict（不写盘）。任何单个源坏了都不会让整体崩。"""
    paths = _resolve(work, film, review_dir, out)
    root = paths["root"]
    sources, abs_map = _inventory(paths)
    fp = _fingerprint(sources)
    raw = []
    dropped = {}
    extractors = []
    truncated = {"scenes": False}

    tl_data, tl_status, tl_err = _read_json_file(abs_map.get("timeline", ""))
    tl = _timeline(None, tl_data, tl_status, tl_err, raw, dropped, truncated)
    scene_rows = tl["scene_rows"]
    frame_names = [sid[6:] for sid in abs_map if sid.startswith("frame:")]
    if tl["timeline_ok"]:
        extractors.append({"id": "timeline", "status": "ok", "detail": tl["detail"]})
        extractors.append({"id": "review_marks",
                           "status": "ok" if tl["marks_ok"] else "failed",
                           "detail": ("%d 个验收帧号" % len(tl["marks_all"])) if tl["marks_ok"]
                           else "验收帧号映射失败（见 evidence: EXTRACTION_FAILED:review_marks）"})
    else:
        extractors.append({"id": "timeline", "status": "skipped" if tl_status == "missing" else "failed",
                           "detail": tl_err or "timeline 不可用"})
        if tl_status == "ok":
            extractors.append({"id": "review_marks", "status": "skipped",
                               "detail": "timeline 结构不合法，未计算验收帧号"})
    visual = _attach_frames(tl, frame_names, paths, raw, dropped)

    # ---- packet / film：标题、内容指纹、预期帧数、帧来源 ----
    title = ""
    packet_hash = ""
    pdata, pstatus, perr = _read_json_file(abs_map.get("packet", ""))
    if pstatus == "ok" and isinstance(pdata, dict):
        title = str(pdata.get("title") or "")
        packet_hash = str(pdata.get("contentHash") or "")
        if pdata.get("frameSource"):
            visual["frameSource"] = str(pdata.get("frameSource"))
        declared = pdata.get("reviewFrameCount")
        if _finite(declared) and _finite(visual["expectedFrames"]) and visual["expectedFrames"] > 0:
            if int(declared) != int(visual["expectedFrames"]):
                _push(raw, dropped, _row("review", "warning", "PACKET_FRAME_COUNT_MISMATCH",
                                         "packet.json 声明 %s 张验收帧，按当前 timeline 应为 %d 张：评审包可能不是同一版"
                                         % (int(declared), int(visual["expectedFrames"])), scenes=scene_rows))
        extractors.append({"id": "packet", "status": "ok", "detail": "已索引（标题/内容指纹/预期帧数）"})
    elif pstatus == "missing":
        extractors.append({"id": "packet", "status": "skipped", "detail": "packet.json 不存在"})
    else:
        extractors.append({"id": "packet", "status": "failed",
                           "detail": perr if pstatus != "ok" else "packet.json 顶层不是对象"})
        _push(raw, dropped, _row("review", "error", "EXTRACTION_FAILED:packet",
                                 "packet.json 读不了：%s" % (perr or "顶层不是对象"), scenes=scene_rows))
    if not title:
        fdata, fstatus, _ferr = _read_json_file(abs_map.get("film", ""))
        if fstatus == "ok" and isinstance(fdata, dict):
            title = str(fdata.get("title") or "")

    # ---- gates.json ----
    gdata, gstatus, gerr = _read_json_file(abs_map.get("gates", ""))
    gate_counts = {"pass": 0, "fail": 0, "skipped": 0}
    gate_rows = []
    gates_hash = ""
    gates_ok = False
    if gstatus == "ok":
        try:
            gate_counts, gate_rows, gates_hash = _extract_gates(gdata, raw, dropped, scene_rows)
            gates_ok = True
            extractors.append({"id": "gates", "status": "ok",
                               "detail": "pass %d / fail %d / skipped %d" % (gate_counts["pass"], gate_counts["fail"], gate_counts["skipped"])})
        except ValueError as exc:
            extractors.append({"id": "gates", "status": "failed", "detail": str(exc)})
            _push(raw, dropped, _row("gates", "error", "EXTRACTION_FAILED:gates",
                                     "gates.json 结构不合法：%s" % exc, scenes=scene_rows))
    elif gstatus == "missing":
        extractors.append({"id": "gates", "status": "skipped", "detail": "gates.json 不存在"})
        _push(raw, dropped, _row("gates", "skipped", "MISSING_SOURCE:gates",
                                 "没有 gates.json：机器门禁证据缺失（skipped != 通过）", scenes=scene_rows))
    else:
        extractors.append({"id": "gates", "status": "failed", "detail": gerr})
        _push(raw, dropped, _row("gates", "error", "EXTRACTION_FAILED:gates",
                                 "gates.json 读不了：%s" % gerr, scenes=scene_rows))

    # ---- deep.json ----
    ddata, dstatus, derr = _read_json_file(abs_map.get("deep", ""))
    if dstatus == "ok":
        try:
            if not isinstance(ddata, dict):
                raise ValueError("deep.json 顶层不是对象")
            if not any(k in ddata for k in ("errors", "warnings")):
                raise ValueError("deep.json 缺 errors/warnings 字段")
            errs = ddata.get("errors") if ddata.get("errors") is not None else []
            warns = ddata.get("warnings") if ddata.get("warnings") is not None else []
            if not isinstance(errs, list) or not isinstance(warns, list):
                raise ValueError("deep.json 的 errors/warnings 不是数组")
            _extract_plain_list("deep", "deep.error", errs, "error", raw, dropped, scene_rows,
                                locate=lambda msg: {"at": _time_from_text(msg)})
            _extract_plain_list("deep", "deep.warning", warns, "warning", raw, dropped, scene_rows,
                                locate=lambda msg: {"at": _time_from_text(msg)})
            extractors.append({"id": "deep", "status": "ok",
                               "detail": "errors %d / warnings %d / flicker %d / black_windows %d / sync %d"
                               % (len(errs), len(warns),
                                  len(ddata.get("flicker") or []) if isinstance(ddata.get("flicker"), list) else 0,
                                  len(ddata.get("black_windows") or []) if isinstance(ddata.get("black_windows"), list) else 0,
                                  len(ddata.get("sync") or []) if isinstance(ddata.get("sync"), list) else 0)})
        except ValueError as exc:
            extractors.append({"id": "deep", "status": "failed", "detail": str(exc)})
            _push(raw, dropped, _row("deep", "error", "EXTRACTION_FAILED:deep",
                                     "qa/deep.json 结构不合法：%s" % exc, scenes=scene_rows))
    elif dstatus == "missing":
        extractors.append({"id": "deep", "status": "skipped", "detail": "qa/deep.json 不存在"})
        _push(raw, dropped, _row("deep", "skipped", "MISSING_SOURCE:deep",
                                 "没有 work/qa/deep.json：帧级深检证据缺失（skipped != 通过）", scenes=scene_rows))
    else:
        extractors.append({"id": "deep", "status": "failed", "detail": derr})
        _push(raw, dropped, _row("deep", "error", "EXTRACTION_FAILED:deep",
                                 "qa/deep.json 读不了：%s" % derr, scenes=scene_rows))

    # ---- qa/text_layout.json ----
    tdata, tstatus, terr = _read_json_file(abs_map.get("text_layout", ""))
    if tstatus == "ok":
        try:
            detail = _extract_text_layout(tdata, raw, dropped, scene_rows)
            extractors.append({"id": "text_layout", "status": "ok", "detail": detail or "没有可提取项"})
        except ValueError as exc:
            extractors.append({"id": "text_layout", "status": "failed", "detail": str(exc)})
            _push(raw, dropped, _row("text_layout", "error", "EXTRACTION_FAILED:text_layout",
                                     "qa/text_layout.json 结构不合法：%s" % exc, scenes=scene_rows))
    elif tstatus == "missing":
        extractors.append({"id": "text_layout", "status": "skipped", "detail": "qa/text_layout.json 不存在"})
        _push(raw, dropped, _row("text_layout", "skipped", "MISSING_SOURCE:text_layout",
                                 "没有 work/qa/text_layout.json：版式文字冲突证据缺失（skipped != 通过）", scenes=scene_rows))
    else:
        extractors.append({"id": "text_layout", "status": "failed", "detail": terr})
        _push(raw, dropped, _row("text_layout", "error", "EXTRACTION_FAILED:text_layout",
                                 "qa/text_layout.json 读不了：%s" % terr, scenes=scene_rows))

    # ---- precheck.json（可选）----
    pcdata, pcstatus, pcerr = _read_json_file(abs_map.get("precheck", ""))
    if pcstatus == "ok":
        try:
            if not isinstance(pcdata, dict):
                raise ValueError("precheck.json 顶层不是对象")
            pc_errs = pcdata.get("errors") if pcdata.get("errors") is not None else []
            pc_warns = pcdata.get("warnings") if pcdata.get("warnings") is not None else []
            if not isinstance(pc_errs, list) or not isinstance(pc_warns, list):
                raise ValueError("precheck.json 的 errors/warnings 不是数组")
            _extract_plain_list("precheck", "precheck.error", pc_errs, "error", raw, dropped, scene_rows)
            _extract_plain_list("precheck", "precheck.warning", pc_warns, "warning", raw, dropped, scene_rows)
            if pcdata.get("ok") is False and not pc_errs:
                _push(raw, dropped, _row("precheck", "error", "precheck.not_ok",
                                         "precheck.json 自报 ok=false（清单自身不合格，原文没有 errors）", scenes=scene_rows))
            extractors.append({"id": "precheck", "status": "ok",
                               "detail": "errors %d / warnings %d" % (len(pc_errs), len(pc_warns))})
        except ValueError as exc:
            extractors.append({"id": "precheck", "status": "failed", "detail": str(exc)})
            _push(raw, dropped, _row("precheck", "error", "EXTRACTION_FAILED:precheck", str(exc), scenes=scene_rows))
    elif pcstatus == "missing":
        extractors.append({"id": "precheck", "status": "skipped", "detail": "precheck.json 不存在"})
    else:
        extractors.append({"id": "precheck", "status": "failed", "detail": pcerr})
        _push(raw, dropped, _row("precheck", "error", "EXTRACTION_FAILED:precheck",
                                 "precheck.json 读不了：%s" % pcerr, scenes=scene_rows))

    # ---- QC-REPORT.md：只索引 + 必要的兜底摘录 ----
    qc_abs = abs_map.get("qc_report", "")
    if os.path.isfile(qc_abs):
        try:
            with open(qc_abs, encoding="utf-8", errors="replace") as fh:
                text = fh.read(4000000)
        except OSError as exc:
            extractors.append({"id": "qc_report", "status": "failed", "detail": str(exc)})
            _push(raw, dropped, _row("qc_report", "error", "EXTRACTION_FAILED:qc_report",
                                     "QC-REPORT.md 读不了：%s" % exc, scenes=scene_rows))
        else:
            extra_n = 0
            if not gates_ok:
                in_matrix = False
                for line in text.splitlines():
                    if line.startswith("## "):
                        in_matrix = "门禁矩阵" in line
                        continue
                    if not in_matrix:
                        continue
                    m = re.match(r"^\|\s*`([^`]+)`\s*\|(.+?)\|\s*\*\*(fail|skipped)\*\*\s*\|(.*)\|\s*$", line)
                    if not m:
                        continue
                    gid, gtitle, st, detail = [x.strip() for x in m.groups()]
                    level = "error" if st == "fail" else "skipped"
                    if _push(raw, dropped, _row("qc_report", level, "QC_GATE_" + st.upper() + ":" + gid,
                                                "%s %s：%s" % (gid, gtitle, detail), scenes=scene_rows)):
                        extra_n += 1
            in_bypass = False
            for line in text.splitlines():
                if line.startswith("## "):
                    in_bypass = "绕过的门禁" in line
                    continue
                if in_bypass and line.startswith("- "):
                    if _push(raw, dropped, _row("qc_report", "warning", "qc.bypassed",
                                                "QC 报告登记了绕过的门禁：" + line[2:], scenes=scene_rows)):
                        extra_n += 1
            extractors.append({"id": "qc_report", "status": "ok",
                               "detail": ("已索引；兜底/额外摘录 %d 条" % extra_n) if extra_n
                               else "已索引（门禁以 gates.json 为准）"})
    else:
        extractors.append({"id": "qc_report", "status": "skipped", "detail": "QC-REPORT.md 不存在"})

    # ---- source_meta / 成片对账 ----
    mp = _mp4_state(paths)
    extractors.append({"id": "source_meta", "status": mp["status"],
                       "detail": "已成片指纹绑定" if mp["status"] == "ok" and not mp["changed"]
                       else ("已读取；%s" % "；".join(mp["hints"]) if mp["hints"] else "已读取")})
    if mp["changed"]:
        for hint in mp["hints"][:4]:
            _push(raw, dropped, _row("source_meta", "warning", "STALE_SOURCE:mp4", hint, scenes=scene_rows))

    # ---- 内容指纹对账 ----
    content_hash = gates_hash or packet_hash
    if gates_hash and packet_hash and gates_hash != packet_hash:
        _push(raw, dropped, _row("gates", "error", "CONTENT_HASH_MISMATCH",
                                 "gates.json 内容指纹 %s 与 packet.json 的内容指纹 %s 不一致：门禁快照与评审包不是同一版"
                                 % (gates_hash[:16], packet_hash[:16]), scenes=scene_rows))

    # ---- 截断到总上限、编号 ----
    kept = raw[:MAX_EVIDENCE]
    overflow = len(raw) - len(kept)
    if overflow > 0:
        dropped[("_global", "overflow")] = dropped.get(("_global", "overflow"), 0) + overflow
    rows = []
    for i, r in enumerate(kept, 1):
        row = {"id": "EV-%04d" % i}
        row.update(r)
        rows.append(row)
    counts = {"error": 0, "warning": 0, "skipped": 0, "total": len(rows)}
    for r in rows:
        counts[r["level"]] = counts.get(r["level"], 0) + 1
    by_source = {}
    for (src, _lvl), n in dropped.items():
        by_source[src] = by_source.get(src, 0) + n
    truncated["evidence"] = bool(dropped)
    truncated["dropped"] = by_source

    ok_ids = set(e["id"] for e in extractors if e["status"] == "ok")
    failed = any(e["status"] == "failed" for e in extractors)
    mismatch = any(r["code"] == "CONTENT_HASH_MISMATCH" for r in rows)
    has_evidence = bool(scene_rows or visual["available"]
                        or any(r["level"] in ("error", "warning") for r in rows)
                        or any(x in ok_ids for x in ("gates", "deep", "text_layout", "precheck", "qc_report")))
    ready = (bool(scene_rows) and not failed and not mismatch and not mp["changed"]
             and all(x in ok_ids for x in ("timeline", "gates", "deep", "text_layout", "source_meta"))
             and visual["status"] == "ready")
    if not has_evidence:
        state = "empty"
    elif ready:
        state = "ready"
    else:
        state = "partial"

    stale_hints = list(mp["hints"])
    if mismatch:
        stale_hints.append("gates.json 与 packet.json 的 contentHash 不一致：材料可能来自不同版本")
    if failed:
        hint = "有证据源提取失败：按 evidence 中的 EXTRACTION_FAILED 修好/重新生成源文件后重跑 evidencepack.py build"
    elif mismatch or mp["changed"]:
        hint = "材料与成片/评审包不一致：重跑 render.py --stage qa / review 刷新，再运行 evidencepack.py build"
    elif state == "empty":
        hint = "没有可用证据：先跑 render.py --stage qa 与 --stage review 产出 gates.json、qa/deep.json、qa/text_layout.json 与验收帧；不要当作已通过"
    elif visual["status"] != "ready":
        hint = "视觉证据不完整（逐镜验收帧 %d/%d，联系表%s）：重跑 render.py --stage review 补齐；不要当作视觉已验证" % (
            visual["foundFrames"], visual["expectedFrames"], "有" if visual["sheet"]["exists"] else "缺")
    elif state == "partial":
        hint = "证据不完整：补齐缺失/失败来源后再评；skipped 不等于通过"
    else:
        hint = "证据索引齐备：可按 --scene / --at 查询取证，再独立评审（证据齐备 ≠ 评审通过）"

    msg = ("证据包「%s」：%s；视觉证据 %s（验收帧 %d/%d，联系表%s）；门禁 pass %d / fail %d / skipped %d；"
           "证据 error %d / warning %d / skipped %d%s"
           % (title or "（未命名）", state, visual["status"], visual["foundFrames"], visual["expectedFrames"],
              "有" if visual["sheet"]["exists"] else "缺",
              gate_counts["pass"], gate_counts["fail"], gate_counts["skipped"],
              counts["error"], counts["warning"], counts["skipped"],
              "；部分明细已截断" if dropped else ""))
    msg, _ = _clip(msg, 400)

    snapshot = {
        "schema": SCHEMA, "kind": KIND, "generator": GENERATOR, "generatedAt": _now_iso(),
        "project": {"work": _rel(paths["work"], root), "reviewDir": _rel(paths["review"], root),
                    "film": _rel(paths["film"], root),
                    "qcReport": _rel(qc_abs, root) if os.path.isfile(qc_abs) else None},
        "title": title, "state": state, "complete": state == "ready",
        "fingerprint": fp, "contentHash": content_hash,
        "sources": sources, "extractors": extractors,
        "visual": visual, "scenes": scene_rows,
        "gates": gate_rows, "gateCounts": gate_counts,
        "evidence": rows, "counts": counts,
        "truncated": truncated,
        "stale": False, "staleHints": stale_hints,
        "message": msg, "hint": hint,
    }
    # 内容自校验：只有源文件指纹抓不到“EVIDENCE.json 自己被改”（源没变，stale 也会判 false）
    snapshot["snapshotSha256"] = _snapshot_digest(snapshot)
    return snapshot


# ---------------------------------------------------------------- 摘要 markdown
def render_summary(snapshot):
    s = snapshot or {}
    vis = s.get("visual") or {}
    gc = s.get("gateCounts") or {}
    cnt = s.get("counts") or {}
    lines = [
        "# 审片证据摘要 — %s" % (s.get("title") or "（未命名）"),
        "",
        "> 本文件由 `evidencepack.py build` 从现有产物整理生成；只读证据索引，不是评审结论，也不是通过凭据。",
        "",
        "| 项 | 值 |",
        "|---|---|",
        "| 状态 | **%s**%s |" % (s.get("state") or "?", "（skipped/缺失项不等于通过）" if s.get("state") != "ready" else ""),
        "| 生成时间 | %s |" % (s.get("generatedAt") or "-"),
        "| 证据指纹 | `%s` |" % (s.get("fingerprint") or "-"),
        "| 内容指纹 | `%s` |" % (s.get("contentHash") or "未提供"),
        "| 视觉证据 | %s · 验收帧 %s/%s · 联系表%s |" % (
            vis.get("status", "?"), vis.get("foundFrames", 0), vis.get("expectedFrames", 0),
            "`%s`" % vis["sheet"]["path"] if (vis.get("sheet") or {}).get("exists") else "缺"),
        "| 门禁 | pass %s · fail %s · skipped %s |" % (gc.get("pass", 0), gc.get("fail", 0), gc.get("skipped", 0)),
        "| 证据条目 | error %s · warning %s · skipped %s（共 %s） |" % (
            cnt.get("error", 0), cnt.get("warning", 0), cnt.get("skipped", 0), cnt.get("total", 0)),
        "",
        "- 摘要：%s" % (s.get("message") or "-"),
        "- 下一步：%s" % (s.get("hint") or "-"),
        "",
    ]
    hints = s.get("staleHints") or []
    if hints:
        lines += ["## 过期/绑定提示", ""] + ["- %s" % h for h in hints[:8]] + [""]
    missing = [e for e in (s.get("extractors") or []) if e.get("status") != "ok"]
    if missing:
        lines += ["## 没拿到/提取失败的来源", ""]
        lines += ["- `%s` [%s] %s" % (e.get("id"), e.get("status"), (e.get("detail") or "")[:160]) for e in missing[:16]]
        lines.append("")
    rows = s.get("evidence") or []
    if rows:
        lines += ["## 证据条目（前 24 条，按 error → warning → skipped 排序）", "",
                  "| id | 级别 | 来源 | 场景/时间 | 代码 | 内容 |", "|---|---|---|---|---|---|"]
        for r in rows[:24]:
            where = r.get("scene") or "-"
            if r.get("at") is not None:
                where = "%s @ %.2fs (%s)" % (where, float(r["at"]), r.get("timecode") or "")
            msg = str(r.get("message") or "").replace("|", "\\|").replace("\n", " ")
            lines.append("| %s | %s | %s | %s | `%s` | %s |" % (
                r.get("id"), r.get("level"), r.get("source"), where.replace("|", "\\|"), r.get("code"), msg[:180]))
        if len(rows) > 24:
            lines.append("")
            lines.append("（其余见 `EVIDENCE.json`；总条目 %d，已截断标记：%s）" % (len(rows), bool((s.get("truncated") or {}).get("evidence"))))
        lines.append("")
    scs = s.get("scenes") or []
    if scs:
        lines += ["## 场景与验收帧映射（`reviewkit.review_marks` 现算；路径只给实际存在的文件）", "",
                  "| # | 场景 | 起点 | 终点 | 验收帧 |", "|---|---|---|---|---|"]
        for sc in scs[:40]:
            marks = []
            for m in sc.get("marks") or []:
                marks.append("%s #%s @%.2fs -> %s" % (m.get("kind"), m.get("frame"), float(m.get("sec") or 0),
                                                      "`%s`" % m.get("path") if m.get("exists") else "缺（无证据）"))
            lines.append("| %s | %s | %s | %s | %s |" % (
                sc.get("index"), sc.get("id"), sc.get("timecode"), timecode(sc.get("end")) or "-",
                "；".join(marks) or "无（未取得帧号映射）"))
        if len(scs) > 40:
            lines.append("")
            lines.append("（仅列前 40 段，其余见 EVIDENCE.json；完整场景数 %d）" % len(scs))
        lines.append("")
    lines += ["## 机器可读", "",
              "完整索引（含源文件 sha256、全部有界证据条目与提取器状态）见同目录 `EVIDENCE.json`。",
              "按场景/时间查询：`python evidencepack.py query --work <work> --scene <id> --json` 或 `--at <秒>`。",
              ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- 写盘 / 查询
def build(work="work", film=None, review_dir=None, out=None):
    """collect + 写 EVIDENCE.json / EVIDENCE.md（原子写）-> 与 query 同形的结果。"""
    paths = _resolve(work, film, review_dir, out)
    snap = collect(work=work, film=film, review_dir=review_dir, out=out)
    review_abs = paths["review"]
    os.makedirs(review_abs, exist_ok=True)
    ev_path = os.path.join(review_abs, "EVIDENCE.json")
    md_path = os.path.join(review_abs, "EVIDENCE.md")
    _atomic_write_text(ev_path, json.dumps(snap, ensure_ascii=False, indent=1) + "\n")
    _atomic_write_text(md_path, render_summary(snap) + "\n")
    result = query(work=work, film=film, review_dir=review_dir, out=out)
    result["written"] = {"json": _rel(ev_path, paths["root"]), "markdown": _rel(md_path, paths["root"])}
    return result


def _blank_result(paths, state, message, hint):
    return {
        "schema": SCHEMA, "kind": KIND, "ok": False, "state": state, "stale": state == "stale",
        "fingerprint": None, "generatedAt": None, "changedSources": [],
        "query": {"scene": None, "at": None, "matched": False, "sceneId": None},
        "title": "", "visual": None, "scenes": [], "evidence": [], "gates": [],
        "gateCounts": {"pass": 0, "fail": 0, "skipped": 0}, "counts": {"error": 0, "warning": 0, "skipped": 0, "total": 0},
        "contentHash": "", "staleHints": [], "message": message, "hint": hint,
    }


def query(work="work", scene=None, at=None, film=None, review_dir=None, out=None):
    """读取 EVIDENCE.json 并按场景/时间切片；只读，过期时返回 state=stale 且 ok=False。"""
    paths = _resolve(work, film, review_dir, out)
    ev_path = os.path.join(paths["review"], "EVIDENCE.json")
    build_hint = "运行 python <SKILL_DIR>/scripts/evidencepack.py build --work %s --json" % work
    data, status, err = _read_json_file(ev_path)
    if status == "missing":
        return _blank_result(paths, "missing", "还没有 work/review/EVIDENCE.json：证据包尚未生成",
                             "先跑 " + build_hint)
    if status != "ok" or not isinstance(data, dict):
        return _blank_result(paths, "invalid", "EVIDENCE.json 读不了：%s" % (err or "顶层不是对象"),
                             "重新 " + build_hint)
    if data.get("schema") != SCHEMA or data.get("kind") != KIND:
        return _blank_result(paths, "invalid", "EVIDENCE.json 不是 evidencepack 的证据包（schema/kind 不匹配）",
                             "确认 --work/--review-dir 后重新 " + build_hint)
    if not isinstance(data.get("snapshotSha256"), str) or _snapshot_digest(data) != data.get("snapshotSha256"):
        return _blank_result(paths, "invalid", "EVIDENCE.json 内容自校验失败（文件被改动或损坏）",
                             "重新 " + build_hint)
    stored_sources = data.get("sources")
    if not isinstance(stored_sources, list) or _fingerprint(stored_sources) != data.get("fingerprint"):
        return _blank_result(paths, "invalid", "EVIDENCE.json 指纹自校验失败（文件被改动或损坏）",
                             "重新 " + build_hint)

    # 查询参数先校验（不合法是调用错误，不伪装成 stale）
    q_scene = None if scene is None or str(scene).strip() == "" else str(scene).strip()
    q_at = None
    if at is not None and str(at).strip() != "":
        try:
            q_at = float(at)
        except (TypeError, ValueError) as exc:
            raise ValueError("--at 必须是秒数（数字），收到 %r" % (at,)) from exc
        if not math.isfinite(q_at):
            raise ValueError("--at 必须是有限秒数，收到 %r" % (at,))

    snap = dict(data)
    current_sources, _abs = _inventory(paths)
    changed = _changed_sources(stored_sources, current_sources)
    mp = _mp4_state(paths)
    mp4_changed = bool(mp["changed"])
    stale = bool(changed) or mp4_changed
    snap["staleHints"] = list(mp["hints"])
    snap["changedSources"] = changed + (["mp4"] if mp4_changed else [])
    snap["stale"] = stale
    state = data.get("state") or "empty"
    if stale:
        state = "stale"
    snap["state"] = state
    snap["ok"] = bool(not stale and state in ("ready", "partial"))
    snap["hint"] = (("源产物或验收帧已变化（EVIDENCE.json 过期、changedSources 见 changedSources）：重新 " + build_hint)
                    if stale else (data.get("hint") or ""))
    snap["query"] = {"scene": q_scene, "at": q_at, "matched": True, "sceneId": None}
    if stale:
        snap["query"] = {"scene": q_scene, "at": q_at, "matched": False, "sceneId": None}
        snap["message"] = "证据包已过期：源文件/验收帧与生成时指纹不一致；下面内容仅供对照旧快照。原摘要：" + str(data.get("message") or "")
        return snap

    # ---- 按场景 / 时间切片 ----
    if q_scene is not None or q_at is not None:
        scenes = [s for s in (data.get("scenes") or []) if isinstance(s, dict)]
        target = None
        if q_scene is not None:
            for s in scenes:
                if s.get("id") == q_scene:
                    target = s
                    break
            if target is None:
                snap.update({"ok": False, "error": "QUERY_SCENE_NOT_FOUND", "scenes": [], "evidence": []})
                snap["query"] = {"scene": q_scene, "at": q_at, "matched": False, "sceneId": None}
                snap["hint"] = "未知场景 %r；可用场景 id：%s" % (q_scene, "、".join(str(s.get("id")) for s in scenes[:12]) or "（无）")
                snap["message"] = "查询无匹配：timeline 里没有场景 %r" % q_scene
                snap["counts"] = {"error": 0, "warning": 0, "skipped": 0, "total": 0}
                return snap
        if q_at is not None:
            hit = None
            for idx, s in enumerate(scenes):
                st, en = s.get("start"), s.get("end")
                if not _finite(st) or not _finite(en):
                    continue
                last = idx == len(scenes) - 1
                if float(st) - 1e-9 <= q_at < float(en) - 1e-9 or (last and abs(q_at - float(en)) <= 1e-6):
                    hit = s
                    break
            if hit is None:
                snap.update({"ok": False, "error": "QUERY_TIME_OUT_OF_RANGE", "scenes": [], "evidence": []})
                snap["query"] = {"scene": q_scene, "at": q_at, "matched": False, "sceneId": None}
                avail = [(s.get("start"), s.get("end")) for s in scenes if _finite(s.get("start")) and _finite(s.get("end"))]
                snap["hint"] = "时间 %.3fs 不在任何场景内；可用范围：%s" % (
                    q_at, ("%.3f–%.3fs" % (min(a for a, _b in avail), max(b for _a, b in avail))) if avail else "（无场景）")
                snap["message"] = "查询无匹配：%.3fs 不在 timeline 的任何场景内" % q_at
                snap["counts"] = {"error": 0, "warning": 0, "skipped": 0, "total": 0}
                return snap
            if target is not None and target.get("id") != hit.get("id"):
                snap.update({"ok": False, "error": "QUERY_TIME_NOT_IN_SCENE", "scenes": [], "evidence": []})
                snap["query"] = {"scene": q_scene, "at": q_at, "matched": False, "sceneId": target.get("id")}
                snap["hint"] = "%.3fs 属于场景 %s，不在所选场景 %s 内" % (q_at, hit.get("id"), target.get("id"))
                snap["message"] = "查询无匹配：--at 不在 --scene 的区间内"
                snap["counts"] = {"error": 0, "warning": 0, "skipped": 0, "total": 0}
                return snap
            target = target or hit
        tid = target.get("id")
        ev = [r for r in (data.get("evidence") or [])
              if isinstance(r, dict) and (r.get("scene") is None or r.get("scene") == tid)]
        cnt = {"error": 0, "warning": 0, "skipped": 0, "total": len(ev)}
        for r in ev:
            lv = r.get("level")
            if lv in cnt and lv != "total":
                cnt[lv] = cnt.get(lv, 0) + 1
        snap["scenes"] = [target]
        snap["evidence"] = ev
        snap["counts"] = cnt
        snap["query"] = {"scene": q_scene, "at": q_at, "matched": True, "sceneId": tid,
                         "start": target.get("start"), "end": target.get("end"),
                         "atTimecode": timecode(q_at) if q_at is not None else None}
        snap["message"] = "%s（切片：场景 %s%s，evidence %d 条；场景未标记的全局条目一并保留）" % (
            str(data.get("message") or ""), tid,
            " @ %.3fs" % q_at if q_at is not None else "", len(ev))
    return snap


# ---------------------------------------------------------------- 输出 / CLI
def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None or stream.isatty():
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                               # noqa: BLE001
            pass


def format_summary(result):
    r = result or {}
    lines = ["[evidencepack] %s（state=%s · ok=%s）" % (r.get("title") or "审片证据包", r.get("state"), r.get("ok"))]
    lines.append("  " + str(r.get("message") or ""))
    vis = r.get("visual") or {}
    if vis:
        lines.append("  视觉：%s，验收帧 %s/%s，联系表 %s" % (
            vis.get("status"), vis.get("foundFrames"), vis.get("expectedFrames"),
            (vis.get("sheet") or {}).get("path") or "缺"))
    gc = r.get("gateCounts") or {}
    lines.append("  门禁：pass %s / fail %s / skipped %s；证据 error %s / warning %s / skipped %s" % (
        gc.get("pass", 0), gc.get("fail", 0), gc.get("skipped", 0),
        (r.get("counts") or {}).get("error", 0), (r.get("counts") or {}).get("warning", 0),
        (r.get("counts") or {}).get("skipped", 0)))
    for row in (r.get("evidence") or [])[:10]:
        lines.append("  - [%s][%s] %s %s" % (row.get("level"), row.get("source"), row.get("code"), str(row.get("message") or "")[:150]))
    for h in (r.get("staleHints") or [])[:5]:
        lines.append("  ! " + str(h))
    if r.get("hint"):
        lines.append("  下一步：" + str(r.get("hint")))
    return "\n".join(lines)


def _emit(payload, as_json):
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    else:
        sys.stdout.write(format_summary(payload) + "\n")


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        prog="evidencepack.py",
        description="只读审片证据包：build 写 EVIDENCE.json/.md；query 按场景/时间取证据（纯 stdlib）",
        epilog="退出码：0 可用（ready/partial 且未过期）/ 1 不可用（missing/stale/invalid/empty/查询无匹配）/ 2 参数或写盘失败")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("build", "query"):
        p = sub.add_parser(name)
        p.add_argument("--work", default="work", help="中间产物目录（相对 cwd；默认 work）")
        p.add_argument("--film", default="", help="film.json 路径（默认 <work>/../film.json）")
        p.add_argument("--review-dir", default="", help="评审目录（默认 <work>/review）")
        p.add_argument("--out", default="", help="成片路径（用于定位同目录 QC-REPORT.md，可省）")
        p.add_argument("--json", action="store_true", dest="as_json", help="stdout 只输出 JSON")
        if name == "query":
            p.add_argument("--scene", default=None, help="只看该场景（timeline scenes[].id）")
            p.add_argument("--at", default=None, help="只看该秒所在的场景")
    args = ap.parse_args(argv)
    if args.cmd == "build":
        try:
            payload = build(work=args.work, film=args.film or None,
                            review_dir=args.review_dir or None, out=args.out or None)
        except (OSError, ValueError) as exc:
            err = _blank_result(_resolve(args.work), "invalid", "证据包写不出来：%s" % exc, "确认 --work/--review-dir 可写")
            err["error"] = "BUILD_FAILED"
            _emit(err, args.as_json)
            return 2
        _emit(payload, args.as_json)
        return 0 if payload.get("ok") else 1
    if args.cmd == "query":
        try:
            payload = query(work=args.work, scene=args.scene, at=args.at,
                            film=args.film or None, review_dir=args.review_dir or None,
                            out=args.out or None)
        except ValueError as exc:
            err = _blank_result(_resolve(args.work), "invalid", str(exc), "用法：query --work work [--scene <id>] [--at <秒>] --json")
            err["error"] = "INVALID_ARGUMENT"
            _emit(err, args.as_json)
            return 2
        _emit(payload, args.as_json)
        return 0 if payload.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
