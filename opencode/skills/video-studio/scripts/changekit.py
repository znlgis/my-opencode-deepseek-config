# -*- coding: utf-8 -*-
"""changekit.py — 受控的“先试验、后应用”变更沙盒（阶段2）。

用途：让模型/用户提出对 film.json 或 work/design.json 的局部改动，在 work/experiments/<id>/ 的
独立副本上应用并试渲前后静帧，跑 filmcheck / precheck 与 previewkit，比较前后差异；只有用户
显式 --confirm 且目标文件未被外部改动、候选通过确定性检查时才能写回正式文件（先备份）。
不调用任何模型 API；不修改正式产物，除非显式 apply。纯标准库 + 现有本地脚本。
"""
from __future__ import annotations
import argparse, hashlib, json, os, shutil, subprocess, sys, time, uuid
HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = 1
TARGETS = {"film.json": "film", "work/design.json": "design"}
MAX_DEPTH = 12
CHANGES_REL = os.path.join("work", "changes.json")
CHANGES_MAX = 500
CHANGE_SOURCES = ("agent", "human", "experiment")


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _sha(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for b in iter(lambda: fh.read(65536), b""):
                h.update(b)
    except OSError:
        return None
    return h.hexdigest()


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def _root(project="."):
    return os.path.abspath(project or ".")


def _exp_root(project="."):
    return os.path.join(_root(project), "work", "experiments")


def _load(project, eid):
    if not eid or "/" in eid or "\\" in eid or eid.startswith("."):
        raise ValueError("非法 experiment id")
    d = os.path.join(_exp_root(project), eid)
    meta_p = os.path.join(d, "META.json")
    if not os.path.isfile(meta_p):
        raise ValueError("找不到实验：%s" % eid)
    return d, _read_json(meta_p)


def _save(meta, d):
    meta["updatedAt"] = _now()
    _write_json(os.path.join(d, "META.json"), meta)


def _target_rel(target):
    t = str(target or "").replace("\\", "/")
    if t not in TARGETS:
        raise ValueError("target 仅支持 film.json 或 work/design.json")
    return t


def _split(pointer):
    s = str(pointer or "")
    if s in ("", "/"):
        return []
    if not s.startswith("/"):
        raise ValueError("patch path 必须是 JSON Pointer（以 / 开头），如 /lines/0/text")
    parts = []
    for raw in s[1:].split("/"):
        p = raw.replace("~1", "/").replace("~0", "~")
        if p in ("__proto__", "prototype", "constructor", "$schema") or p.startswith("_"):
            raise ValueError("禁止修改保留/内部键：%r" % p)
        parts.append(p)
    if len(parts) > MAX_DEPTH:
        raise ValueError("patch 路径过深")
    return parts


def _parent(obj, parts):
    cur = obj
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
    return cur, parts[-1]


def _apply_patch(doc, ops):
    if not isinstance(ops, list) or not ops:
        raise ValueError("ops 必须是非空数组：[{op:set|delete, path:/..., value:...}]")
    out = json.loads(json.dumps(doc))
    for i, op in enumerate(ops):
        if not isinstance(op, dict):
            raise ValueError("ops[%d] 必须是对象" % i)
        kind = op.get("op")
        parts = _split(op.get("path"))
        if not parts:
            raise ValueError("ops[%d] 不能替换/删除整个根对象" % i)
        parent, key = _parent(out, parts)
        if isinstance(parent, list):
            if kind == "set" and key == "-":
                parent.append(op.get("value"))
                continue
            if not key.isdigit():
                raise ValueError("数组路径必须是索引")
            idx = int(key)
            if kind == "set":
                if idx < 0 or idx > len(parent):
                    raise ValueError("ops[%d] 数组索引越界" % i)
                if idx == len(parent):
                    parent.append(op.get("value"))
                else:
                    parent[idx] = op.get("value")
            elif kind == "delete":
                if idx >= len(parent):
                    raise ValueError("ops[%d] 删除索引越界" % i)
                parent.pop(idx)
            else:
                raise ValueError("ops[%d] 未知 op：%r" % (i, kind))
        elif isinstance(parent, dict):
            if kind == "set":
                parent[key] = op.get("value")
            elif kind == "delete":
                if key not in parent:
                    raise ValueError("ops[%d] 要删除的键不存在：%s" % (i, key))
                del parent[key]
            else:
                raise ValueError("ops[%d] 未知 op：%r" % (i, kind))
        else:
            raise ValueError("ops[%d] 路径父级不是对象/数组" % i)
    return out


# ---------------------------------------------------------------- 变更账本 / 定位式作用域（P1-1）
def _changes_path(project="."):
    return os.path.join(_root(project), CHANGES_REL)


def load_changes(project="."):
    """读 work/changes.json 变更流水（只读）；缺失/损坏返回空账本（流水坏了不阻断主流程）。"""
    p = _changes_path(project)
    if not os.path.isfile(p):
        return {"schema": SCHEMA, "changes": []}
    try:
        data = _read_json(p)
    except Exception:                                   # noqa: BLE001
        return {"schema": SCHEMA, "changes": [], "broken": p}
    if not isinstance(data, dict) or not isinstance(data.get("changes"), list):
        return {"schema": SCHEMA, "changes": [], "broken": p}
    return data


def append_changes(project, rows, source="experiment"):
    """把变更行追加到 work/changes.json（原子写、上限 CHANGES_MAX）。rows 每项可含
    {target, path, op, old, new, source, experimentId, changeId, note, locator}；返回写入的行。"""
    root = _root(project)
    p = _changes_path(root)
    data = load_changes(root)
    data.pop("broken", None)
    out = []
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        src = str(raw.get("source") or source or "experiment")
        if src not in CHANGE_SOURCES:
            src = "experiment"
        row = {"id": str(raw.get("id") or "chg-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])),
               "at": _now(), "target": str(raw.get("target") or "film.json"),
               "path": str(raw.get("path") or ""), "op": str(raw.get("op") or "set"),
               "old": raw.get("old"), "new": raw.get("new"), "source": src,
               "origin": str(raw.get("action") or "change")}
        for k in ("experimentId", "changeId", "note", "locator", "slug"):
            if raw.get(k) not in (None, ""):
                row[k] = raw[k]
        out.append(row)
    if not out:
        return []
    data["schema"] = SCHEMA
    data["changes"] = (list(data.get("changes") or []) + out)[-CHANGES_MAX:]
    _write_json(p, data)
    return out


def list_changes(project=".", limit=None):
    """只读：列变更流水（可按 limit 取最近 N 条）。"""
    rows = list(load_changes(project).get("changes") or [])
    if limit is not None:
        try:
            n = max(0, int(limit))
            rows = rows[-n:] if n else []
        except (TypeError, ValueError):
            pass
    return {"ok": True, "changes": rows, "count": len(rows)}


def _ptr_of(kind, path):
    """target 文件内的指针是否合法：patch 用 JSON Pointer（/a/b），list_changes 允许两种。"""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("change path 必须是 JSON Pointer（以 / 开头）：%r" % (path,))
    return path


def _resolve_scope(doc, target, locator):
    """把 locator 解析成"允许改的指针前缀列表"。解析不到就抛 ValueError（失败关闭，不放行全量改动）。

    locator 支持的定位键（可组合，取最具体的一个作为作用域根）：
      paths / path：直接给 JSON Pointer 或前缀（如 /lines/0/text 或 /lines/0）
      sourceRef：形如 `film.json#/lines/0/text` 或 `lines[0].text` 或 `design.json#/visual/layout`
      objectId：文档里 id 等于它的对象（如 film.lines[].id）；也匹配 `_omId`/`objectId`/`key` 字段
      sceneId：同 objectId，另在 design.json 中匹配 scenes[] 数组（若有）
      field / fields：只允许改该对象下的这些字段
    """
    if not isinstance(locator, dict):
        raise ValueError("locator 必须是对象")
    base = None
    src_ref = locator.get("sourceRef") or locator.get("source_ref")
    if isinstance(src_ref, str) and src_ref.strip():
        ref = src_ref.strip()
        ref = ref.split("#", 1)[1] if "#" in ref else ref
        ref = ref.replace("film.json", "").replace("design.json", "").lstrip("/")
        # 支持 lines[0].text / lines.0.text / /lines/0/text 三种写法
        import re as _re
        parts = []
        for tok in _re.split(r"[./]", ref):
            if not tok:
                continue
            m = _re.match(r"^([A-Za-z0-9_\-]+)\[(\d+)\]$", tok)
            if m:
                parts.extend([m.group(1), m.group(2)])
            else:
                parts.append(tok)
        if parts:
            base = "/" + "/".join(parts)
    if base is None:
        paths = locator.get("paths") if isinstance(locator.get("paths"), list) else []
        if locator.get("path"):
            paths = [locator.get("path")] + list(paths)
        if paths:
            roots = []
            for p in paths:
                if not isinstance(p, str) or not p.startswith("/"):
                    raise ValueError("locator.path(s) 必须是 JSON Pointer（以 / 开头）：%r" % (p,))
                roots.append(p)
            if len(roots) == 1:
                base = roots[0]
            else:
                return roots
    if base is None:
        want_ids = []
        for key in ("objectId", "object_id", "sceneId", "scene_id"):
            v = locator.get(key)
            if v not in (None, ""):
                want_ids.append(str(v))
        if want_ids:
            found = _find_object_pointers(doc, want_ids)
            if found:
                base = found[0]
    if base is None:
        raise ValueError("locator 无法解析到任何作用域（需要 path/paths/sourceRef/objectId/sceneId 之一且能在目标文档命中）：%r" % (locator,))
    # 带 field(s) 时收窄到该对象下的这些字段
    fields = locator.get("fields") if isinstance(locator.get("fields"), list) else []
    if locator.get("field"):
        fields = [locator.get("field")] + list(fields)
    fields = [str(f).strip() for f in fields if str(f).strip()]
    if not fields:
        return [base]
    return [base.rstrip("/") + "/" + f for f in fields]


def _find_object_pointers(doc, want_ids):
    """在文档里找 id 命中 want_ids 的对象/数组元素，返回其 JSON Pointer（确定性、深度优先）。"""
    out = []

    def walk(node, parts):
        if len(parts) > MAX_DEPTH:
            return
        if isinstance(node, dict):
            for key in ("id", "_omId", "objectId", "key", "name"):
                if node.get(key) is not None and str(node.get(key)) in want_ids:
                    out.append("/" + "/".join(parts) if parts else "/")
                    break
            for k in sorted(node):
                if str(k).startswith("_"):
                    continue
                walk(node[k], parts + [str(k)])
        elif isinstance(node, list):
            for i, v in enumerate(node):
                if isinstance(v, dict):
                    for key in ("id", "_omId", "objectId", "key", "name"):
                        if v.get(key) is not None and str(v.get(key)) in want_ids:
                            out.append("/" + "/".join(parts + [str(i)]))
                            break
                walk(v, parts + [str(i)])
    walk(doc, [])
    # 去重并保留首次出现（更浅/更靠前）
    seen, rows = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            rows.append(p)
    return rows


def _in_scope(path, scopes):
    """op 指针是否落在任一允许前缀内（等于前缀，或在其下以 / 继续）。"""
    for sc in scopes:
        if sc == "/":
            return True
        if path == sc or path.startswith(sc.rstrip("/") + "/"):
            return True
    return False


def _get_ptr(doc, pointer):
    """取 JSON Pointer 当前值；路径不存在返回 (False, None)。"""
    try:
        parts = _split(pointer)
    except ValueError:
        return False, None
    cur = doc
    for k in parts:
        if isinstance(cur, list):
            if not k.isdigit() or int(k) >= len(cur):
                return False, None
            cur = cur[int(k)]
        elif isinstance(cur, dict):
            if k not in cur:
                return False, None
            cur = cur[k]
        else:
            return False, None
    return True, cur


def _diff_ptrs(old_doc, new_doc, prefix=""):
    """两版文档的差异 -> [(pointer, old, new)]（按 key 排序，确定性）。"""
    out = []
    if isinstance(old_doc, dict) and isinstance(new_doc, dict):
        for k in sorted(set(old_doc) | set(new_doc)):
            p = prefix + "/" + str(k).replace("~", "~0").replace("/", "~1")
            if k not in old_doc:
                out.append((p, None, new_doc[k]))
            elif k not in new_doc:
                out.append((p, old_doc[k], None))
            else:
                out.extend(_diff_ptrs(old_doc[k], new_doc[k], p))
    elif isinstance(old_doc, list) and isinstance(new_doc, list):
        for i in range(max(len(old_doc), len(new_doc))):
            p = prefix + "/" + str(i)
            if i >= len(old_doc):
                out.append((p, None, new_doc[i]))
            elif i >= len(new_doc):
                out.append((p, old_doc[i], None))
            else:
                out.extend(_diff_ptrs(old_doc[i], new_doc[i], p))
    elif old_doc != new_doc:
        out.append((prefix or "/", old_doc, new_doc))
    return out


def diff(project=".", change_id=None, target=None, limit=None):
    """只读：查看变更流水的改动（可按 changeId / target 过滤）。-> {ok, changes, count}。"""
    rows = list(load_changes(project).get("changes") or [])
    if change_id:
        cid = str(change_id)
        rows = [r for r in rows if str(r.get("id")) == cid or str(r.get("id")).startswith(cid)
                or str(r.get("changeId")) == cid]
    if target:
        rows = [r for r in rows if str(r.get("target")) == str(target)]
    if limit is not None:
        try:
            n = max(0, int(limit))
            rows = rows[-n:] if n else []
        except (TypeError, ValueError):
            pass
    return {"ok": True, "changes": rows, "count": len(rows),
            "summary": ["%s %s %s: %r -> %r (%s)" % (r.get("id"), r.get("op"), r.get("path"),
                                                     r.get("old"), r.get("new"), r.get("source")) for r in rows]}


def _revert_patch_for(change):
    """由一条变更生成反向 patch op（set 用 old 覆盖回；delete 用回 old；新增则删除）。"""
    path = _ptr_of(change.get("target"), change.get("path"))
    old, new = change.get("old"), change.get("new")
    if old is None and new is not None:
        return [{"op": "delete", "path": path}]
    return [{"op": "set", "path": path, "value": old}]


def revert(project=".", change_id=None, confirm=False):
    """回滚一条已记录的变更（P1-1：make.py diff/revert 的库函数）。必须显式 confirm=True。

    安全约束：
      * 只回滚 work/changes.json 里记录过的变更；找不到 -> not_found；
      * 目标的当前值必须仍等于该变更写入的 new（否则 conflict：期间被别人改过，不覆盖）；
      * 写回前备份到 work/changes-backup/，再原子替换；
      * 回滚本身也作为一条变更追加进流水（source=human，origin=revert，note 指向原 id）。
    """
    if confirm is not True:
        return {"ok": False, "error": "confirmation_required", "message": "回滚会用旧值覆盖正式文件，必须显式 confirm=true"}
    if not change_id:
        return {"ok": False, "error": "missing_change_id", "message": "需要 change_id（work/changes.json 里的 id，可用 changes/diff 查）"}
    root = _root(project)
    data = load_changes(root)
    rows = list(data.get("changes") or [])
    hit = None
    for r in reversed(rows):
        if isinstance(r, dict) and (str(r.get("id")) == str(change_id) or str(r.get("id")).startswith(str(change_id))):
            hit = r
            break
    if hit is None:
        return {"ok": False, "error": "not_found", "message": "变更流水里没有 %s" % change_id}
    if hit.get("origin") == "revert":
        return {"ok": False, "error": "revert_of_revert", "message": "该条本身已是回滚记录；要恢复请重新 apply 变更"}
    rel = str(hit.get("target") or "")
    target_path = os.path.join(root, rel.replace("/", os.sep))
    if rel not in ("film.json", "work/design.json", "work/overrides.json") or not os.path.isfile(target_path):
        return {"ok": False, "error": "target_unsupported", "message": "不支持回滚该目标：%r" % rel}
    try:
        cur_doc = _read_json(target_path)
    except Exception as exc:                            # noqa: BLE001
        return {"ok": False, "error": "target_invalid_json", "message": str(exc)}
    path = str(hit.get("path") or "")
    exists, cur_val = _get_ptr(cur_doc, path)
    new_val = hit.get("new")
    if hit.get("old") is None and new_val is not None:
        ok_now = (not exists) or (exists and cur_val == new_val)
    else:
        ok_now = exists and cur_val == new_val
    if not ok_now:
        return {"ok": False, "error": "conflict",
                "message": "%s 的当前值已不是该变更写入的 new（当前=%r，new=%r）：期间被改过，拒绝覆盖；请手动处理"
                           % (path, cur_val, new_val)}
    ops = _revert_patch_for(hit)
    try:
        new_doc = _apply_patch(cur_doc, ops)
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": "revert_failed", "message": str(exc)}
    backup_dir = os.path.join(root, "work", "changes-backup")
    os.makedirs(backup_dir, exist_ok=True)
    bname = "%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), os.path.basename(target_path))
    shutil.copy2(target_path, os.path.join(backup_dir, bname))
    _write_json(target_path, new_doc)
    rec = append_changes(root, [{"target": rel, "path": path, "op": "set" if hit.get("old") is not None else "delete",
                                 "old": new_val, "new": hit.get("old"), "source": "human",
                                 "note": "revert of %s" % hit.get("id"), "action": "revert"}])
    return {"ok": True, "reverted": hit.get("id"), "target": rel, "path": path,
            "backup": os.path.relpath(os.path.join(backup_dir, bname), root).replace(os.sep, "/"),
            "change": rec[0] if rec else None}


def record_changes(project, target, changes, source="agent", note=""):
    """供 make.py/overrides 等外部改文件的路径调用：把 (path, old, new) 列表记入 work/changes.json。"""
    rows = []
    for ch in changes or []:
        if isinstance(ch, dict):
            row = dict(ch)
        else:
            row = {"path": ch[0], "old": ch[1], "new": ch[2]}
        row.setdefault("target", target)
        row.setdefault("source", source)
        if note:
            row.setdefault("note", note)
        rows.append(row)
    return append_changes(project, rows, source=source)


def _apply_patch_with_records(doc, ops):
    """同 _apply_patch，但同时返回 [{path, op, old, new}]（old/new 取应用前/后的值）。"""
    before = json.loads(json.dumps(doc))
    out = _apply_patch(doc, ops)
    recs = []
    for op in ops or []:
        p = op.get("path")
        ok_old, old = _get_ptr(before, p)
        ok_new, new = _get_ptr(out, p)
        recs.append({"path": p, "op": str(op.get("op") or "set"),
                     "old": old if ok_old else None, "new": new if ok_new else None})
    return out, recs


def create(project=".", target="film.json"):
    root = _root(project)
    rel = _target_rel(target)
    src = os.path.join(root, rel)
    if not os.path.isfile(src):
        return {"ok": False, "error": "target_missing", "message": "找不到 %s" % rel}
    try:
        data = _read_json(src)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "target_invalid_json", "message": str(exc)}
    eid = "exp-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])
    d = os.path.join(_exp_root(root), eid)
    os.makedirs(os.path.join(d, "baseline"), exist_ok=True)
    os.makedirs(os.path.join(d, "candidate"), exist_ok=True)
    os.makedirs(os.path.join(d, "backup"), exist_ok=True)
    fname = "film.json" if rel == "film.json" else "design.json"
    _write_json(os.path.join(d, "baseline", fname), data)
    _write_json(os.path.join(d, "candidate", fname), data)
    shutil.copy2(os.path.join(root, "work", "design.json"), os.path.join(d, "design.json")) if os.path.isfile(os.path.join(root, "work", "design.json")) and rel == "film.json" else None
    meta = {"schema": SCHEMA, "id": eid, "createdAt": _now(), "target": rel, "file": fname,
            "baselineSha256": _sha(src), "status": "created", "revision": 0,
            "project": root, "runs": [], "applied": False}
    _write_json(os.path.join(d, "META.json"), meta)
    return {"ok": True, "id": eid, "dir": os.path.relpath(d, root).replace(os.sep, "/"), "target": rel, "status": "created"}


def patch(project, eid, ops, locator=None, source="experiment"):
    """对候选副本应用 JSON Patch。

    P1-1：可选 locator={sceneId, frame, at, objectId, bbox, sourceRef, expectedChange,
    path/paths, field/fields}。给了 locator 就**限定作用域**：每个 op 的 path 必须落在 locator
    解析出的前缀内（只改被指认的对象/字段），越界抛 ValueError（CLI 返回 ok=false）；
    locator 解析不到作用域同样拒绝（失败关闭，不静默退回全量可改）。
    每次成功 patch 都记入 work/changes.json（path/old/new/source/experimentId/changeId），
    返回值追加 changeIds / changeId。
    """
    d, meta = _load(project, eid)
    if meta.get("applied"):
        return {"ok": False, "error": "already_applied", "message": "该实验已应用，不能继续改候选"}
    cur = _read_json(os.path.join(d, "candidate", meta["file"]))
    if locator is not None:
        scopes = _resolve_scope(cur, meta.get("target") or "film.json", locator)
        for i, op in enumerate(ops or []):
            if not isinstance(op, dict):
                continue
            path = op.get("path")
            if not isinstance(path, str) or not path.startswith("/"):
                continue    # 交给 _apply_patch 报标准错误
            if not _in_scope(path, scopes):
                raise ValueError("ops[%d] path=%s 超出 locator 限定范围 %s：只允许改被指认的对象/字段"
                                 % (i, path, scopes))
        meta["locator"] = dict(locator)
        meta["scope"] = scopes
    if source not in CHANGE_SOURCES:
        raise ValueError("source 必须是 %s 之一，收到 %r" % ("/".join(CHANGE_SOURCES), source))
    new, recs = _apply_patch_with_records(cur, ops)
    _write_json(os.path.join(d, "candidate", meta["file"]), new)
    meta["revision"] = int(meta.get("revision") or 0) + 1
    meta["status"] = "patched"
    # 改动后旧的测试结论不再对应当前候选：apply 只认最近一次 run 的摘要。
    meta.pop("tested", None)
    batch = "patch-%s-r%d" % (eid, meta["revision"])
    rows = [dict(r, target=meta.get("target") or "film.json", source=source,
                 experimentId=eid, changeId=batch, locator=(locator if locator is not None else None))
            for r in recs]
    written = append_changes(project, rows, source=source)
    meta["changes"] = list(meta.get("changes") or []) + [c["id"] for c in written]
    _save(meta, d)
    return {"ok": True, "id": eid, "revision": meta["revision"], "status": "patched",
            "changeId": batch, "changeIds": [c["id"] for c in written],
            "scope": meta.get("scope")}


def _cli(script, args, cwd, timeout=120):
    cmd = [sys.executable, os.path.join(HERE, script)] + list(args)
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "returncode": None}
    out = (p.stdout or "").strip()
    try:
        data = json.loads(out)
        if isinstance(data, dict):
            data.setdefault("returncode", p.returncode)
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"ok": p.returncode == 0, "returncode": p.returncode, "stdout": out[-1500:], "stderr": (p.stderr or "")[-1000:]}


def _check_film(film_path, cwd):
    return _cli("filmcheck.py", [film_path, "--json"], cwd, 60)


def _check_precheck(film_path, design_path, cwd, work=None):
    args = [film_path, "--json"]
    if design_path and os.path.isfile(design_path):
        args += ["--design", design_path]
    # 不传 --work 时 precheck 把 --design 的父目录当 work 目录，design 实验的副本在
    # work/experiments/<id>/{baseline,candidate}/ 下，于是读不到真实工程的 intake/timeline，
    # 平台 G17、实测时长等上下文全部丢失。显式指回项目的 work 目录。
    if work:
        args += ["--work", work]
    return _cli("precheck.py", args, cwd, 60)


def _preview(design, script, outdir, cwd, n_frames=2):
    try:
        os.makedirs(outdir, exist_ok=True)
        # CLI 接受单设计或候选文件；直接写单个 design 到 outdir 下避免覆盖既有。
        d_path = os.path.join(outdir, "input-design.json")
        _write_json(d_path, design)
        s_path = os.path.join(outdir, "input-script.json")
        _write_json(s_path, script)
        res = _cli("previewkit.py", ["--design", d_path, "--script", s_path, "--outdir", outdir, "--n-frames", str(max(1, min(4, int(n_frames)))), "--json"], cwd, 120)
        if not isinstance(res, dict):
            return {"ok": False, "error": "preview_invalid_result"}
        rows = res.get("candidates") if isinstance(res.get("candidates"), list) else []
        row = rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else {}
        frames = [p for p in (row.get("frames") or []) if isinstance(p, str) and os.path.isfile(p) and os.path.getsize(p) > 0]
        sheet = row.get("sheet") if isinstance(row.get("sheet"), str) and os.path.isfile(row.get("sheet")) and os.path.getsize(row.get("sheet")) > 0 else None
        if not res.get("ok") or not frames or not sheet:
            return {"ok": False, "error": str(res.get("error") or row.get("error") or "preview_files_missing"), "frames": frames, "sheet": sheet}
        return {"ok": True, "frames": frames, "sheet": sheet, "wall_s": res.get("wall_s"), "downgrades": row.get("downgrades") or []}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _make_preview_doc(doc, kind, root):
    return doc


def run(project, eid, frames=2):
    root = _root(project)
    d, meta = _load(project, eid)
    rel = meta["target"]
    fname = meta["file"]
    bdir = os.path.join(d, "baseline")
    cdir = os.path.join(d, "candidate")
    base_doc = _read_json(os.path.join(bdir, fname))
    cand_doc = _read_json(os.path.join(cdir, fname))
    run_id = "r%d" % (len(meta.get("runs") or []) + 1)
    rdir = os.path.join(d, "runs", run_id)
    os.makedirs(rdir, exist_ok=True)
    checks = {}
    previews = {}
    before_hash, after_hash = {}, {}
    # 只有对 film.json 的改动能直接用 filmcheck/precheck；design.json 修改用 film.json + 对应设计检查。
    if rel == "film.json":
        # 预检必须用**真实工程 work** 读 intake/timeline（G17 平台时长等）：design 快照在实验目录
        # 下，不传 --work 时 precheck 会把 design 的父目录当 work，真实时长读不到、时长超限被降级成
        # skipped（实测 3900s>B站3600s 的候选在 changekit 侧 ok=True）。与 design 分支保持一致。
        real_work = os.path.join(root, "work")
        checks["baseline"] = {"filmcheck": _check_film(os.path.join(bdir, fname), root),
                              "precheck": _check_precheck(os.path.join(bdir, fname), os.path.join(d, "design.json"), root, work=real_work)}
        checks["candidate"] = {"filmcheck": _check_film(os.path.join(cdir, fname), root),
                               "precheck": _check_precheck(os.path.join(cdir, fname), os.path.join(d, "design.json"), root, work=real_work)}
        pre_b = _preview(_read_json(os.path.join(d, "design.json")), base_doc, os.path.join(rdir, "before"), root, frames) if os.path.isfile(os.path.join(d, "design.json")) else {"ok": False, "error": "no_design"}
        pre_a = _preview(_read_json(os.path.join(d, "design.json")), cand_doc, os.path.join(rdir, "after"), root, frames) if os.path.isfile(os.path.join(d, "design.json")) else {"ok": False, "error": "no_design"}
    else:
        film_p = os.path.join(root, "film.json")
        checks["baseline"] = {"filmcheck": _check_film(film_p, root),
                              "precheck": _check_precheck(film_p, os.path.join(bdir, fname), root, work=os.path.join(root, "work"))}
        checks["candidate"] = {"filmcheck": _check_film(film_p, root),
                               "precheck": _check_precheck(film_p, os.path.join(cdir, fname), root, work=os.path.join(root, "work"))}
        film = _read_json(film_p) if os.path.isfile(film_p) else {}
        pre_b = _preview(base_doc, film, os.path.join(rdir, "before"), root, frames)
        pre_a = _preview(cand_doc, film, os.path.join(rdir, "after"), root, frames)
    previews["baseline"] = {"ok": bool(pre_b.get("ok")), "frames": pre_b.get("frames") or [], "sheet": pre_b.get("sheet"), "error": pre_b.get("error") or pre_b.get("message")}
    previews["candidate"] = {"ok": bool(pre_a.get("ok")), "frames": pre_a.get("frames") or [], "sheet": pre_a.get("sheet"), "error": pre_a.get("error") or pre_a.get("message")}
    for name, p in (("baselineFrames", previews["baseline"]["frames"]), ("candidateFrames", previews["candidate"]["frames"])):
        hashes = [{"path": os.path.relpath(x, root).replace(os.sep, "/"), "sha256": _sha(x)} for x in (p or []) if isinstance(x, str)]
        if name == "baselineFrames": before_hash = {h["sha256"] for h in hashes if h["sha256"]}
        else: after_hash = {h["sha256"] for h in hashes if h["sha256"]}
        previews[name + "Hashes"] = hashes
    changed_frames = bool(before_hash != after_hash)
    changed_keys = []
    if isinstance(base_doc, dict) and isinstance(cand_doc, dict):
        for k in sorted(set(base_doc) | set(cand_doc)):
            if base_doc.get(k) != cand_doc.get(k):
                changed_keys.append(k)
    fc_ok = bool(checks.get("candidate", {}).get("filmcheck", {}).get("ok")) if rel == "film.json" else True
    pc_c = checks.get("candidate", {}).get("precheck", {})
    pc_ok = bool(pc_c.get("ok")) if pc_c else None
    hard_ok = bool(fc_ok and pc_ok is not False)
    comp = {"schema": SCHEMA, "runId": run_id, "at": _now(), "experiment": eid, "target": rel,
            "changedTopKeys": changed_keys, "previewChanged": bool(changed_frames),
            "checks": checks, "previews": previews,
            "verdict": {"filmcheckOk": fc_ok, "precheckOk": pc_ok, "hardChecksOk": hard_ok,
                        "previewBaselineOk": bool(previews["baseline"]["ok"]),
                        "previewCandidateOk": bool(previews["candidate"]["ok"]),
                        "note": "previewkit 只出离线合成静帧（固定 1080p/内置 scenes，不是正式 QA，也不一定覆盖自定义场景/竖屏）；precheck/filmcheck 只检查候选，不代表全部门禁通过；预览失败不冒充已通过。"}}
    _write_json(os.path.join(rdir, "COMPARE.json"), comp)
    meta["runs"] = list(meta.get("runs") or []) + [{"runId": run_id, "at": comp["at"], "verdict": comp["verdict"]}]
    meta["status"] = "tested" if hard_ok else "failed"
    # 应用前要证明写回的正是这次检查过的字节（防止 run 之后手改 candidate / 检查用副本）。
    meta["tested"] = {
        "runId": run_id,
        "revision": int(meta.get("revision") or 0),
        "candidateSha256": _sha(os.path.join(cdir, fname)),
        "designSha256": _sha(os.path.join(d, "design.json")),
        "filmSha256": _sha(os.path.join(root, "film.json")),
    }
    _save(meta, d)
    return {"ok": True, "id": eid, "runId": run_id, "compare": os.path.relpath(os.path.join(rdir, "COMPARE.json"), root).replace(os.sep, "/"), "verdict": comp["verdict"], "previews": {k: {kk: vv for kk, vv in (previews.get(k) or {}).items() if kk in ("ok", "sheet", "frames", "error")} for k in ("baseline", "candidate")}}


def apply(project, eid, confirm=False, source="agent"):
    if confirm is not True:
        return {"ok": False, "error": "confirmation_required", "message": "必须显式 confirm=true 才能把候选写回正式文件"}
    root = _root(project)
    d, meta = _load(project, eid)
    if meta.get("applied"):
        return {"ok": False, "error": "already_applied"}
    if meta.get("status") != "tested":
        return {"ok": False, "error": "not_passed", "message": "必须先 run 且候选检查通过（status=tested）才能 apply"}
    rel = meta["target"]
    target = os.path.join(root, rel)
    if _sha(target) != meta.get("baselineSha256"):
        return {"ok": False, "error": "target_changed", "message": "目标文件在实验创建后被外部修改，拒绝覆盖；请重新 create"}
    cand = os.path.join(d, "candidate", meta["file"])
    if not os.path.isfile(cand):
        return {"ok": False, "error": "candidate_missing"}
    tested = meta.get("tested") if isinstance(meta.get("tested"), dict) else None
    if not tested or tested.get("runId") != ((meta.get("runs") or [{}])[-1] or {}).get("runId"):
        return {"ok": False, "error": "candidate_not_tested",
                "message": "缺少可核对的测试摘要（旧实验或测试后被改过），请重新 run 再 apply"}
    if int(tested.get("revision") or -1) != int(meta.get("revision") or 0) \
            or tested.get("candidateSha256") != _sha(cand):
        return {"ok": False, "error": "candidate_changed",
                "message": "候选文件在测试后被修改，与通过检查的内容不一致；请重新 run 再 apply"}
    # film.json 预览/precheck 用的是实验目录里的 design.json 快照；design 改动和正式设计变化都必须使结论失效。
    if tested.get("designSha256") != _sha(os.path.join(d, "design.json")) \
            or tested.get("filmSha256") != _sha(os.path.join(root, "film.json")):
        return {"ok": False, "error": "context_changed",
                "message": "实验的设计快照或正式剧本在测试后发生变化，请重新 create/run"}
    os.makedirs(os.path.join(d, "backup"), exist_ok=True)
    bname = "backup-" + os.path.basename(rel)
    bpath = os.path.join(d, "backup", bname)
    btmp = bpath + ".tmp"
    shutil.copy2(target, btmp)
    os.replace(btmp, bpath)
    # 先写同目录临时文件再原子替换，避免 copy2 中途失败把正式文件截成半截。
    ctmp = target + ".changekit.tmp"
    shutil.copy2(cand, ctmp)
    os.replace(ctmp, target)
    meta["applied"] = True
    meta["status"] = "applied"
    meta["appliedAt"] = _now()
    # P1-1：写回时把 baseline -> candidate 的逐字段差异记入变更流水，供 diff / revert 按条回滚
    try:
        base_doc = _read_json(os.path.join(d, "baseline", meta["file"]))
        diff_rows = _diff_ptrs(base_doc, _read_json(cand))
        written = append_changes(root, [{"target": rel, "path": p, "op": "set" if new is not None else "delete",
                                         "old": old, "new": new,
                                         "source": source if source in CHANGE_SOURCES else "agent",
                                         "experimentId": eid, "action": "apply"}
                                        for p, old, new in diff_rows])
        meta["changes"] = list(meta.get("changes") or []) + [c["id"] for c in written]
    except Exception:                                   # noqa: BLE001 — 流水写入失败不回滚已应用的文件
        pass
    _save(meta, d)
    return {"ok": True, "id": eid, "target": rel, "applied": True, "backup": os.path.join(os.path.relpath(d, root), "backup", bname).replace(os.sep, "/")}


def discard(project, eid):
    d, meta = _load(project, eid)
    meta["status"] = "discarded"
    _save(meta, d)
    return {"ok": True, "id": eid, "status": "discarded"}


def status(project, eid=None):
    if eid:
        d, meta = _load(project, eid)
        return {"ok": True, "experiment": meta}
    base = _exp_root(project)
    rows = []
    if os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            mp = os.path.join(base, name, "META.json")
            if os.path.isfile(mp):
                try:
                    m = _read_json(mp)
                    rows.append({k: m.get(k) for k in ("id", "target", "status", "revision", "applied", "updatedAt")})
                except Exception:  # noqa: BLE001
                    pass
    return {"ok": True, "experiments": rows}


def main(argv=None):
    try:
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(description="受控视频改动实验（沙盒试渲 + 显式确认后才写回）")
    ap.add_argument("--project", default=".", help="项目目录（默认当前目录）")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("create"); p.add_argument("--target", default="film.json")
    p = sub.add_parser("patch"); p.add_argument("--id", required=True); p.add_argument("--ops", required=True, help="JSON 数组：set/delete 与 JSON Pointer path")
    p.add_argument("--locator", default="", help="定位器 JSON（sceneId/frame/at/objectId/bbox/sourceRef/path/field）：限定只改被指认对象")
    p.add_argument("--source", default="experiment", help="变更来源标记：experiment/agent/human")
    p = sub.add_parser("run"); p.add_argument("--id", required=True); p.add_argument("--frames", type=int, default=2)
    p = sub.add_parser("apply"); p.add_argument("--id", required=True); p.add_argument("--confirm", action="store_true")
    p = sub.add_parser("discard"); p.add_argument("--id", required=True)
    p = sub.add_parser("status"); p.add_argument("--id", default="")
    # P1-1：变更流水 / 按条回滚（make.py diff / revert 的底层）
    p = sub.add_parser("changes"); p.add_argument("--limit", type=int, default=0)
    p = sub.add_parser("diff"); p.add_argument("--change-id", default=""); p.add_argument("--target", default=""); p.add_argument("--limit", type=int, default=0)
    p = sub.add_parser("revert"); p.add_argument("--change-id", required=True); p.add_argument("--confirm", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help(); return 2
    try:
        if a.cmd == "create": res = create(a.project, a.target)
        elif a.cmd == "patch":
            loc = json.loads(a.locator) if getattr(a, "locator", "") else None
            res = patch(a.project, a.id, json.loads(a.ops), locator=loc, source=getattr(a, "source", "experiment"))
        elif a.cmd == "run": res = run(a.project, a.id, a.frames)
        elif a.cmd == "apply": res = apply(a.project, a.id, a.confirm)
        elif a.cmd == "discard": res = discard(a.project, a.id)
        elif a.cmd == "changes": res = list_changes(a.project, limit=(a.limit or None))
        elif a.cmd == "diff": res = diff(a.project, change_id=(a.change_id or None), target=(a.target or None), limit=(a.limit or None))
        elif a.cmd == "revert": res = revert(a.project, change_id=a.change_id, confirm=a.confirm)
        else: res = status(a.project, a.id or None)
    except Exception as exc:  # noqa: BLE001
        res = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if a.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
