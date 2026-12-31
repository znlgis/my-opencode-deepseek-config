# -*- coding: utf-8 -*-
"""overrides.py — 人工覆盖层（work/overrides.json）：人改的，agent 重生成不许冲掉。

为什么需要它
------------
独立评审/用户说了"这里改一下"之后，常见两种落地方式：改 film.json / design.json，或者让
agent 重新 propose 一版设计。前者在重生成/重新 confirm 时被整文件覆盖；后者把人的改动和
agent 的候选混在一起，下一轮分不清"哪几项是人坚持要的"。openfilm 的 film-overrides 思路
（仅借思想，净室重写）是把人工改动单独存成一层覆盖：重生成设计不碰它，渲染/提案读取时
按确定优先级叠在 design（与 scenes 参数）之上；覆盖被删空就自动清理文件；覆盖内容进
签核/内容指纹（改了覆盖 = 内容变了 = 旧签核/旧评审失效）。

数据格式（schema 1）
-------------------
    work/overrides.json
    {"schema": 1,
     "overrides": [
       {"id": "ov-...", "target": "design", "path": "/visual/palette/accent",
        "value": [230, 106, 23], "note": "用户指定品牌橙", "source": "human", "at": "..."}]}

* target：`design`（默认，作用于 work/design.json）、`film`（作用于 film.json）、`scenes`（场景参数，
  由调用方传给 apply_target）；
* path：JSON Pointer（以 / 开头；数组用数字索引；禁止 _ 开头 / __proto__ / prototype / constructor / $schema）；
* 兼容简写：顶层 dict 形如 {"design": {"/visual/layout": "center"}} 或 {"design": {...}} 会在 normalize
  时转成带顺序的条目（按 key 排序），落盘统一成列表形态。

确定性优先级（从低到高，后写者胜）
------------------------------
  1) 内置缺省值；
  2) 提案/重生成写出的 design.json / film.json（基础层）；
  3) overrides.json 的条目：同一 path 按**列表顺序**后者覆盖前者（数组顺序即优先级，确定性）；
  4) 显式 changekit 实验写回的基础文件仍是基础层，不越过 overrides；要改被覆盖的值，改 overrides
     （或先 remove 对应条目）——这样"人坚持的值"永远可解释。

空覆盖自动清理：值等于基础层同路径的值（no-op）、带 base 指纹但基础层已变（失效）、或目标路径
不存在于基础层（拼错/失效）的条目在 cleanup/save 时被丢弃；一条不剩时删除 overrides.json。

命令
----
    python overrides.py --project . list --json
    python overrides.py --project . set --target design --path /visual/layout --value '"center"' --note "用户指定"
    python overrides.py --project . remove --id ov-xxxx
    python overrides.py --project . apply --json            # 只读：输出叠加覆盖后的 design/film 与指纹
    python overrides.py --project . check --json            # 只读：校验路径/失效/no-op 条目
    python overrides.py --project . hash --json             # 只读：覆盖层指纹（进签核/内容指纹用）

退出码：0 成功 / 1 校验有问题（check） / 2 输入不合法。纯标准库、Python 3.9 语法。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import time
import uuid

SCHEMA = 1
RULE_VERSION = "overrides/1.0"
OVERRIDES_REL = os.path.join("work", "overrides.json")
TARGETS = ("design", "film", "scenes")
MAX_DEPTH = 12
_BANNED = ("__proto__", "prototype", "constructor", "$schema")
_FINGERPRINT_SKIP = ("id", "at", "base")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def overrides_path(project=".", work=None):
    """覆盖层文件路径：显式 work 优先，否则 <project>/work/overrides.json。"""
    if work:
        w = str(work)
        if os.path.basename(os.path.normpath(w)) == "overrides.json":
            return os.path.abspath(w)
        return os.path.join(os.path.abspath(w), "overrides.json")
    return os.path.join(os.path.abspath(project or "."), OVERRIDES_REL)


def _split(pointer):
    s = str(pointer or "")
    if s in ("", "/"):
        return []
    if not s.startswith("/"):
        raise ValueError("path 必须是 JSON Pointer（以 / 开头），如 /visual/layout；收到 %r" % (pointer,))
    parts = []
    for raw in s[1:].split("/"):
        p = raw.replace("~1", "/").replace("~0", "~")
        if p in _BANNED or p.startswith("_"):
            raise ValueError("禁止修改保留/内部键：%r" % p)
        if p == "":
            raise ValueError("path 含空段：%r" % (pointer,))
        parts.append(p)
    if len(parts) > MAX_DEPTH:
        raise ValueError("path 过深（>%d）：%r" % (MAX_DEPTH, pointer))
    return parts


def _join(parts):
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def get_path(doc, pointer, default=None):
    """按 JSON Pointer 取值；路径不存在返回 default（不抛异常）。"""
    try:
        parts = _split(pointer)
    except ValueError:
        return default
    cur = doc
    for k in parts:
        if isinstance(cur, list):
            if not str(k).isdigit() or int(k) >= len(cur):
                return default
            cur = cur[int(k)]
        elif isinstance(cur, dict):
            if k not in cur:
                return default
            cur = cur[k]
        else:
            return default
    return cur


def has_path(doc, pointer):
    sentinel = object()
    return get_path(doc, pointer, sentinel) is not sentinel


def set_path(doc, pointer, value):
    """不可变式设值：返回新文档（深拷贝后设值）；父路径不存在时抛 KeyError（不自动造中间节点）。"""
    parts = _split(pointer)
    if not parts:
        raise ValueError("不能覆盖整个根对象")
    out = copy.deepcopy(doc)
    cur = out
    for k in parts[:-1]:
        if isinstance(cur, list):
            if not k.isdigit() or int(k) >= len(cur):
                raise KeyError("路径索引越界：%s" % k)
            cur = cur[int(k)]
        elif isinstance(cur, dict):
            if k not in cur:
                raise KeyError("路径不存在：%s" % k)
            cur = cur[k]
        else:
            raise KeyError("路径中途不是对象/数组：%s" % k)
    last = parts[-1]
    if isinstance(cur, list):
        if not last.isdigit():
            raise KeyError("数组下标必须是数字：%r" % last)
        idx = int(last)
        if idx < 0 or idx > len(cur):
            raise KeyError("数组索引越界：%s" % last)
        if idx == len(cur):
            cur.append(copy.deepcopy(value))
        else:
            cur[idx] = copy.deepcopy(value)
    elif isinstance(cur, dict):
        cur[last] = copy.deepcopy(value)
    else:
        raise KeyError("父路径不是对象/数组：%s" % last)
    return out


def _entry_id():
    return "ov-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])


def normalize(data):
    """任意 overrides.json 形态 -> 规范条目列表（保留顺序、补齐 id/target）。结构不合法抛 ValueError。"""
    if data is None:
        return []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        if isinstance(data.get("overrides"), list):
            rows = data["overrides"]
        elif isinstance(data.get("overrides"), dict):
            rows = []
            for target in sorted(data["overrides"]):
                box = data["overrides"][target]
                if isinstance(box, dict):
                    for path in sorted(box):
                        rows.append({"target": target, "path": path, "value": box[path]})
        else:
            # 简写：{"design": {"/visual/layout": "center"}} 或 {"design": {...}}
            rows = []
            for target in sorted(k for k in data if k in TARGETS):
                box = data[target]
                if not isinstance(box, dict):
                    raise ValueError("overrides 顶层 %s 必须是对象" % target)
                if any(str(k).startswith("/") for k in box):
                    for path in sorted(box):
                        rows.append({"target": target, "path": path, "value": box[path]})
                else:
                    rows.append({"target": target, "path": "/", "value": box, "_merge": True})
    else:
        raise ValueError("overrides 顶层必须是对象或数组")
    out = []
    for i, raw in enumerate(rows):
        if not isinstance(raw, dict):
            raise ValueError("overrides[%d] 必须是对象" % i)
        target = str(raw.get("target") or "design").strip()
        if target not in TARGETS:
            raise ValueError("overrides[%d] target=%r 不在 %s 里" % (i, target, "/".join(TARGETS)))
        path = raw.get("path")
        if path == "/" and raw.get("_merge") and isinstance(raw.get("value"), dict):
            # 简写整对象形态：拆成逐叶子路径，空/非法键由 _split 拦截
            for k, v in raw["value"].items():
                leaf = "/" + str(k).replace("~", "~0").replace("/", "~1")
                _split(leaf)
                out.append({"id": _entry_id(), "target": target, "path": leaf, "value": copy.deepcopy(v)})
            continue
        _split(path)
        item = {"id": str(raw.get("id") or "").strip() or _entry_id(), "target": target,
                "path": str(path)}
        if "value" in raw:
            item["value"] = copy.deepcopy(raw["value"])
        else:
            item["value"] = None
        for k in ("note", "source", "at", "base"):
            if raw.get(k) not in (None, ""):
                item[k] = raw[k]
        if raw.get("remove") is True:
            item["remove"] = True
        out.append(item)
    seen = set()
    for it in out:
        if it["id"] in seen:
            it["id"] = _entry_id()
        seen.add(it["id"])
    return out


def load(project=".", work=None):
    """读覆盖层 -> 条目列表；文件不存在返回 []；坏 JSON/结构不合法抛 ValueError（不静默吞）。"""
    p = overrides_path(project, work)
    if not os.path.isfile(p):
        return []
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise ValueError("overrides.json 读不了（%s）：%s" % (exc, p)) from None
    except ValueError as exc:
        raise ValueError("overrides.json 不是合法 JSON：%s" % exc) from None
    if isinstance(data, dict) and data.get("schema") not in (None, SCHEMA):
        raise ValueError("overrides.json schema=%r 不认识（只认 %d）" % (data.get("schema"), SCHEMA))
    return normalize(data)


def _base_value(doc, it):
    """基础层同路径当前值；路径不存在时返回 (False, None)。"""
    sentinel = object()
    got = get_path(doc, it["path"], sentinel)
    return (got is not sentinel), got


def cleanup(entries, bases=None):
    """清理空覆盖/失效条目（P1-1）：返回新列表；被丢弃的条目不写盘。

    bases: {target: 基础文档}（如 {"design": design_doc, "film": film_doc}）。给到某 target 的基础
    文档时：① 值等于基础值（no-op）丢弃；② 带 base 指纹且与基础文档指纹不一致（基础层已变，
    覆盖可能过期）丢弃；③ 路径在基础文档里不存在（含 remove 操作时路径已不存在）丢弃。
    """
    bases = bases if isinstance(bases, dict) else {}
    out = []
    for it in entries or []:
        if not isinstance(it, dict):
            continue
        target = it.get("target") or "design"
        base = bases.get(target)
        if isinstance(base, dict):
            try:
                parts = _split(it.get("path"))
            except ValueError:
                continue
            exists, cur = _base_value(base, it)
            if it.get("remove") is True:
                if not exists:
                    continue
                out.append(it)
                continue
            if not exists or not parts:
                continue
            if cur == it.get("value"):
                continue    # 空覆盖：与基础层一致，自动清理
            if it.get("base") and str(it["base"]) != fingerprint_doc(target, base):
                continue    # 基础层已变：覆盖基于旧版本，交给 check 报 stale 而不是继续硬盖
        out.append(it)
    return out


def apply_target(doc, entries, target="design"):
    """把指定 target 的覆盖条目按顺序叠加到文档上 -> 新文档（不修改入参）。"""
    out = copy.deepcopy(doc) if doc is not None else {}
    for it in entries or []:
        if not isinstance(it, dict) or (it.get("target") or "design") != target:
            continue
        path = it.get("path")
        if it.get("remove") is True:
            parts = _split(path)
            try:
                parent, last = _parent(out, parts)
            except (KeyError, ValueError):
                continue
            if isinstance(parent, dict) and last in parent:
                del parent[last]
            elif isinstance(parent, list) and str(last).isdigit() and int(last) < len(parent):
                parent.pop(int(last))
            continue
        try:
            out = set_path(out, path, it.get("value"))
        except (KeyError, ValueError) as exc:
            raise ValueError("覆盖条目 %s 无法应用（path=%s）：%s" % (it.get("id"), path, exc)) from None
    return out


def _parent(obj, parts):
    cur = obj
    for k in parts[:-1]:
        cur = cur[int(k)] if isinstance(cur, list) else cur[k]
    return cur, parts[-1]


def apply_to_design(design, entries):
    return apply_target(design, entries, "design")


def apply_to_film(film, entries):
    return apply_target(film, entries, "film")


def apply_to_scenes(scenes, entries):
    return apply_target(scenes, entries, "scenes")


def canonical_entries(entries):
    """用于指纹的规范化条目（去掉 id/at/base 这类易变字段；保留顺序与值）。"""
    rows = []
    for it in entries or []:
        if not isinstance(it, dict):
            continue
        row = {"target": it.get("target") or "design", "path": str(it.get("path") or ""),
               "value": it.get("value")}
        if it.get("remove") is True:
            row["remove"] = True
        rows.append(row)
    return rows


def hash_entries(entries):
    """覆盖层内容指纹：对规范化条目 sha256 取完整 64 位（空覆盖 = sha256('[]')）。"""
    raw = json.dumps(canonical_entries(entries), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fingerprint_doc(target, doc):
    raw = json.dumps({"target": target, "doc": doc}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def fingerprint(project=".", work=None):
    """工程覆盖层指纹：空覆盖/缺文件返回空串（表示"没有覆盖层"，不改变旧内容指纹）。"""
    entries = load(project, work)
    return hash_entries(entries) if entries else ""


def _rel(path, root):
    try:
        out = os.path.relpath(os.path.abspath(path), os.path.abspath(root)).replace(os.sep, "/")
    except ValueError:
        return os.path.abspath(path)
    return out


def save(project=".", entries=None, bases=None, record=True, work=None):
    """清理后写盘；空覆盖自动删除文件。-> {ok, path, written, deleted, entries, changed}。

    record=True 时把人工改动追加进 changekit 的变更流水（work/changes.json，source=human），
    供 make.py diff/revert 使用；但"清理掉的 no-op"不记流水。
    """
    root = os.path.abspath(project or ".")
    p = overrides_path(project, work)
    old_entries = load(project, work)
    kept = cleanup(normalize(entries), bases)
    changed = canonical_entries(kept) != canonical_entries(old_entries)
    if not kept:
        deleted = False
        if os.path.isfile(p):
            os.remove(p)
            deleted = True
        return {"ok": True, "path": _rel(p, root), "written": False, "deleted": deleted,
                "entries": [], "changed": changed or deleted}
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".%d.tmp" % os.getpid()
    doc = {"schema": SCHEMA, "ruleVersion": RULE_VERSION, "updatedAt": _now(), "overrides": kept}
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, p)
    if record and changed:
        try:
            import changekit as CK
            old_by_id = dict((e.get("id"), e) for e in old_entries if isinstance(e, dict))
            rows = []
            for it in kept:
                prev = old_by_id.get(it.get("id"))
                if prev is not None and canonical_entries([prev]) == canonical_entries([it]):
                    continue
                rows.append({"target": "work/overrides.json", "path": _override_ptr(it.get("id")),
                             "op": "set", "old": prev, "new": it, "source": "human",
                             "action": "override"})
            CK.append_changes(root, rows) if rows else None
        except Exception:                               # noqa: BLE001 — 流水失败不影响覆盖层写入
            pass
    return {"ok": True, "path": _rel(p, root), "written": True, "deleted": False,
            "entries": kept, "changed": changed, "fingerprint": hash_entries(kept)}


def _override_ptr(entry_id):
    return "/overrides/%s" % str(entry_id or "")


def add(project=".", target="design", path=None, value=None, note="", base=None, work=None, bases=None):
    """新增/替换一条覆盖（同 target+path 的旧条目被新值替换，保持"人工最后意图"）。"""
    if target not in TARGETS:
        raise ValueError("target 必须是 %s 之一" % "/".join(TARGETS))
    if path is None:
        raise ValueError("set 需要 --path（JSON Pointer，如 /visual/layout）")
    _split(path)
    entries = load(project, work)
    entries = [e for e in entries if not (e.get("target") == target and e.get("path") == path)]
    item = {"id": _entry_id(), "target": target, "path": str(path), "value": value,
            "source": "human", "at": _now()}
    if note:
        item["note"] = str(note)
    if base:
        item["base"] = str(base)
    entries.append(item)
    return save(project, entries, bases=bases, work=work)


def remove(project=".", entry_id=None, target=None, path=None, work=None, bases=None):
    """按 id 或 target+path 删一条覆盖；删空自动清理文件。"""
    entries = load(project, work)
    kept = []
    removed = []
    for e in entries:
        hit = (entry_id and e.get("id") == entry_id) or \
              (not entry_id and target and path and e.get("target") == target and e.get("path") == path)
        if hit:
            removed.append(e)
        else:
            kept.append(e)
    res = save(project, kept, bases=bases, work=work)
    res["removed"] = removed
    return res


def check(project=".", work=None, bases=None):
    """只读校验覆盖层：结构、路径、no-op/失效项（不改盘）。-> {ok, issues, entries, fingerprint}。"""
    p = overrides_path(project, work)
    out = {"ok": True, "path": _rel(p, project or "."), "entries": [], "issues": [], "fingerprint": ""}
    if not os.path.isfile(p):
        return out
    try:
        entries = load(project, work)
    except ValueError as exc:
        out["ok"] = False
        out["issues"].append({"code": "OVERRIDES_INVALID", "message": str(exc)})
        return out
    bases = bases if isinstance(bases, dict) else {}
    out["entries"] = entries
    out["fingerprint"] = hash_entries(entries) if entries else ""
    seen = set()
    for it in entries:
        key = (it.get("target"), it.get("path"))
        if key in seen:
            out["issues"].append({"code": "OVERRIDE_DUPLICATE_PATH", "id": it.get("id"),
                                  "message": "同一 target+path 出现多次（后者胜出）：%s" % it.get("path")})
        seen.add(key)
        base = bases.get(it.get("target"))
        if not isinstance(base, dict):
            continue
        exists, cur = _base_value(base, it)
        if it.get("remove") is True:
            if not exists:
                out["issues"].append({"code": "OVERRIDE_NOOP", "id": it.get("id"),
                                      "message": "remove 的路径在基础层已不存在：%s" % it.get("path")})
            continue
        if not exists:
            out["issues"].append({"code": "OVERRIDE_PATH_MISSING", "id": it.get("id"),
                                  "message": "基础层没有路径 %s（拼错或设计已删该字段）" % it.get("path")})
        elif cur == it.get("value"):
            out["issues"].append({"code": "OVERRIDE_NOOP", "id": it.get("id"),
                                  "message": "覆盖值等于基础层值：%s" % it.get("path")})
        if it.get("base") and str(it["base"]) != fingerprint_doc(it.get("target") or "design", base):
            out["issues"].append({"code": "OVERRIDE_STALE", "id": it.get("id"),
                                  "message": "覆盖基于旧版基础文档（base=%s）：请复核 %s"
                                  % (str(it.get("base"))[:12], it.get("path"))})
    out["ok"] = not out["issues"]
    return out


def load_docs(project="."):
    """读基础层文档（design/film）供 apply/check 使用；缺失不抛。-> {target: doc}。"""
    root = os.path.abspath(project or ".")
    out = {}
    for target, rel in (("design", os.path.join("work", "design.json")), ("film", "film.json")):
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    doc = json.load(fh)
                if isinstance(doc, dict):
                    out[target] = doc
            except (OSError, ValueError):
                pass
    return out


def apply_all(project=".", work=None, bases=None):
    """只读：把覆盖层叠到基础层，返回合并后的 design/film、清理结果与指纹。"""
    entries = load(project, work)
    docs = load_docs(project)
    if isinstance(bases, dict):
        docs.update(bases)
    kept = cleanup(entries, docs)
    design = apply_to_design(docs.get("design") or {}, kept) if "design" in docs else None
    film = apply_to_film(docs.get("film") or {}, kept) if "film" in docs else None
    return {"ok": True, "fingerprint": hash_entries(entries) if entries else "",
            "entries": entries, "applied": kept, "dropped": [e for e in entries if e not in kept],
            "design": design, "film": film, "ruleVersion": RULE_VERSION}


def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None or stream.isatty():
                continue
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                               # noqa: BLE001
            pass


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(prog="overrides.py",
                                 description="人工覆盖层（work/overrides.json）：重生成不冲掉人改的值；空覆盖自动清理；计入指纹")
    ap.add_argument("--project", default=".", help="项目目录（默认当前目录）")
    ap.add_argument("--work", default="", help="work 目录（默认 <project>/work）")
    ap.add_argument("--json", action="store_true", dest="as_json")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list")
    p_set = sub.add_parser("set")
    p_set.add_argument("--target", default="design")
    p_set.add_argument("--path", required=True)
    p_set.add_argument("--value", required=True, help="JSON 值，如 '\"center\"' 或 '[230,106,23]'")
    p_set.add_argument("--note", default="")
    p_set.add_argument("--base", default="")
    p_rm = sub.add_parser("remove")
    p_rm.add_argument("--id", default="")
    p_rm.add_argument("--target", default="")
    p_rm.add_argument("--path", default="")
    sub.add_parser("check")
    sub.add_parser("apply")
    sub.add_parser("hash")
    sub.add_parser("clean")
    a = ap.parse_args(argv)
    proj = a.project
    work = a.work or None
    try:
        if a.cmd == "set":
            try:
                val = json.loads(a.value)
            except ValueError as exc:
                raise ValueError("--value 不是合法 JSON（字符串要带引号，如 '\"center\"'）：%s" % exc) from None
            res = add(proj, a.target, a.path, val, note=a.note, base=(a.base or None), work=work,
                      bases=load_docs(proj))
        elif a.cmd == "remove":
            if not a.id and not (a.target and a.path):
                raise ValueError("remove 需要 --id，或同时给 --target 与 --path")
            res = remove(proj, entry_id=a.id or None, target=a.target or None,
                         path=a.path or None, work=work, bases=load_docs(proj))
        elif a.cmd == "list":
            entries = load(proj, work)
            res = {"ok": True, "path": _rel(overrides_path(proj, work), proj), "entries": entries,
                   "fingerprint": hash_entries(entries) if entries else ""}
        elif a.cmd == "check":
            res = check(proj, work=work, bases=load_docs(proj))
        elif a.cmd == "apply":
            res = apply_all(proj, work=work)
        elif a.cmd == "hash":
            entries = load(proj, work)
            res = {"ok": True, "fingerprint": hash_entries(entries) if entries else "",
                   "count": len(entries)}
        elif a.cmd == "clean":
            entries = load(proj, work)
            res = save(proj, entries, bases=load_docs(proj), work=work)
        else:
            ap.print_help()
            return 2
    except (OSError, ValueError) as exc:
        res = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if a.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    if a.cmd == "check":
        return 0 if res.get("ok") else 1
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
