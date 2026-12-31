# -*- coding: utf-8 -*-
"""checkcache.py — 昂贵检查的结果缓存（只缓存 pass；私有目录；指纹/工具身份变化即失效）。

为什么需要它
------------
G11 帧级 VMAF/SSIM、版式截图、ASR 回读这类检查一次要几十秒到几分钟；同一份输入重跑 QA 时反复算
同一结果既慢又浪费。hyperframes 的 checkCache/frameDirCache 思路（仅借思想，净室重写）给了三条纪律，
这里全部落死：
  1) **只缓存 pass**：fail 永不缓存（失败必须每次重算，避免修完还读旧失败或把失败洗成通过）；
     skipped 也不缓存（没查不等于通过，下次仍要重新决定跑不跑）；
  2) 缓存键 = 检查 id + **输入指纹**（相关输入文件内容哈希 / 显式参数）+ **工具/浏览器身份**
     （实现版本、浏览器版本等）；任一变化 -> 键变 -> 不命中（不需要手工清缓存）；
  3) 缓存放在 work/.cache/checks 私有目录（POSIX 下 0700/0600），不放评审目录、不随交付包外发。

它**不改变门禁三态语义**：命中缓存返回的是当初真实算出的 pass 结果，并在返回里标 `cached=true`；
调用方仍按原有门禁逻辑记账（可把 `cached` 写进 detail 便于审计）。

分段续渲 helper：plan_segment_reruns() 把"失效段 + 相邻小间隙"合并成最少的启动批次，减少
每个失效段单独起编码器的启动开销（纯函数，供 render.py --segments / --only-stale 的 lead 接线）。

用法
----
    python checkcache.py --work work --status --json
    python checkcache.py --work work --clear --confirm
库 API（推荐）：
    fp = input_fingerprint({"mp4": path, "frames": path, "params": {...}})
    got = get_or_compute(work, "g11_vmaf", fp, lambda: expensive_check(),
                         tool_identity={"name": "qavmaf", "version": "1.2"})
    if got["cached"]: ...  # result 是当初真实 pass 的结果

纯标准库、Python 3.9 语法；不联网。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

CACHE_SCHEMA = 1
CACHE_DIR_REL = os.path.join("work", ".cache", "checks")
CACHE_KIND = "video-studio.checkcache"
MAX_ENTRIES = 500


def _sha256_text(text):
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for blk in iter(lambda: fh.read(1 << 20), b""):
                h.update(blk)
    except OSError:
        return None
    return h.hexdigest()


def _file_sig(path):
    """文件指纹：内容 sha256 + 大小（缺文件记 missing 而不是静默 0）。"""
    p = os.path.abspath(str(path))
    if not os.path.isfile(p):
        return {"path": p, "missing": True}
    try:
        st = os.stat(p)
    except OSError:
        return {"path": p, "missing": True}
    return {"path": p, "missing": False, "bytes": int(st.st_size), "sha256": _sha256_file(p)}


def input_fingerprint(inputs):
    """输入指纹（sha256 64 位）。inputs 支持：

      * dict：任意可 JSON 序列化值；若值像文件路径（含 os.sep 或以常见媒体/JSON 后缀结尾）自动
        追加文件内容 sha256；`_files` 键的值按文件列表处理；
      * list/tuple：文件路径列表；
      * str：文件路径，或直接当作字符串参数。
    """
    if isinstance(inputs, dict):
        payload = {}
        for k in sorted(inputs):
            v = inputs[k]
            if k in ("_files", "files") and isinstance(v, (list, tuple)):
                payload[k] = [_file_sig(x) for x in v]
            elif isinstance(v, str) and (("/" in v or "\\" in v) and os.path.isfile(v)):
                payload[k] = _file_sig(v)
            elif isinstance(v, (list, tuple)):
                payload[k] = [_file_sig(x) if isinstance(x, str) and os.path.isfile(x) else x for x in v]
            else:
                payload[k] = v
    elif isinstance(inputs, (list, tuple)):
        payload = {"_files": [_file_sig(x) if isinstance(x, str) else x for x in inputs]}
    elif isinstance(inputs, str):
        payload = _file_sig(inputs) if os.path.isfile(inputs) else {"value": inputs}
    else:
        payload = {"value": inputs}
    return _sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))


def tool_identity(name="", version="", extra=None):
    """构造工具/浏览器身份（纯函数）：{name, version, extra}；缺失字段留空串而不是猜。"""
    ident = {"name": str(name or "").strip(), "version": str(version or "").strip()}
    if isinstance(extra, dict):
        ident["extra"] = dict((str(k), extra[k]) for k in sorted(extra))
    elif extra not in (None, ""):
        ident["extra"] = str(extra)
    return ident


def _norm_tool(tool):
    if isinstance(tool, dict):
        return json.dumps({"name": str(tool.get("name") or ""),
                           "version": str(tool.get("version") or ""),
                           "extra": tool.get("extra") or {}}, ensure_ascii=False, sort_keys=True, default=str)
    return str(tool or "")


def cache_key(check_id, fingerprint, tool=None, params=None):
    """缓存键 = sha256(check_id | input 指纹 | 工具身份 | 额外参数)。"""
    raw = json.dumps({"check": str(check_id), "fp": str(fingerprint),
                      "tool": _norm_tool(tool),
                      "params": params if params is not None else {}},
                     ensure_ascii=False, sort_keys=True, default=str)
    return _sha256_text(raw)


def cache_dir(work="work"):
    """缓存目录：<work>/.cache/checks（work 若本身就是 .cache 路径也兼容）。"""
    w = str(work or "work")
    return os.path.abspath(os.path.join(w, ".cache", "checks"))


def _entry_path(work, check_id, key):
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(check_id))[:40] or "check"
    return os.path.join(cache_dir(work), "%s__%s.json" % (safe, str(key)[:24]))


def _is_pass(result):
    """严格的 pass 判定：只有明确的 pass 才缓存；fail/skip/未知/异常一律不缓存。"""
    if not isinstance(result, dict):
        return False
    st = str(result.get("status") or "").strip().lower()
    if st in ("fail", "failed", "skipped", "skip", "error", "invalid", "undetermined"):
        return False
    if result.get("skipped") is True or result.get("ok") is False or result.get("errors"):
        return False
    if st == "pass":
        return True
    if result.get("ok") is True and not st:
        return True
    if result.get("pass") is True and not st:
        return True
    return False


def _atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def load_pass(work, check_id, fingerprint, tool=None, params=None):
    """命中则返回 {ok:True, cached:True, result, ...}；未命中/键不符/条目损坏/非 pass 返回 None。"""
    key = cache_key(check_id, fingerprint, tool=tool, params=params)
    p = _entry_path(work, check_id, key)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA or data.get("kind") != CACHE_KIND:
        return None
    if data.get("checkId") != str(check_id) or data.get("fingerprint") != str(fingerprint):
        return None
    if data.get("key") != key or data.get("tool") != _norm_tool(tool):
        return None
    if data.get("params") != (params if params is not None else {}):
        return None
    result = data.get("result")
    if not _is_pass(result):
        return None
    return {"ok": True, "cached": True, "checkId": str(check_id), "key": key,
            "fingerprint": str(fingerprint), "cachedAt": data.get("cachedAt"),
            "tool": data.get("tool"), "result": result, "path": p}


def save_pass(work, check_id, fingerprint, result, tool=None, params=None, ttl_s=None):
    """只保存 pass 结果（失败/skip 不写）。-> {saved, path?, reason?}。"""
    if not _is_pass(result):
        return {"saved": False, "reason": "not_pass", "message": "非 pass 结果不缓存（fail/skip 必须每次重算）"}
    key = cache_key(check_id, fingerprint, tool=tool, params=params)
    p = _entry_path(work, check_id, key)
    doc = {"schema": CACHE_SCHEMA, "kind": CACHE_KIND, "checkId": str(check_id),
           "fingerprint": str(fingerprint), "tool": _norm_tool(tool), "key": key,
           "params": params if params is not None else {},
           "cachedAt": time.strftime("%Y-%m-%dT%H:%M:%S"), "result": result}
    if ttl_s is not None:
        try:
            doc["expiresAt"] = time.time() + float(ttl_s)
        except (TypeError, ValueError):
            pass
    os.makedirs(cache_dir(work), exist_ok=True)
    try:
        os.chmod(cache_dir(work), 0o700)
    except OSError:
        pass
    _atomic_write(p, doc)
    return {"saved": True, "path": p, "key": key}


def get_or_compute(work, check_id, fingerprint, compute, tool=None, params=None):
    """先查缓存（仅 pass）；未命中调用 compute() -> {cached, saved, result, key}。

    compute 返回结果原样透传；只有 pass 才写入缓存；异常原样抛出（不吞、不写缓存）。
    """
    hit = load_pass(work, check_id, fingerprint, tool=tool, params=params)
    if hit is not None:
        return {"cached": True, "saved": False, "key": hit["key"], "result": hit["result"],
                "checkId": str(check_id), "fingerprint": str(fingerprint)}
    result = compute()
    saved = False
    key = cache_key(check_id, fingerprint, tool=tool, params=params)
    if _is_pass(result):
        saved = bool(save_pass(work, check_id, fingerprint, result, tool=tool, params=params).get("saved"))
    return {"cached": False, "saved": saved, "key": key, "result": result,
            "checkId": str(check_id), "fingerprint": str(fingerprint)}


def invalidate(work, check_id=None):
    """让缓存失效：给了 check_id 只删该检查的条目；否则清空全部缓存文件。-> {removed}。"""
    d = cache_dir(work)
    removed = 0
    if os.path.isdir(d):
        prefix = None
        if check_id:
            safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(check_id))[:40] or "check"
            prefix = safe + "__"
        for name in os.listdir(d):
            if not name.endswith(".json"):
                continue
            if prefix and not name.startswith(prefix):
                continue
            try:
                os.remove(os.path.join(d, name))
                removed += 1
            except OSError:
                pass
    return {"ok": True, "removed": removed}


def clear(work, confirm=False):
    """清空缓存（必须 confirm=True）。"""
    if confirm is not True:
        return {"ok": False, "error": "confirmation_required", "message": "清空检查缓存需要显式 confirm=true"}
    return invalidate(work)


def stats(work):
    """只读：缓存目录条目数/总字节/最近写入时间（不打印结果内容）。"""
    d = cache_dir(work)
    rows = []
    total_bytes = 0
    if os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            p = os.path.join(d, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            total_bytes += int(st.st_size)
            rows.append({"file": name, "bytes": int(st.st_size), "mtime": round(float(st.st_mtime), 1)})
    return {"ok": True, "dir": d, "entries": len(rows), "bytes": total_bytes,
            "latest": max((r["mtime"] for r in rows), default=None), "files": rows[:50]}


# ---------------------------------------------------------------- 分段续渲 / 启动开销 helper
def plan_segment_reruns(n_segments, dirty_indices, merge_gap=1, max_group=4):
    """把需要重渲的段（0-based）合并成最少批次：相邻/间隔 <= merge_gap 的失效段并成一组，
    用一次进程启动（一次解码头/初始化渲染器）连续渲多段，摊薄启动开销；最多 max_group 段一组。

    dirty_indices 为 0-based 段号（超出 [0, n_segments) 的忽略）；返回：
      {groups: [[段号...]...], dirty: [...], rerunCount, mergedGaps, skipped: n_segments - rerunCount}
    纯函数；不读写盘。lead 可据此给 render.py --segments 生成 `--jobs N --segments a,b,c` 批次。
    """
    try:
        n = max(0, int(n_segments))
    except (TypeError, ValueError):
        n = 0
    dirty = sorted(set(int(i) for i in (dirty_indices or []) if isinstance(i, (int, float)) and not isinstance(i, bool)
                       and 0 <= int(i) < n))
    try:
        gap = max(0, int(merge_gap))
    except (TypeError, ValueError):
        gap = 0
    try:
        cap = max(1, int(max_group))
    except (TypeError, ValueError):
        cap = 1
    groups = []
    merged = 0
    for idx in dirty:
        if groups and (idx - groups[-1][-1]) <= gap + 1 and len(groups[-1]) < cap:
            if idx - groups[-1][-1] > 1:
                merged += 1
            groups[-1].append(idx)
        else:
            groups.append([idx])
    return {"groups": groups, "dirty": dirty, "rerunCount": len(dirty),
            "mergedGaps": merged, "skipped": n - len(dirty), "total": n,
            "startupSaved": max(0, len(groups) - 1) if merged or len(dirty) > 1 else 0}


def estimate_rerun_cost(groups, startup_cost_s=0.8, per_segment_cost_s=3.0):
    """成本估算：每组一次启动开销 + 每段渲染成本（默认值是经验量级，仅用于比较批次方案）。"""
    try:
        st = float(startup_cost_s)
        per = float(per_segment_cost_s)
    except (TypeError, ValueError):
        return {"seconds": None}
    gs = [g for g in (groups or []) if isinstance(g, (list, tuple)) and g]
    n = sum(len(g) for g in gs)
    return {"groups": len(gs), "segments": n, "startup_s": round(len(gs) * st, 2),
            "render_s": round(n * per, 2), "seconds": round(len(gs) * st + n * per, 2)}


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
    ap = argparse.ArgumentParser(prog="checkcache.py",
                                 description="昂贵检查的 pass 缓存（私有目录、按输入指纹+工具身份失效、fail 永不缓存）")
    ap.add_argument("--work", default="work")
    ap.add_argument("--status", action="store_true", help="只读：缓存条目统计")
    ap.add_argument("--clear", action="store_true", help="清空缓存（需 --confirm）")
    ap.add_argument("--check-id", default="", help="清空时只清某个检查")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    a = ap.parse_args(argv)
    if a.clear:
        res = invalidate(a.work, a.check_id or None) if a.confirm else clear(a.work, confirm=False)
    else:
        res = stats(a.work)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
