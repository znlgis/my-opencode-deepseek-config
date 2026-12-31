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
# P0-6：证据协议/规则/评估器版本随输出落盘（评审判定可追溯到"当时按哪套口径"）。
# 改字段含义/清单口径时同时递增；只加字段不递增（兼容旧快照由 schema 检查兜底）。
PROTOCOL_VERSION = "1.0"
RULE_VERSION = "evidence-rules/2026-12"
EVALUATOR_VERSION = "evidencepack@1.2.0"
GENERATOR_VERSION = "1.2.0"

MAX_EVIDENCE = 100
MAX_SCENES = 300
MAX_GATES = 60
MAX_MSG = 300
MAX_PER_SOURCE_LEVEL = 20
MAX_MATCH_FILES = 3000
MAX_LOCATORS = 200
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
        # P1-1/P1-2/P0-6 追加：问题台账（定位式反馈）、人工覆盖层、降级账本、证据清单
        ("issues", "json", os.path.join(paths["work"], "issues.json")),
        ("overrides", "json", os.path.join(paths["work"], "overrides.json")),
        ("degradations", "json", os.path.join(paths["work"], "degradations.json")),
        ("review_manifest", "json", os.path.join(review, "MANIFEST.json")),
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
    # 可选上下文源（问题台账/人工覆盖/降级账本/评审清单）只进索引与 sources，不参与
    # 证据指纹与 stale 判定：它们会随评审过程增删（score 写 issues.json、用户调 overrides），
    # 把它们算进指纹会让"评分刚写台账 -> 证据立刻过期"与"改一条覆盖 -> 验收帧全判旧"。
    optional_ids = {"issues", "overrides", "degradations", "review_manifest"}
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
        row = {"id": sid, "role": role, "path": _rel(abspath, root),
               "present": bool(present), "bytes": size, "sha256": sha}
        if sid in optional_ids:
            row["optional"] = True
        sources.append(row)
        abs_map[sid] = abspath
    return sources, abs_map


def _fingerprint(sources):
    items = [[s.get("id"), s.get("role"), s.get("path"), bool(s.get("present")),
              s.get("bytes"), s.get("sha256")] for s in sources
             if isinstance(s, dict) and not s.get("optional")]
    payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _snapshot_digest(snapshot):
    """EVIDENCE.json 内容自校验摘要：除 snapshotSha256 自身外的全部字段规范化后 sha256。"""
    payload = dict((k, v) for k, v in (snapshot or {}).items() if k != "snapshotSha256")
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _changed_sources(stored, current):
    def _opt(s):
        return bool(s.get("optional"))
    old = dict((s.get("id"), s) for s in stored if isinstance(s, dict))
    new = dict((s.get("id"), s) for s in current if isinstance(s, dict))

    def sig(row):
        return (row.get("path"), bool(row.get("present")), row.get("bytes"), row.get("sha256"))

    changed = []
    for sid in sorted(set(old) | set(new)):
        if _opt(old.get(sid) or {}) or _opt(new.get(sid) or {}):
            continue    # 可选上下文源不参与 stale 判定（见 _inventory 注释）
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


# ---------------------------------------------------------------- 代次 / 清单 / 定位（P0-6 / P1-1）
def _source_meta(paths):
    meta, status, _err = _read_json_file(os.path.join(paths["review"], "_source.json"))
    return meta if status == "ok" and isinstance(meta, dict) else None


def _norm_rel(path):
    return str(path or "").replace("\\", "/").strip().lstrip("./").rstrip("/")


def _load_review_manifest(paths):
    """读 <review>/MANIFEST.json（P0-6 新增支持）。兼容三种 files 写法：

      * [{"path"|"file"|"dst": ..., "sha256": ..., "size"|"bytes": ...}, ...]
      * {"frames/xx.png": {"sha256": ..., "size": ...}, ...}
      * {"frames/xx.png": "<sha256>", ...}

    读不到/结构不对不抛异常：present=false/invalid=true，由调用方如实报（旧工程没有 manifest 是正常态）。
    """
    p = os.path.join(paths["review"], "MANIFEST.json")
    out = {"present": False, "path": _rel(p, paths["root"]), "valid": True,
           "generation": None, "contentHash": None, "ruleVersion": None,
           "files": {}, "count": 0, "invalid": False}
    if not os.path.isfile(p):
        return out
    out["present"] = True
    data, status, _err = _read_json_file(p)
    if status != "ok" or not isinstance(data, dict):
        out["valid"] = False
        out["invalid"] = True
        return out
    if data.get("generation") not in (None, ""):
        out["generation"] = str(data.get("generation"))
    for key in ("contentHash", "ruleVersion", "protocol"):
        if data.get(key) not in (None, ""):
            out[key if key != "protocol" else "protocol"] = str(data.get(key))
    rows = data.get("files")
    files = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = row.get("path") or row.get("file") or row.get("dst") or row.get("name")
            sha = row.get("sha256")
            size = row.get("size") if row.get("size") is not None else row.get("bytes")
            if not isinstance(name, str) or not isinstance(sha, str) or not re.match(r"^[0-9a-fA-F]{64}$", sha):
                out["valid"] = False
                continue
            files[_norm_rel(name)] = {"sha256": sha.lower(),
                                      "bytes": int(size) if _finite(size) else None}
    elif isinstance(rows, dict):
        for name, val in rows.items():
            if isinstance(val, dict) and isinstance(val.get("sha256"), str) and re.match(r"^[0-9a-fA-F]{64}$", val["sha256"]):
                size = val.get("size") if val.get("size") is not None else val.get("bytes")
                files[_norm_rel(name)] = {"sha256": val["sha256"].lower(),
                                          "bytes": int(size) if _finite(size) else None}
            elif isinstance(val, str) and re.match(r"^[0-9a-fA-F]{64}$", val):
                files[_norm_rel(name)] = {"sha256": val.lower(), "bytes": None}
            else:
                out["valid"] = False
    elif rows is not None:
        out["valid"] = False
    out["files"] = files
    out["count"] = len(files)
    return out


def _generation_token(paths, manifest):
    """证据"代次"：同一代 = 同一批验收帧（同一成片+齐套帧哈希）。

    优先级：_source.json.generation > MANIFEST.generation > 由成片登记 (mp4,size,mtime,frames)
    派生的 gen-<12hex>；三者都没有返回 None（不编造代次）。旧图审新内容 = 代次/哈希不一致，
    由 reviewloop 的绑定比对判 stale，而不是靠人看时间戳。
    """
    meta = _source_meta(paths) or {}
    if meta.get("generation") not in (None, ""):
        return str(meta.get("generation"))
    if manifest.get("present") and manifest.get("valid") and manifest.get("generation"):
        return str(manifest.get("generation"))
    core = [meta.get("mp4"), meta.get("size"), meta.get("mtime"), meta.get("frames")]
    if any(x is not None for x in core):
        raw = json.dumps(core, ensure_ascii=False, separators=(",", ":"))
        return "gen-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return None


def _frame_evidence(sources_by_id, name, generation):
    """按帧文件名附带 {sha256, bytes, generation}（来自本次实际清点，不另算一遍）。"""
    row = sources_by_id.get("frame:" + str(name)) if sources_by_id else None
    if not isinstance(row, dict):
        return {"sha256": None, "bytes": None, "generation": generation}
    return {"sha256": row.get("sha256"), "bytes": row.get("bytes"), "generation": generation}


def _manifest_mismatch(manifest, frame_names, sources_by_id):
    """MANIFEST 声明的帧文件与实际盘上内容对账（对不上的列进 mismatches，不猜）。"""
    mismatches = []
    if not manifest.get("present"):
        return mismatches
    if manifest.get("invalid"):
        return [{"path": manifest.get("path"), "reason": "manifest_invalid"}]
    files = manifest.get("files") or {}
    for name in frame_names[:MAX_MATCH_FILES]:
        src = sources_by_id.get("frame:" + name) or {}
        cands = [name, "frames/" + name, "review/frames/" + name]
        hit = None
        for c in cands:
            if c in files:
                hit = files[c]
                break
        if hit is None:
            continue
        if hit.get("sha256") != (src.get("sha256") or ""):
            mismatches.append({"path": name, "reason": "sha256",
                               "expected": hit.get("sha256"), "actual": src.get("sha256")})
        elif hit.get("bytes") is not None and hit.get("bytes") != src.get("bytes"):
            mismatches.append({"path": name, "reason": "bytes",
                               "expected": hit.get("bytes"), "actual": src.get("bytes")})
    return mismatches


_LOC_KEYS = ("sceneId", "frame", "at", "objectId", "bbox", "sourceRef", "expectedChange")


def normalize_locator(raw):
    """定位器归一化：兼容 camel/snake 写法；非法 bbox/数值返回 None 字段而不是猜。-> dict|None。"""
    if not isinstance(raw, dict):
        return None
    alias = {"sceneId": ("sceneId", "scene_id", "scene"),
             "frame": ("frame", "frameNo", "frame_no"),
             "at": ("at", "time", "sec", "seconds"),
             "objectId": ("objectId", "object_id", "object"),
             "bbox": ("bbox", "box", "rect"),
             "sourceRef": ("sourceRef", "source_ref", "ref", "source"),
             "expectedChange": ("expectedChange", "expected_change", "expected")}
    out = {}
    for key in _LOC_KEYS:
        val = None
        for name in alias[key]:
            if raw.get(name) is not None:
                val = raw.get(name)
                break
        if val is None:
            continue
        if key == "bbox":
            if isinstance(val, dict):
                try:
                    x0, y0 = float(val.get("x0", val.get("x", val.get("left")))), float(val.get("y0", val.get("y", val.get("top"))))
                    x1, y1 = float(val.get("x1", x0 + float(val.get("w", val.get("width", 0))))), float(val.get("y1", y0 + float(val.get("h", val.get("height", 0)))))
                    val = [x0, y0, x1, y1]
                except (TypeError, ValueError):
                    continue
            if not isinstance(val, (list, tuple)) or len(val) != 4 or not all(_finite(v) for v in val):
                continue
            x0, y0, x1, y1 = [float(v) for v in val]
            if x1 < x0:
                x0, x1 = x1, x0
            if y1 < y0:
                y0, y1 = y1, y0
            out[key] = [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]
        elif key == "frame":
            try:
                fr = float(val)
            except (TypeError, ValueError):
                continue
            if fr.is_integer() and fr >= 0:
                out[key] = int(fr)
        elif key == "at":
            if _finite(val) and float(val) >= 0:
                out[key] = round(float(val), 3)
        else:
            s = str(val).strip()
            if s:
                out[key] = s
    return out or None


def _extract_issues(data, content_hash, raw, dropped, scenes):
    """work/issues.json -> (issues[], locators[])。缺失返回 None（由调用方记 extractor）。"""
    if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
        raise ValueError("issues.json 顶层必须是对象且含 issues 数组")
    issues, locators = [], []
    total = len(data["issues"])
    for item in data["issues"]:
        if not isinstance(item, dict):
            continue
        iid = str(item.get("id") or "").strip()
        if not iid:
            continue
        loc = normalize_locator(item.get("locator"))
        if loc is None:
            # 没写 locator 的老问题：从 evidence 文本尽力取时间点/场景，仍可被 --at/--frame 查到
            at = _time_from_text(item.get("evidence"))
            if at is not None:
                loc = {"at": round(at, 3), "sceneId": _scene_at(scenes, at)}
        row_hash = item.get("contentHash") if isinstance(item.get("contentHash"), str) else ""
        stale = bool(row_hash and content_hash and row_hash != content_hash)
        row = {"id": iid, "severity": item.get("severity"), "status": item.get("status"),
               "owner_stage": item.get("owner_stage") or "",
               "evidence": _clip(item.get("evidence") or "", 240)[0],
               "locator": loc, "contentHash": row_hash, "stale": stale,
               "staleReason": "content_changed" if stale else ("" if not row_hash else None),
               "rootCauseId": item.get("root_cause_id") or item.get("rootCauseId") or None,
               "lastSeenRound": item.get("last_seen_round"), "openedRound": item.get("opened_round")}
        issues.append(row)
        if loc and len(locators) < MAX_LOCATORS:
            lrow = {"issueId": iid, "severity": row["severity"], "status": row["status"],
                    "stale": stale, "contentHash": row_hash}
            lrow.update(loc)
            if lrow.get("sceneId") is None and lrow.get("at") is not None:
                lrow["sceneId"] = _scene_at(scenes, lrow["at"])
            if lrow.get("at") is None and lrow.get("frame") is not None:
                # 没有 fps 不猜秒数；按 frame 查即可（旧实现这里遍历 scenes 但结果未使用，删掉死代码）
                lrow["at"] = None
            lrow["timecode"] = timecode(lrow.get("at")) if lrow.get("at") is not None else None
            lrow["issueEvidence"] = row["evidence"]
            locators.append(lrow)
    if total > MAX_LOCATORS:
        dropped[("issues", "overflow")] = dropped.get(("issues", "overflow"), 0) + (total - MAX_LOCATORS)
    return issues, locators


def _bbox_of(issue_or_loc):
    loc = (issue_or_loc or {}).get("locator") if isinstance((issue_or_loc or {}).get("locator"), dict) else (issue_or_loc or {})
    bb = loc.get("bbox") if isinstance(loc, dict) else None
    if isinstance(bb, (list, tuple)) and len(bb) == 4 and all(_finite(v) for v in bb):
        return [float(v) for v in bb]
    return None


def _bbox_overlap(a, b):
    """两个 bbox 是否相交（只判交集面积 > 0；不设 IoU 阈值，定位式反馈宁可多召回给评审看）。"""
    if not a or not b:
        return False
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1, y1 = min(a[2], b[2]), min(a[3], b[3])
    return x1 > x0 and y1 > y0


def crop_region(src, bbox, out_path, zoom=2.0, pad=0.03):
    """按 bbox 裁出指认区域并放大（PIL 惰性导入）。bbox 支持像素坐标或 0-1 归一化坐标。

    输出失败/图不存在返回 {ok: False, error}，不抛异常；成功返回 {ok, src, out, bbox, width, height}。
    """
    try:
        from PIL import Image
    except Exception as exc:                            # noqa: BLE001
        return {"ok": False, "error": "PIL 不可用：%s" % exc}
    if not src or not os.path.isfile(str(src)):
        return {"ok": False, "error": "证据图不存在", "src": src}
    if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4 and all(_finite(v) for v in bbox)):
        return {"ok": False, "error": "bbox 必须是 4 个有限数字 [x0,y0,x1,y1]"}
    try:
        im = Image.open(str(src)).convert("RGB")
        w, h = im.size
        x0, y0, x1, y1 = [float(v) for v in bbox]
        if max(abs(x0), abs(y0), abs(x1), abs(y1)) <= 1.0:
            x0, x1, y0, y1 = x0 * w, x1 * w, y0 * h, y1 * h
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        dx, dy = (x1 - x0) * pad, (y1 - y0) * pad
        x0, y0 = int(max(0, round(x0 - dx))), int(max(0, round(y0 - dy)))
        x1, y1 = int(min(w, round(x1 + dx))), int(min(h, round(y1 + dy)))
        if x1 <= x0 or y1 <= y0:
            return {"ok": False, "error": "bbox 落在图外或面积为 0", "bbox": list(bbox)}
        crop = im.crop((x0, y0, x1, y1))
        z = max(1.0, float(zoom or 1.0))
        if z > 1.0:
            crop = crop.resize((max(1, int(round(crop.size[0] * z))), max(1, int(round(crop.size[1] * z)))), Image.LANCZOS)
        os.makedirs(os.path.dirname(os.path.abspath(str(out_path))), exist_ok=True)
        crop.save(str(out_path))
        return {"ok": True, "src": str(src), "out": str(out_path), "bbox": [x0, y0, x1, y1],
                "width": crop.size[0], "height": crop.size[1], "zoom": z}
    except Exception as exc:                            # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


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
           "timeline_ok": False, "detail": "", "timeline_data": tl_data}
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


def _frame_row(frame_names, idx, sid, kind, sec):
    """按"段号_id_kind_秒"规则找实际存在的帧文件；找不到返回 None。"""
    return _match_frame(frame_names, idx, sid, kind, sec)


def _attach_frames(tl, frame_names, paths, raw, dropped, generation=None,
                   sources_by_id=None, manifest=None):
    root = paths["root"]
    review = paths["review"]
    scene_rows = tl["scene_rows"]
    manifest = manifest if isinstance(manifest, dict) else {"present": False}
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
                ev = _frame_evidence(sources_by_id, name, generation)
                mark.update(ev)
                scene["frames"].append({"path": rel, "kind": kind,
                                        "frame": mark["frame"], "sec": sec_f,
                                        "sha256": ev.get("sha256"), "bytes": ev.get("bytes"),
                                        "generation": ev.get("generation")})
                seen.add(name)
            scene["marks"].append(mark)
        # ---- 附加：beat 帧（场景起点后 0.3s）----
        try:
            import reviewkit as RK
            bsec = round(min(float(scene["start"]) + RK.BEAT_AFTER_START_SEC,
                             max(float(scene["start"]), float(scene["end"]) - 1.0 / float(fps or 30))), 3)
        except Exception:                               # noqa: BLE001
            bsec = None
        if bsec is not None:
            bname = _match_frame(frame_names, idx, scene["id"], "beat", bsec)
            beat = {"kind": "beat", "sec": bsec, "timecode": timecode(bsec),
                    "path": None, "exists": False,
                    "sha256": None, "bytes": None, "generation": generation}
            if bname:
                rel = _rel(os.path.join(review, "frames", bname), root)
                beat.update(_frame_evidence(sources_by_id, bname, generation))
                beat["path"] = rel
                beat["exists"] = True
                seen.add(bname)
            scene["beat"] = beat
    # ---- 附加：切点接缝条（每对相邻场景 cut±0.2/±0.1/0s）----
    seam_cuts = []
    try:
        import reviewkit as RK
        seam_plan = RK.seam_marks(tl.get("timeline_data") or {"fps": fps, "scenes": []})
        for cut in seam_plan.get("cuts") or []:
            rows = []
            for fr in cut.get("frames") or []:
                sec_f = round(float(fr.get("sec")), 3)
                hit = None
                for n in frame_names:
                    if n in seen:
                        continue
                    if ("_seam" in n.lower()) and ("%05.2fs" % sec_f) in n:
                        hit = n
                        break
                row = {"offset": fr.get("offset"), "sec": sec_f,
                       "frame": fr.get("frame"), "timecode": timecode(sec_f),
                       "path": None, "exists": False}
                if hit:
                    rel = _rel(os.path.join(review, "frames", hit), root)
                    row.update(_frame_evidence(sources_by_id, hit, generation))
                    row["path"] = rel
                    row["exists"] = True
                    seen.add(hit)
                rows.append(row)
            seam_cuts.append({"cut": cut.get("cut"), "at": cut.get("at"),
                              "from": cut.get("from"), "to": cut.get("to"), "frames": rows})
    except Exception:                                   # noqa: BLE001
        seam_cuts = []
    unmatched = [n for n in frame_names if n not in seen]
    sheet_exists = os.path.isfile(os.path.join(review, "_sheet.png"))
    sheet_rel = _rel(os.path.join(review, "_sheet.png"), root) if sheet_exists else None
    expected = len(tl["marks_all"]) * 2
    found = len(seen)
    # found 只数 enter/settle（旧口径）；beat/seam 是附加证据，单列不改变 ready 判定
    core_seen = set()
    for sc in scene_rows:
        for mk in sc.get("marks") or []:
            if mk.get("exists") and mk.get("path"):
                core_seen.add(os.path.basename(mk["path"]))
    found_core = len(core_seen)
    found = found_core
    if not frame_names and not sheet_exists:
        vstatus = "missing"
    elif expected > 0 and found >= expected and sheet_exists:
        vstatus = "ready"
    else:
        vstatus = "partial"
    manifest_info = {"present": bool(manifest.get("present")), "path": manifest.get("path"),
                     "valid": bool(manifest.get("valid", True)), "count": int(manifest.get("count") or 0),
                     "generation": manifest.get("generation"),
                     "mismatches": []}
    mismatches = _manifest_mismatch(manifest, frame_names, sources_by_id or {})
    manifest_info["mismatches"] = mismatches
    if mismatches:
        _push(raw, dropped, _row("review", "warning", "EVIDENCE_MANIFEST_MISMATCH",
                                 "MANIFEST.json 与盘上证据不一致（%d 处）：%s"
                                 % (len(mismatches), "; ".join(
                                     "%s:%s" % (m.get("path"), m.get("reason")) for m in mismatches[:4])),
                                 scenes=scene_rows))
    if manifest.get("present") and manifest.get("invalid"):
        _push(raw, dropped, _row("review", "warning", "EVIDENCE_MANIFEST_INVALID",
                                 "review/MANIFEST.json 结构不合法，无法核对证据清单", scenes=scene_rows))
    beat_expected = len(scene_rows)
    beat_found = sum(1 for sc in scene_rows if (sc.get("beat") or {}).get("exists"))
    seam_found = sum(1 for c in seam_cuts for f in c.get("frames") or [] if f.get("exists"))
    seam_expected = sum(len(c.get("frames") or []) for c in seam_cuts)
    visual = {
        "available": bool(frame_names or sheet_exists),
        "status": vstatus,
        "expectedFrames": expected,
        "foundFrames": found,
        "frameFiles": len(frame_names),
        "sheet": {"path": sheet_rel, "exists": bool(sheet_exists)},
        "unmatched": [_rel(os.path.join(review, "frames", n), root) for n in unmatched[:10]],
        "unmatchedCount": len(unmatched),
        "generation": generation,
        "beats": {"expected": beat_expected, "found": beat_found},
        "seams": {"expected": seam_expected, "found": seam_found, "cuts": seam_cuts},
        "manifest": manifest_info,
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
    manifest = _load_review_manifest(paths)
    generation = _generation_token(paths, manifest)
    sources_by_id = dict((s.get("id"), s) for s in sources if isinstance(s, dict))
    visual = _attach_frames(tl, frame_names, paths, raw, dropped, generation=generation,
                            sources_by_id=sources_by_id, manifest=manifest)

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

    # ---- 问题台账 / 定位器（P1-1）：按帧/对象/bbox/sourceRef 查询的上下文来源 ----
    issues_rows, locators = [], []
    idata, istatus, ierr = _read_json_file(abs_map.get("issues", ""))
    if istatus == "ok":
        try:
            issues_rows, locators = _extract_issues(idata, content_hash, raw, dropped, scene_rows)
            open_n = sum(1 for r in issues_rows if r.get("status") != "VERIFIED"
                         and r.get("severity") in ("CRITICAL", "MAJOR"))
            stale_n = sum(1 for r in issues_rows if r.get("stale"))
            extractors.append({"id": "issues", "status": "ok",
                               "detail": "%d 条问题（开放阻断 %d，内容已变 stale %d）；定位器 %d 个"
                                         % (len(issues_rows), open_n, stale_n, len(locators))})
        except ValueError as exc:
            extractors.append({"id": "issues", "status": "failed", "detail": str(exc)})
            _push(raw, dropped, _row("issues", "error", "EXTRACTION_FAILED:issues",
                                     "work/issues.json 结构不合法：%s" % exc, scenes=scene_rows))
    elif istatus == "missing":
        extractors.append({"id": "issues", "status": "skipped", "detail": "work/issues.json 不存在（尚无问题台账）"})
    else:
        extractors.append({"id": "issues", "status": "failed", "detail": ierr})
        _push(raw, dropped, _row("issues", "error", "EXTRACTION_FAILED:issues",
                                 "work/issues.json 读不了：%s" % ierr, scenes=scene_rows))

    # ---- 人工覆盖层 / 降级账本（P1-1/P1-2）：只读索引，缺失不是错误 ----
    overrides_info = {"present": False, "valid": True, "count": 0, "sha256": None}
    odata, ostatus, oerr = _read_json_file(abs_map.get("overrides", ""))
    if ostatus == "ok":
        if isinstance(odata, dict):
            rows = odata.get("overrides")
            if isinstance(rows, list):
                overrides_info.update(present=True, count=len(rows),
                                      sha256=sources_by_id.get("overrides", {}).get("sha256"),
                                      targets=sorted(set(str(x.get("target") or "design") for x in rows if isinstance(x, dict))))
                extractors.append({"id": "overrides", "status": "ok",
                                   "detail": "%d 条人工覆盖（%s）" % (len(rows), ",".join(overrides_info["targets"]))})
            elif isinstance(rows, dict):
                overrides_info.update(present=True, count=len(rows),
                                      sha256=sources_by_id.get("overrides", {}).get("sha256"), targets=["design"])
                extractors.append({"id": "overrides", "status": "ok", "detail": "%d 条人工覆盖（兼容 dict 形态）" % len(rows)})
            else:
                overrides_info["valid"] = False
                extractors.append({"id": "overrides", "status": "failed", "detail": "overrides.json 缺 overrides 数组"})
                _push(raw, dropped, _row("overrides", "warning", "EXTRACTION_FAILED:overrides",
                                         "work/overrides.json 结构不合法（缺 overrides 数组）：人工覆盖层无法核对", scenes=scene_rows))
        else:
            overrides_info["valid"] = False
            extractors.append({"id": "overrides", "status": "failed", "detail": "overrides.json 顶层不是对象"})
    elif ostatus == "missing":
        extractors.append({"id": "overrides", "status": "skipped", "detail": "work/overrides.json 不存在（没有人工覆盖）"})
    else:
        extractors.append({"id": "overrides", "status": "failed", "detail": oerr})
        _push(raw, dropped, _row("overrides", "warning", "EXTRACTION_FAILED:overrides",
                                 "work/overrides.json 读不了：%s" % oerr, scenes=scene_rows))

    deg_info = {"present": False, "count": 0, "events": [], "categories": {}}
    dgdata, dgstatus, dgerr = _read_json_file(abs_map.get("degradations", ""))
    if dgstatus == "ok":
        evs = None
        if isinstance(dgdata, dict):
            evs = dgdata.get("events") if isinstance(dgdata.get("events"), list) else (
                dgdata.get("degradations") if isinstance(dgdata.get("degradations"), list) else None)
        elif isinstance(dgdata, list):
            evs = dgdata
        if evs is None:
            extractors.append({"id": "degradations", "status": "failed", "detail": "degradations.json 缺 events 数组"})
            _push(raw, dropped, _row("degradations", "warning", "EXTRACTION_FAILED:degradations",
                                     "work/degradations.json 结构不合法（缺 events 数组）", scenes=scene_rows))
        else:
            cats = {}
            for e in evs:
                if isinstance(e, dict):
                    c = str(e.get("category") or "other")
                    cats[c] = cats.get(c, 0) + 1
            deg_info = {"present": True, "count": len(evs),
                        "categories": cats,
                        "events": [e for e in evs[-20:] if isinstance(e, dict)]}
            extractors.append({"id": "degradations", "status": "ok",
                               "detail": "%d 条降级事件（%s）" % (len(evs), ",".join("%s×%d" % (k, v) for k, v in sorted(cats.items())) or "无类别")})
    elif dgstatus == "missing":
        extractors.append({"id": "degradations", "status": "skipped", "detail": "work/degradations.json 不存在（没有降级事件）"})
    else:
        extractors.append({"id": "degradations", "status": "failed", "detail": dgerr})

    # ---- 评审目录 MANIFEST（P0-6）：缺失是旧流程正常态，无效/不匹配如实记 ----
    if manifest.get("present"):
        mm = visual.get("manifest") or {}
        if manifest.get("invalid"):
            extractors.append({"id": "review_manifest", "status": "failed", "detail": "MANIFEST.json 结构不合法"})
        elif mm.get("mismatches"):
            extractors.append({"id": "review_manifest", "status": "failed",
                               "detail": "%d 处与盘上证据不一致" % len(mm.get("mismatches") or [])})
        else:
            extractors.append({"id": "review_manifest", "status": "ok",
                               "detail": "%d 个文件哈希核对一致" % int(manifest.get("count") or 0)})
    else:
        extractors.append({"id": "review_manifest", "status": "skipped", "detail": "review/MANIFEST.json 不存在（旧流程）"})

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
             and visual["status"] == "ready"
             and not (visual.get("manifest") or {}).get("mismatches"))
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
    if generation:
        msg += "；代次 %s" % generation
    if issues_rows:
        msg += "；问题台账 %d 条" % len(issues_rows)
    msg, _ = _clip(msg, 400)

    snapshot = {
        "schema": SCHEMA, "kind": KIND, "generator": GENERATOR, "generatedAt": _now_iso(),
        "protocol": {"protocolVersion": PROTOCOL_VERSION, "ruleVersion": RULE_VERSION,
                     "evaluatorVersion": EVALUATOR_VERSION, "generatorVersion": GENERATOR_VERSION},
        "protocolVersion": PROTOCOL_VERSION, "ruleVersion": RULE_VERSION,
        "evaluatorVersion": EVALUATOR_VERSION, "generatorVersion": GENERATOR_VERSION,
        "project": {"work": _rel(paths["work"], root), "reviewDir": _rel(paths["review"], root),
                    "film": _rel(paths["film"], root),
                    "qcReport": _rel(qc_abs, root) if os.path.isfile(qc_abs) else None},
        "title": title, "state": state, "complete": state == "ready",
        "fingerprint": fp, "contentHash": content_hash,
        "generation": generation,
        "sources": sources, "extractors": extractors,
        "visual": visual, "scenes": scene_rows,
        "gates": gate_rows, "gateCounts": gate_counts,
        "issues": issues_rows, "locators": locators,
        "overrides": overrides_info, "degradations": deg_info,
        "reviewManifest": visual.get("manifest") or {"present": False},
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
        "| 代次 / 协议 | %s · `%s` / `%s` |" % (
            ("`%s`" % s["generation"]) if s.get("generation") else "未记录",
            s.get("protocolVersion") or "-", s.get("ruleVersion") or "-"),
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
    iss = s.get("issues") or []
    if iss:
        lines += ["## 问题台账（定位式反馈；`stale` = 内容指纹已变，需本轮复核）", "",
                  "| id | 严重度 | 状态 | 定位 | 内容已变 | 证据 |", "|---|---|---|---|---|---|"]
        for r in iss[:24]:
            loc = r.get("locator") or {}
            where = " ".join("%s=%s" % (k, loc[k]) for k in ("sceneId", "at", "frame", "objectId", "bbox", "sourceRef") if loc.get(k) is not None) or "-"
            lines.append("| %s | %s | %s | %s | %s | %s |" % (
                r.get("id"), r.get("severity"), r.get("status"), where.replace("|", "/"),
                "是" if r.get("stale") else "否", str(r.get("evidence") or "").replace("|", "/")[:100]))
        lines.append("")
    lines += ["## 机器可读", "",
              "完整索引（含源文件 sha256、全部有界证据条目与提取器状态）见同目录 `EVIDENCE.json`。",
              "按场景/时间查询：`python evidencepack.py query --work <work> --scene <id> --json` 或 `--at <秒>`；"
              "定位式查询：`--frame <帧号|文件名>` / `--object <objectId>` / `--bbox x0,y0,x1,y1` / `--source-ref <源码定位>`。",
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
        "issues": [], "locators": [], "context": None, "generation": None,
        "protocolVersion": PROTOCOL_VERSION, "ruleVersion": RULE_VERSION,
        "evaluatorVersion": EVALUATOR_VERSION,
        "gateCounts": {"pass": 0, "fail": 0, "skipped": 0}, "counts": {"error": 0, "warning": 0, "skipped": 0, "total": 0},
        "contentHash": "", "staleHints": [], "message": message, "hint": hint,
    }


def _parse_bbox_arg(bbox):
    """--bbox 参数：'x0,y0,x1,y1' 字符串或 4 元列表 -> [float×4]；不合法抛 ValueError。"""
    if bbox is None or (isinstance(bbox, str) and not bbox.strip()):
        return None
    vals = bbox
    if isinstance(bbox, str):
        vals = [x.strip() for x in bbox.replace(" ", ",").split(",") if x.strip()]
    if not isinstance(vals, (list, tuple)) or len(vals) != 4:
        raise ValueError("--bbox 必须是 4 个数字 x0,y0,x1,y1，收到 %r" % (bbox,))
    try:
        nums = [float(v) for v in vals]
    except (TypeError, ValueError) as exc:
        raise ValueError("--bbox 必须是数字：%r" % (bbox,)) from exc
    if not all(math.isfinite(v) for v in nums):
        raise ValueError("--bbox 必须是有限数字：%r" % (bbox,))
    x0, y0, x1, y1 = nums
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]


def _token_in(text, token):
    """字面量按标识符边界匹配（避免 objectId=title 误命中 subtitle）。"""
    return bool(re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(str(token)), str(text or "")))


def _locator_matches(loc, *, scene_id=None, at=None, frame=None, object_id=None, bbox=None, source_ref=None):
    """定位器/问题行是否命中查询条件（所有给定条件都要满足）。"""
    if not isinstance(loc, dict):
        return False
    lid = loc.get("sceneId") or loc.get("scene")
    lat = loc.get("at") if loc.get("at") is not None else loc.get("time")
    lframe = loc.get("frame") if loc.get("frame") is not None else loc.get("frameNo")
    if scene_id is not None and str(lid) != str(scene_id):
        return False
    if frame is not None:
        if lframe is not None and int(lframe) == int(frame):
            pass
        elif lat is not None and at is not None and abs(float(lat) - float(at)) <= 0.6:
            pass
        else:
            return False
    if object_id is not None:
        oid = loc.get("objectId") or loc.get("object_id") or loc.get("object")
        if oid is None or str(oid) != str(object_id):
            return False
    if bbox is not None:
        lb = loc.get("bbox") if isinstance(loc.get("bbox"), (list, tuple)) else None
        if not _bbox_overlap(lb, bbox):
            return False
    if source_ref is not None:
        ref = str(loc.get("sourceRef") or loc.get("source_ref") or "")
        if str(source_ref) not in ref:
            return False
    return True


def query(work="work", scene=None, at=None, film=None, review_dir=None, out=None,
          frame=None, object_id=None, bbox=None, source_ref=None, crop_dir=None):
    """读取 EVIDENCE.json 并按场景/时间/帧/对象/bbox/源码定位切片；只读，过期时 state=stale 且 ok=False。

    P1-1 新增定位查询（全部可选、可组合）：
      frame       帧号（int）或帧文件名片段（含 seam 帧如 seam_04.00s）
      object_id   问题 locator.objectId
      bbox        [x0,y0,x1,y1] 或 'x0,y0,x1,y1'（与问题 locator.bbox 相交即命中）
      source_ref  问题 locator.sourceRef 子串（如 design.json / lines/0）
      crop_dir    非空时把命中 bbox 的证据图裁切放大写入该目录（PIL）；缺图/无 bbox 如实标 available=false
    """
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
    q_bbox = _parse_bbox_arg(bbox)
    q_frame_raw = None if frame is None or str(frame).strip() == "" else str(frame).strip()
    q_frame = None
    q_frame_name = None
    if q_frame_raw is not None:
        try:
            q_frame = int(float(q_frame_raw))
        except (TypeError, ValueError):
            q_frame_name = q_frame_raw
    q_object = None if object_id is None or str(object_id).strip() == "" else str(object_id).strip()
    q_source_ref = None if source_ref is None or str(source_ref).strip() == "" else str(source_ref).strip()
    q_crop_dir = None if crop_dir is None or str(crop_dir).strip() == "" else os.path.abspath(str(crop_dir))
    has_locator_query = any(x is not None for x in (q_frame, q_frame_name, q_object, q_bbox, q_source_ref))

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
    snap["query"] = {"scene": q_scene, "at": q_at, "matched": True, "sceneId": None,
                     "frame": q_frame if q_frame is not None else q_frame_name,
                     "objectId": q_object, "bbox": q_bbox, "sourceRef": q_source_ref}
    if stale:
        snap["query"] = {"scene": q_scene, "at": q_at, "matched": False, "sceneId": None,
                         "frame": q_frame if q_frame is not None else q_frame_name,
                         "objectId": q_object, "bbox": q_bbox, "sourceRef": q_source_ref}
        snap["message"] = "证据包已过期：源文件/验收帧与生成时指纹不一致；下面内容仅供对照旧快照。原摘要：" + str(data.get("message") or "")
        return snap

    # ---- 定位式查询（P1-1）：frame/object/bbox/sourceRef -> 场景 + 评论上下文 + 裁剪 ----
    if has_locator_query:
        scenes = [s for s in (data.get("scenes") or []) if isinstance(s, dict)]
        issues_all = [r for r in (data.get("issues") or []) if isinstance(r, dict)]
        locators_all = [r for r in (data.get("locators") or []) if isinstance(r, dict)]
        hit_scene, hit_mark, hit_cut = None, None, None
        # fps：从 mark 的 frame/sec 反推（与 reviewkit.review_marks 同源），推不出用 30
        scene_fps = 30.0
        for s in scenes:
            for m in (s.get("marks") or []):
                try:
                    if m.get("frame") and m.get("sec") and float(m["frame"]) > 0:
                        scene_fps = float(m["frame"]) / float(m["sec"])
                        break
                except (TypeError, ValueError, ZeroDivisionError):
                    continue
            if scene_fps != 30.0:
                break
        if q_frame is not None:
            for s in scenes:
                for m in (s.get("marks") or []) + ([s.get("beat")] if isinstance(s.get("beat"), dict) else []):
                    if isinstance(m, dict) and m.get("frame") == q_frame:
                        hit_scene, hit_mark = s, m
                        break
                if hit_mark is not None:
                    break
            if hit_scene is None:
                # 没对到 mark 帧号：按该 fps 换算秒数归到场景（只给 scene/at 证据，不编造帧图）
                t = q_frame / scene_fps
                for s in scenes:
                    st, en = s.get("start"), s.get("end")
                    if _finite(st) and _finite(en) and float(st) - 1e-9 <= t < float(en) - 1e-9:
                        hit_scene = s
                        break
        elif q_frame_name is not None:
            for s in scenes:
                cands = list(s.get("marks") or []) + list(s.get("frames") or [])
                if isinstance(s.get("beat"), dict):
                    cands.append(s["beat"])
                for m in cands:
                    p = str((m or {}).get("path") or "")
                    if p and q_frame_name in os.path.basename(p):
                        hit_scene, hit_mark = s, m
                        break
                if hit_mark is not None:
                    break
            vis = data.get("visual") or {}
            if hit_scene is None:
                for cut in ((vis.get("seams") or {}).get("cuts") or []):
                    for f in (cut.get("frames") or []):
                        if q_frame_name in str(f.get("path") or ""):
                            hit_cut = cut
                            hit_mark = f
                            for s in scenes:
                                if str(s.get("id")) == str(cut.get("from")):
                                    hit_scene = s
                                    break
                            break
                    if hit_cut is not None:
                        break
        tid = q_scene
        if tid is None and hit_scene is not None:
            tid = hit_scene.get("id")
        mark_at = None
        if isinstance(hit_mark, dict):
            mark_at = hit_mark.get("sec") if hit_mark.get("sec") is not None else hit_mark.get("beat_s")

        def _issue_hit(row):
            loc = row.get("locator") if isinstance(row.get("locator"), dict) else {}
            if q_object is None and q_bbox is None and q_source_ref is None:
                # 纯 frame/scene/at 查询：按 locator 或 evidence 文本时间点匹配
                if q_frame is not None or q_frame_name is not None:
                    if _locator_matches(loc, frame=q_frame, at=mark_at, scene_id=None):
                        return True
                    raw = str(row.get("evidence") or "")
                    if q_frame_name and q_frame_name in raw:
                        return True
                    if q_frame is not None:
                        try:
                            import reviewkit as _RK
                            hit = _RK._parse_anchor(raw, scene_fps, [{"id": s.get("id"), "start": s.get("start"), "end": s.get("end")} for s in scenes if _finite(s.get("start")) and _finite(s.get("end"))])
                        except Exception:
                            hit = None
                        if hit is not None and abs(hit - (float(mark_at) if mark_at is not None else -999)) <= 0.6:
                            return True
                if tid is not None and (str(loc.get("sceneId")) == str(tid) or (mark_at is not None and _locator_matches(loc, at=mark_at))):
                    return True
                return False
            base_ok = _locator_matches(loc, scene_id=tid if (tid is not None and q_frame is None and q_frame_name is None) else None,
                                       at=None, frame=q_frame, object_id=q_object, bbox=q_bbox, source_ref=q_source_ref)
            if base_ok:
                return True
            if q_object is not None or q_source_ref is not None:
                raw = str(row.get("evidence") or "") + " " + json.dumps(row, ensure_ascii=False)
                if q_object is not None and _token_in(raw, q_object) and (q_bbox is None or _bbox_overlap(_bbox_of(row), q_bbox)):
                    return True
                if q_source_ref is not None and q_source_ref in raw and (q_bbox is None or _bbox_overlap(_bbox_of(row), q_bbox)):
                    return True
            return False

        hit_issues = [r for r in issues_all if _issue_hit(r)]
        hit_ids = set(str(r.get("id")) for r in hit_issues)
        hit_locs = []
        for l in locators_all:
            if str(l.get("issueId")) in hit_ids:
                hit_locs.append(l)
            elif q_object is not None or q_bbox is not None or q_source_ref is not None:
                if _locator_matches(l, scene_id=None, at=None, frame=q_frame, object_id=q_object, bbox=q_bbox, source_ref=q_source_ref):
                    hit_locs.append(l)
        # 证据行：按场景 + 文本里的对象/源码定位过滤（全局行只有在给了至少一个定位条件时才保留）
        ev_rows = []
        for r in (data.get("evidence") or []):
            if not isinstance(r, dict):
                continue
            if tid is not None and r.get("scene") not in (None, tid):
                continue
            if q_object is not None or q_source_ref is not None or q_bbox is not None:
                blob = str(r.get("message") or "") + " " + str(r.get("code") or "")
                if q_object is not None and q_object not in blob:
                    continue
                if q_source_ref is not None and q_source_ref not in blob:
                    continue
                if q_bbox is not None and not _bbox_overlap(_bbox_of(r), q_bbox):
                    continue
            elif q_frame is not None or q_frame_name is not None:
                # 纯帧查询只保留全局或命中场景的行（与场景切片同口径）
                pass
            else:
                continue
            ev_rows.append(r)
        # 纯 object/bbox/sourceRef 查询未带 scene/frame 时：从命中问题回填场景与最近 mark（供切片/裁剪）
        if tid is None and hit_issues:
            _loc0 = hit_issues[0].get("locator") if isinstance(hit_issues[0].get("locator"), dict) else {}
            tid = _loc0.get("sceneId")
            if mark_at is None and _loc0.get("at") is not None:
                mark_at = _loc0.get("at")
        if hit_mark is None and mark_at is not None:
            for s in scenes:
                for m in (s.get("marks") or []):
                    if isinstance(m, dict) and m.get("sec") is not None:
                        try:
                            if abs(float(m["sec"]) - float(mark_at)) <= 0.6:
                                hit_scene, hit_mark = s, m
                                break
                        except (TypeError, ValueError):
                            continue
                if hit_mark is not None:
                    break
        matched_scene = hit_scene
        if matched_scene is None and tid is not None:
            for s in scenes:
                if str(s.get("id")) == str(tid):
                    matched_scene = s
                    break
        if not hit_issues and not hit_locs and not ev_rows and matched_scene is None and hit_cut is None:
            snap.update({"ok": False, "error": "QUERY_NO_MATCH", "issues": [], "locators": [], "evidence": []})
            snap["query"]["matched"] = False
            snap["hint"] = "没有命中任何场景/问题/证据：检查 frame/object/bbox/sourceRef 是否在当前证据包里"
            snap["message"] = "查询无匹配：定位条件未命中任何场景、问题或证据条目"
            snap["context"] = {"comments": [], "locators": [], "evidence": [], "crop": {"available": False}}
            return snap
        # ---- 裁剪/放大指认区域：优先命中帧图，其次该场景任一存在的验收帧 ----
        crop_bbox = q_bbox
        if crop_bbox is None:
            for _hi in hit_issues:
                _hb = _bbox_of(_hi)
                if _hb:
                    crop_bbox = _hb
                    break
        crop = {"available": False, "bbox": crop_bbox, "src": None, "out": None, "zoom": 2.0}
        src_img = None
        if isinstance(hit_mark, dict) and hit_mark.get("exists") and hit_mark.get("path"):
            cand = hit_mark["path"] if os.path.isabs(hit_mark["path"]) else os.path.join(paths["root"], hit_mark["path"])
            if os.path.isfile(cand):
                src_img = cand
        if src_img is None and matched_scene is not None:
            for m in (matched_scene.get("marks") or []) + list(matched_scene.get("frames") or []):
                if isinstance(m, dict) and m.get("exists") and m.get("path"):
                    cand = m["path"] if os.path.isabs(m["path"]) else os.path.join(paths["root"], m["path"])
                    if os.path.isfile(cand):
                        src_img = cand
                        break
        if src_img:
            crop["src"] = _rel(src_img, paths["root"])
            if crop_bbox is not None:
                crop["available"] = True
                name = "crop_%s_%s.png" % (str(tid or "frame").replace("/", "_"),
                                           "_".join(str(int(round(v))) for v in crop_bbox))
                if q_crop_dir:
                    crop["out"] = os.path.join(q_crop_dir, name)
                    res = crop_region(src_img, crop_bbox, crop["out"], zoom=2.0)
                    crop["result"] = {k: res.get(k) for k in ("ok", "error", "width", "height", "bbox") if res.get(k) is not None}
                    if not res.get("ok"):
                        crop["available"] = False
                        crop["error"] = res.get("error")
                else:
                    crop["suggestedOut"] = name
                    crop["hint"] = "加 --crop-dir <目录> 实际生成放大的局部截图（PIL）"
        elif crop_bbox is not None:
            crop["error"] = "没有可用的证据图（该场景/帧缺图）"
        snap["scenes"] = [matched_scene] if matched_scene is not None else []
        snap["issues"] = hit_issues
        snap["locators"] = hit_locs
        snap["evidence"] = ev_rows
        cnt = {"error": 0, "warning": 0, "skipped": 0, "total": len(ev_rows)}
        for r in ev_rows:
            lv = r.get("level")
            if lv in cnt and lv != "total":
                cnt[lv] = cnt.get(lv, 0) + 1
        snap["counts"] = cnt
        snap["context"] = {"comments": hit_issues, "locators": hit_locs,
                           "evidence": ev_rows[:20], "mark": hit_mark, "cut": hit_cut,
                           "crop": crop, "sceneId": tid}
        snap["query"] = {"scene": q_scene, "at": q_at, "matched": True, "sceneId": tid,
                         "frame": q_frame if q_frame is not None else q_frame_name,
                         "objectId": q_object, "bbox": q_bbox, "sourceRef": q_source_ref,
                         "markSec": mark_at, "crop": crop}
        snap["message"] = ("%s（定位切片：场景 %s%s；问题 %d 条；证据 %d 条；裁剪%s）"
                           % (str(data.get("message") or ""), tid,
                              " @ %.3fs" % mark_at if mark_at is not None else "",
                              len(hit_issues), len(ev_rows),
                              "可用" if crop.get("available") else "不可用"))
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
            p.add_argument("--frame", default=None,
                           help="定位式查询：帧号（如 120）或帧文件名片段（如 seam_04.00s / 00_s1_settle）")
            p.add_argument("--object", default=None, dest="object_id",
                           help="定位式查询：问题 locator.objectId（如标题元素 id）")
            p.add_argument("--bbox", default=None,
                           help="定位式查询：x0,y0,x1,y1（与问题 locator.bbox 相交即命中）")
            p.add_argument("--source-ref", default=None, dest="source_ref",
                           help="定位式查询：问题 locator.sourceRef 子串（如 design.json 或 lines/0）")
            p.add_argument("--crop-dir", default=None, dest="crop_dir",
                           help="把命中 bbox 的证据图裁切放大写到该目录（PIL；只读原图）")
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
                            frame=getattr(args, "frame", None),
                            object_id=getattr(args, "object_id", None),
                            bbox=getattr(args, "bbox", None),
                            source_ref=getattr(args, "source_ref", None),
                            crop_dir=getattr(args, "crop_dir", None),
                            film=args.film or None, review_dir=args.review_dir or None,
                            out=args.out or None)
        except ValueError as exc:
            err = _blank_result(_resolve(args.work), "invalid", str(exc),
                                "用法：query --work work [--scene <id>] [--at <秒>] [--frame <帧号|文件名>] "
                                "[--object <id>] [--bbox x0,y0,x1,y1] [--source-ref <ref>] [--crop-dir DIR] --json")
            err["error"] = "INVALID_ARGUMENT"
            _emit(err, args.as_json)
            return 2
        _emit(payload, args.as_json)
        return 0 if payload.get("ok") else 1
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
