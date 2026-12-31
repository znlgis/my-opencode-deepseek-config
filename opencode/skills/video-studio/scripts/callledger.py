# -*- coding: utf-8 -*-
"""callledger.py — 外部调用纪律：规范化请求指纹 + 写前 claim + 未知结果阻塞 + 原子回执。

为什么需要它
------------
TTS（edge-tts / 本地引擎）与 LLM 都是"钱/时间花出去就可能回不来"的外部调用。
只按"文件存在"或"缓存键相同"复用，会在两种真实事故里静默出错：

  1. **并发重复派发**：两个线程/进程同时发现缓存缺失，各发一次请求——
     付费调用翻倍，两个结果还可能互相覆盖；
  2. **结果未知却自动重放**：请求已经发出去，但进程崩溃/断网/超时，不知道对方
     有没有执行；下一次运行看到"没产物"就又发一次。对计费或有限额的调用，
     这等于重复扣费。正确做法是把它记为 unknown，**阻塞自动重放**，直到人工
     确认后用显式命令解除。

本模块把三条纪律做成一个纯标准库的账本（文件系统即状态，无数据库、无网络）：

  * **规范化请求 -> sha256**：normalize_request() 把参数按固定规则规整
    （键排序、浮点取整、布尔/整型区分），canonical_json() 逐字节稳定，
    request_key() = sha256(json)。同一请求永远同一键；任一参数变化键就变。
  * **写前 claim**：claim() 用 O_CREAT|O_EXCL 原子创建 claims/<key>.json；
    已存在（并发调用或上次崩溃残留）直接抛 CallBlocked，不派发。
  * **未知结果阻塞**：mark_unknown() 原子写 unknown/<key>.json 并移除 claim；
    claim() 见到 unknown 标记就抛 CallBlocked（带人工解除命令），**绝不自动重放**。
  * **回执随产出**：finish() 计算每个输出文件的 sha256/字节数，原子写
    receipts/<key>.json（请求哈希、时间、参数、输出哈希），再移除 claim；
    receipt_valid() / is_reusable() 只在"请求完全一致 + 输出字节完好"时判可复用。
  * **已知失败**：KnownCallError（派发前缺依赖/缺配置/命令不存在等）用
    fail_known() 只释放 claim、不写 unknown——确定性失败可以重试，不会卡死。

目录布局（root 缺省 work/callclaims，可用 --root 或环境变量 VS_CALL_LEDGER 覆盖）::

    <root>/
      claims/<key>.json       进行中的调用（O_EXCL 原子创建）
      receipts/<key>.json     成功回执（含 outputs[].sha256 / bytes）
      unknown/<key>.json      结果未知标记（阻塞自动重放，直到 --resolve）
      resolved/<key>.json     人工解除记录（审计用）
      known_failures.jsonl    已知失败流水（仅审计，不阻塞）

怎么解除 unknown
----------------
错误信息里会带可直接照抄的命令::

    python <SKILL_DIR>/scripts/callledger.py --root <root> --resolve <key> --note "为什么可以重试"

  * --resolve KEY        人工确认本次结果可重试：清 unknown + claim，写 resolved 审计
  * --clear-claim KEY    只清残留 claim（确认没有进程还在跑时用）
  * --list / --status    查看当前账本里有哪些 claims / unknown / receipts
  * --resolve 也支持唯一前缀（至少 8 位），不必抄全 64 位哈希。

对外部音乐/音效的授权来源检查（供 gates 接线，本模块不直接改门禁）：
media_license_report(film, base_dir) 复用 tools/asset_license.py（存在时）对
film.json 的 assets.audio[] 做校验，返回三态 {status: pass|fail|skipped}；
同时在 references/audio.md 记录"外部音乐/音效授权字段"的 schema 提案。

许可说明：本模块为原创实现（净室重写）；"规范请求指纹/写前 claim/未知不重放/
回执随产出"的机制思路参考了 Orkas-VideoStudio（MIT）与 VideoLingo（Apache-2.0）
的公开文档，未复制其代码。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import platform
import sys
import time
import uuid

SCHEMA = 1
ENV_ROOT = "VS_CALL_LEDGER"
DEFAULT_ROOT = os.path.join("work", "callclaims")
DIR_CLAIMS = "claims"
DIR_RECEIPTS = "receipts"
DIR_UNKNOWN = "unknown"
DIR_RESOLVED = "resolved"
KNOWN_FAILURES = "known_failures.jsonl"

# 账本只记录派发参数，不记录密钥类字段：名字里带这些词的参数写盘前脱敏。
_SECRET_HINTS = ("api_key", "apikey", "api-key", "secret", "password", "token", "authorization")


class CallBlocked(RuntimeError):
    """调用被账本拦住（结果未知 / 有进行中的 claim）。绝不自动重放。"""

    def __init__(self, message, *, key="", root="", state="", detail=None):
        RuntimeError.__init__(self, message)
        self.key = str(key or "")
        self.root = str(root or "")
        self.state = str(state or "")
        self.detail = detail if isinstance(detail, dict) else {}

    def to_dict(self):
        return {"blocked": True, "key": self.key, "root": self.root,
                "state": self.state, "detail": self.detail,
                "message": str(self)}


class KnownCallError(RuntimeError):
    """确定性失败（派发前即可判定）：缺依赖 / 缺配置 / 可执行文件不存在。

    后端抛它等于声明"请求没有发出去，也没有产生外部副作用"：filmkit 据此只释放
    claim（fail_known）而不写 unknown，用户修好环境后可以直接重试。
    """


# ---------------------------------------------------------------- 规范化请求
def _norm_value(v, depth=0):
    """把参数规整成可稳定序列化的值（浮点取 6 位、整数值浮点归一成 int）。"""
    if depth > 24:
        return str(v)
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, int):
        return int(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):     # NaN/Inf 不是合法 JSON
            return str(v)
        r = round(float(v), 6)
        return int(r) if r.is_integer() else r
    if isinstance(v, str):
        return v
    if isinstance(v, (list, tuple)):
        return [_norm_value(x, depth + 1) for x in v]
    if isinstance(v, dict):
        out = {}
        for k in sorted(v.keys(), key=lambda x: str(x)):
            ks = str(k)
            if any(h in ks.lower() for h in _SECRET_HINTS):
                out[ks] = "<redacted>"
            else:
                out[ks] = _norm_value(v[k], depth + 1)
        return out
    return str(v)


def canonical_json(obj):
    """规范化 JSON：键排序、紧凑分隔符、UTF-8 原文。同一对象永远逐字节相同。"""
    return json.dumps(_norm_value(obj), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def normalize_request(kind, params=None, target=""):
    """构造规范化请求对象：{schema, kind, target, params}。

    * kind    调用类别（"tts" / "llm" / ...）
    * params  只有"会改变外部结果"的参数才放进来（文本、声线、速度、后端配置…）；
              超时/重试次数/线程数这种不影响产物的字段不要放。
    * target  这次调用的落点标识（输出文件名/行 id/阶段名）。TTS 的两句相同台词
              落在不同行时 target 不同 -> 不会互相 claim 阻塞；同一行重复调用才
              是"同一请求"。
    """
    if params is not None and not isinstance(params, dict):
        raise TypeError("params 必须是 dict（收到 %s）" % type(params).__name__)
    return {"schema": SCHEMA, "kind": str(kind or ""), "target": str(target or ""),
            "params": _norm_value(params or {})}


def request_key(request):
    """规范化请求的 sha256（64 位小写十六进制）。接受 dict 或已规范化 JSON 字符串。"""
    if isinstance(request, dict):
        text = canonical_json(request)
    else:
        text = str(request)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _short(key):
    return (str(key or "")[:12] + "…") if len(str(key or "")) > 12 else str(key or "")


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


# ---------------------------------------------------------------- 路径 / 原子 IO
def resolve_root(root=""):
    """账本根目录：显式参数 > 环境变量 VS_CALL_LEDGER > work/callclaims。"""
    r = str(root or "").strip() or (os.environ.get(ENV_ROOT) or "").strip() or DEFAULT_ROOT
    return os.path.abspath(os.path.expanduser(r))


def default_root_for_output(out_path):
    """由输出路径推账本根目录（TTS 单句/批量共用，避免在用户 cwd 乱落隐藏目录）。

    <work>/tts/<id>.mp3  -> <work>/callclaims   （与 tts_batch 的 workdir 对齐）
    <dir>/<x>.mp3        -> <dir>/callclaims
    """
    d = os.path.dirname(os.path.abspath(str(out_path or "x")))
    if os.path.basename(d) == "tts":
        d = os.path.dirname(d)
    return os.path.join(d, "callclaims")


def _p(root, sub, key, ext=".json"):
    return os.path.join(root, sub, "%s%s" % (key, ext))


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def atomic_write_text(path, text):
    """原子写文本：同目录唯一临时文件 + fsync + os.replace；失败不留半截目标。"""
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = "%s.part-%d-%s" % (path, os.getpid(), uuid.uuid4().hex[:10])
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path


def atomic_write_json(path, obj):
    return atomic_write_text(path, json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                              indent=1) + "\n")


def file_sha256(path, chunk=1 << 20):
    """输出文件 sha256（流式，避免大文件读进内存）；不存在返回空串。"""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                b = fh.read(chunk)
                if not b:
                    break
                h.update(b)
    except OSError:
        return ""
    return h.hexdigest()


def _outputs_digest(outputs):
    """把输出路径列表规整成 [{path, name, bytes, sha256, exists}]（同一路径只记一次）。"""
    rows = []
    seen_paths = set()
    for item in outputs or []:
        if isinstance(item, dict):
            p = str(item.get("path") or "")
            extra = {k: v for k, v in item.items() if k not in ("path", "bytes", "sha256", "exists")}
        else:
            p = str(item or "")
            extra = {}
        _pk = os.path.normcase(os.path.abspath(p)) if p else ""
        if _pk and _pk in seen_paths:
            continue
        if _pk:
            seen_paths.add(_pk)
        row = {"path": p, "name": os.path.basename(p) if p else "",
               "bytes": None, "sha256": "", "exists": False}
        if p and os.path.isfile(p):
            try:
                row["bytes"] = int(os.path.getsize(p))
            except OSError:
                row["bytes"] = None
            row["sha256"] = file_sha256(p)
            row["exists"] = bool(row["sha256"])
        row.update(extra)
        rows.append(row)
    return rows


def _blocked_msg(key, root, state, detail):
    cmd = ("python <SKILL_DIR>/scripts/callledger.py --root %s --resolve %s --note '人工确认可重试'"
           % (_q(root), key))
    if state == "unknown":
        err = (detail or {}).get("error") or (detail or {}).get("reason") or ""
        return ("外部调用结果未知，已阻塞自动重放（key=%s）：%s\n"
                "  为什么不能自动重试：上次请求已发出但没拿到确定结果，重放可能重复扣费/重复执行。\n"
                "  确认可以重试后，运行：%s\n"
                "  只查看状态：python <SKILL_DIR>/scripts/callledger.py --root %s --list"
                % (key, (err[:300] or "（未记录原因）"), cmd, _q(root)))
    return ("该请求已有进行中的 claim（key=%s）：可能另一个进程正在跑，或上次进程异常退出留下了残留。\n"
            "  不会并发重复派发；确认没有进程在跑后可清理：\n"
            "    python <SKILL_DIR>/scripts/callledger.py --root %s --clear-claim %s\n"
            "  或直接解除并允许重试：%s" % (key, _q(root), key, cmd))


def _q(p):
    s = str(p)
    return ('"%s"' % s) if (" " in s or "\t" in s) else s


# ---------------------------------------------------------------- 写前 claim
def claim(root, request, *, output="", meta=None):
    """派发前写 claim；成功返回 claim 文档，被 unknown/已有 claim 拦住抛 CallBlocked。

    为什么用 O_CREAT|O_EXCL（"x" 模式）：检查"文件不存在"再打开中间有竞态窗口，
    两个进程会同时通过检查。独占创建是原子操作，只有一个能成功。
    """
    root = resolve_root(root)
    req = request if isinstance(request, dict) else {"raw": str(request)}
    key = request_key(req)
    upath = _p(root, DIR_UNKNOWN, key)
    if os.path.exists(upath):
        unk = _read_json(upath) or {"error": "unknown 标记存在但内容不可读"}
        raise CallBlocked(_blocked_msg(key, root, "unknown", unk), key=key, root=root,
                          state="unknown", detail=unk)
    cpath = _p(root, DIR_CLAIMS, key)
    d = os.path.dirname(cpath)
    if d:
        os.makedirs(d, exist_ok=True)
    doc = {"schema": SCHEMA, "key": key, "kind": str(req.get("kind") or ""),
           "target": str(req.get("target") or ""), "request": req,
           "output": str(output or ""), "pid": os.getpid(), "host": platform.node(),
           "at": time.time(), "atText": _now_iso()}
    if meta:
        doc["meta"] = _norm_value(meta)
    try:
        with open(cpath, "x", encoding="utf-8") as fh:
            fh.write(json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=1) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
    except FileExistsError:
        old = _read_json(cpath) or {}
        raise CallBlocked(_blocked_msg(key, root, "claimed", old), key=key, root=root,
                          state="claimed", detail=old) from None
    return doc


def _key_of(claim_or_key, root=None):
    if isinstance(claim_or_key, dict):
        key = str(claim_or_key.get("key") or "")
        if not key:
            key = request_key(claim_or_key.get("request") or {})
        return key
    return str(claim_or_key or "")


def _remove(path):
    try:
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError:
        pass
    return False


def _append_jsonl(path, row):
    try:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def finish(root, claim_or_key, *, outputs=None, extra=None, request=None):
    """成功后落回执并释放 claim。回执=请求哈希+时间+参数+每个输出的 sha256/字节数。"""
    root = resolve_root(root)
    if isinstance(claim_or_key, dict):
        key = _key_of(claim_or_key)
        req = claim_or_key.get("request") or request or {}
        started = claim_or_key.get("at")
        kind = claim_or_key.get("kind") or ""
        target = claim_or_key.get("target") or ""
    else:
        key = _key_of(claim_or_key)
        req = request or {}
        started = None
        kind = str(req.get("kind") or "") if isinstance(req, dict) else ""
        target = str(req.get("target") or "") if isinstance(req, dict) else ""
    rows = _outputs_digest(outputs)
    now = time.time()
    rec = {"schema": SCHEMA, "key": key, "kind": kind, "target": target,
           "request": req, "requestJson": canonical_json(req),
           "params": (req.get("params") if isinstance(req, dict) else None) or {},
           "at": now, "atText": _now_iso(),
           "outputs": rows,
           "outputSha256": {r["name"]: (r["sha256"] or None) for r in rows}}
    if started is not None:
        try:
            rec["elapsedSeconds"] = round(max(0.0, now - float(started)), 3)
        except (TypeError, ValueError):
            pass
    if extra:
        rec["extra"] = _norm_value(extra)
    rpath = _p(root, DIR_RECEIPTS, key)
    atomic_write_json(rpath, rec)
    _remove(_p(root, DIR_CLAIMS, key))
    rec["path"] = rpath
    return rec


def fail_known(root, claim_or_key, error="", *, target="", kind=""):
    """确定性失败（请求没有发出去/没有副作用）：只释放 claim，不写 unknown，可安全重试。"""
    root = resolve_root(root)
    key = _key_of(claim_or_key)
    if isinstance(claim_or_key, dict):
        target = target or str(claim_or_key.get("target") or "")
        kind = kind or str(claim_or_key.get("kind") or "")
    _remove(_p(root, DIR_CLAIMS, key))
    _append_jsonl(os.path.join(root, KNOWN_FAILURES),
                  {"schema": SCHEMA, "key": key, "kind": kind, "target": target,
                   "at": time.time(), "atText": _now_iso(),
                   "error": str(error or "")[:500]})
    return {"key": key, "released": True, "unknown": False}


def mark_unknown(root, claim_or_key, error="", *, outputs=None):
    """结果未知：原子写 unknown 标记并移除 claim；后续同请求一律 CallBlocked 直到 --resolve。"""
    root = resolve_root(root)
    if isinstance(claim_or_key, dict):
        key = _key_of(claim_or_key)
        req = claim_or_key.get("request") or {}
        kind = claim_or_key.get("kind") or ""
        target = claim_or_key.get("target") or ""
        output = claim_or_key.get("output") or ""
    else:
        key = _key_of(claim_or_key)
        req, kind, target, output = {}, "", "", ""
    doc = {"schema": SCHEMA, "key": key, "kind": kind, "target": target,
           "request": req, "requestJson": canonical_json(req), "output": output,
           "error": str(error or "")[:1000], "at": time.time(), "atText": _now_iso(),
           "outputs": _outputs_digest(outputs)}
    upath = _p(root, DIR_UNKNOWN, key)
    atomic_write_json(upath, doc)
    _remove(_p(root, DIR_CLAIMS, key))
    doc["path"] = upath
    return doc


# ---------------------------------------------------------------- 解除 / 查询 / 复用
def _match_key(root, key):
    """解析 key（支持唯一前缀）：返回 (full_key, found_in)。"""
    k = str(key or "").strip().lower()
    if not k:
        return "", []
    dirs = (DIR_UNKNOWN, DIR_CLAIMS, DIR_RECEIPTS)
    exact = []
    prefix = []
    for sub in dirs:
        d = os.path.join(root, sub)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if not n.endswith(".json"):
                continue
            stem = n[:-5]
            if stem == k:
                exact.append((stem, sub))
            elif len(k) >= 8 and stem.startswith(k):
                prefix.append((stem, sub))
    if exact:
        return exact[0][0], sorted({s for stem, s in exact if stem == exact[0][0]})
    uniq = sorted({stem for stem, _s in prefix})
    if len(uniq) == 1:
        return uniq[0], sorted({s for stem, s in prefix if stem == uniq[0]})
    if len(uniq) > 1:
        raise ValueError("key 前缀 %r 不唯一（命中 %d 个）：请多给几位" % (key, len(uniq)))
    return k, []


def resolve(root, key, *, note=""):
    """人工确认后解除 unknown 与 claim（写 resolved 审计）。返回 {key, cleared_unknown, cleared_claim}。"""
    root = resolve_root(root)
    full, where = _match_key(root, key)
    if not full:
        full = str(key or "")
    cleared_unknown = _remove(_p(root, DIR_UNKNOWN, full))
    cleared_claim = _remove(_p(root, DIR_CLAIMS, full))
    if cleared_unknown or cleared_claim:
        atomic_write_json(_p(root, DIR_RESOLVED, full),
                          {"schema": SCHEMA, "key": full, "action": "resolve",
                           "at": time.time(), "atText": _now_iso(),
                           "note": str(note or "")[:500],
                           "clearedUnknown": bool(cleared_unknown),
                           "clearedClaim": bool(cleared_claim)})
    return {"key": full, "cleared_unknown": bool(cleared_unknown),
            "cleared_claim": bool(cleared_claim), "found_in": where,
            "root": root, "note": str(note or "")}


def clear_claim(root, key):
    """只清残留 claim（不解除 unknown）。返回 {key, cleared_claim}。"""
    root = resolve_root(root)
    full, _where = _match_key(root, key)
    if not full:
        full = str(key or "")
    return {"key": full, "cleared_claim": bool(_remove(_p(root, DIR_CLAIMS, full))),
            "root": root}


def receipt_for(root, request):
    """按请求取回执文档（不存在返回 None）。"""
    root = resolve_root(root)
    req = request if isinstance(request, dict) else {}
    return _read_json(_p(root, DIR_RECEIPTS, request_key(req)))


def receipt_valid(root, request, output_path=None):
    """回执是否可信：请求严格相同 + 记录的每个输出文件存在且 sha256 一致。

    返回 {ok, reason, receipt}。output_path 给定时只校验该输出（其余输出按记录）。
    """
    root = resolve_root(root)
    req = request if isinstance(request, dict) else {}
    key = request_key(req)
    rec = _read_json(_p(root, DIR_RECEIPTS, key))
    if rec is None:
        return {"ok": False, "reason": "no_receipt", "key": key, "receipt": None}
    if (str(rec.get("key") or "") != key
            or canonical_json(rec.get("request") or {}) != canonical_json(req)):
        return {"ok": False, "reason": "request_mismatch", "key": key, "receipt": rec}
    rows = rec.get("outputs") or []
    if not rows:
        return {"ok": False, "reason": "no_outputs_recorded", "key": key, "receipt": rec}
    want = os.path.abspath(str(output_path)) if output_path else ""
    checked = 0
    for r in rows:
        p = str(r.get("path") or "")
        if want and os.path.normcase(os.path.abspath(p)) != os.path.normcase(want):
            continue
        checked += 1
        if not p or not r.get("exists") or not r.get("sha256"):
            return {"ok": False, "reason": "missing_output", "key": key,
                    "output": p, "receipt": rec}
        if not os.path.isfile(p):
            return {"ok": False, "reason": "output_gone", "key": key,
                    "output": p, "receipt": rec}
        if file_sha256(p) != r.get("sha256"):
            return {"ok": False, "reason": "sha256_mismatch", "key": key,
                    "output": p, "receipt": rec}
    if want and checked == 0:
        return {"ok": False, "reason": "output_not_in_receipt", "key": key,
                "output": want, "receipt": rec}
    return {"ok": True, "reason": "ok", "key": key, "receipt": rec}


def is_reusable(root, request, output_path=None):
    """精确请求缓存复用判据：is_reusable(...) -> bool（等价 receipt_valid(...)["ok"]）。"""
    try:
        return bool(receipt_valid(root, request, output_path=output_path).get("ok"))
    except Exception:                                   # noqa: BLE001
        return False


def status(root, request=None):
    """查账本状态；request 给定时聚焦该请求（key/unknown/claim/receipt/reusable）。"""
    root = resolve_root(root)
    req = request if isinstance(request, dict) else None
    key = request_key(req) if req is not None else ""
    claim_doc = _read_json(_p(root, DIR_CLAIMS, key)) if key else None
    unk = _read_json(_p(root, DIR_UNKNOWN, key)) if key else None
    rec = _read_json(_p(root, DIR_RECEIPTS, key)) if key else None
    state = "open"
    if key and os.path.exists(_p(root, DIR_UNKNOWN, key)):
        state = "unknown"
    elif key and os.path.exists(_p(root, DIR_CLAIMS, key)):
        state = "claimed"
    elif rec is not None:
        state = "receipt"
    out = {"root": root, "key": key, "state": state,
           "blocked": state in ("unknown", "claimed"),
           "unknown": unk, "claim": claim_doc, "receipt": rec}
    if key and req is not None:
        out["reusable"] = bool(receipt_valid(root, req).get("ok"))
    return out


def list_ledger(root=""):
    """列账本概览：claims / unknown / receipts / resolved 与逐条摘要。"""
    root = resolve_root(root)
    out = {"root": root, "claims": [], "unknown": [], "receipts": [], "resolved": [],
           "counts": {}}

    def rows(sub):
        d = os.path.join(root, sub)
        acc = []
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return acc
        for n in names:
            if not n.endswith(".json"):
                continue
            doc = _read_json(os.path.join(d, n))
            if doc is None:
                acc.append({"key": n[:-5], "corrupt": True})
            else:
                acc.append({"key": doc.get("key") or n[:-5],
                            "kind": doc.get("kind") or "",
                            "target": doc.get("target") or "",
                            "at": doc.get("atText") or "",
                            "error": (doc.get("error") or "")[:200],
                            "note": doc.get("note") or ""})
        return acc

    for sub, name in ((DIR_CLAIMS, "claims"), (DIR_UNKNOWN, "unknown"),
                      (DIR_RECEIPTS, "receipts"), (DIR_RESOLVED, "resolved")):
        out[name] = rows(sub)
        out["counts"][name] = len(out[name])
    return out


# ---------------------------------------------------------------- 外部音乐/音效授权（供 gates 接线）
# 字段与 tools/asset_license.py 保持同一口径：film.json
#   "assets": {"audio": [{"path","title","author","source","license","commercial"?,"credit_required"?}]}
# 另外：music.mode="file"（或 music.file 显式给出）表示用了外部配乐，必须在 assets.audio
# 里至少有一条对应登记；否则判 fail——"用了外部音乐却没出处"不能在门禁里静默放过。
_LIC_FALLBACK = {
    "CC0-1.0": (True, False), "CC-BY-4.0": (True, True), "CC-BY-3.0": (True, True),
    "CC-BY-SA-4.0": (True, True), "CC-BY-NC-4.0": (False, True),
    "CC-BY-NC-SA-4.0": (False, True), "CC-BY-ND-4.0": (True, True), "MIT": (True, False),
    "Apache-2.0": (True, False), "public-domain": (True, False), "owned": (True, False),
    "commissioned": (True, False), "youtube-audio-library": (True, False),
}
_MEDIA_REQUIRED = ("path", "title", "author", "source", "license")


def _load_asset_license():
    """找 tools/asset_license.py（技能内）；拷走技能目录时缺失 -> None，走内嵌最小校验。"""
    cands = []
    env = (os.environ.get("VS_ASSET_LICENSE") or "").strip()
    if env:
        cands.append(env)
    here = os.path.dirname(os.path.abspath(__file__))
    cands.append(os.path.normpath(os.path.join(here, os.pardir,
                                               "tools", "asset_license.py")))
    cands.append(os.path.join(os.getcwd(), "tools", "asset_license.py"))
    seen = set()
    for p in cands:
        if not p or p in seen or not os.path.isfile(p):
            continue
        seen.add(p)
        try:
            spec = importlib.util.spec_from_file_location("_vs_asset_license", p)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "check_film") and hasattr(mod, "check_entry"):
                return mod
        except Exception:                               # noqa: BLE001
            continue
    return None


def _fallback_check_entry(entry, idx=0):
    errors, warns = [], []
    if not isinstance(entry, dict):
        return ["#%d 不是对象（要 dict）" % idx], []
    for k in _MEDIA_REQUIRED:
        if not str(entry.get(k) or "").strip():
            errors.append("#%d 缺 %s" % (idx, k))
    lic = str(entry.get("license") or "").strip()
    if entry.get("commercial") is not None and not isinstance(entry.get("commercial"), bool):
        errors.append("#%d commercial 必须是 true/false 布尔值" % idx)
    if lic.lower().startswith("other:"):
        if entry.get("commercial") is None:
            errors.append("#%d 授权是 other:<说明>，必须同时写 commercial: true/false" % idx)
    elif lic and lic not in _LIC_FALLBACK:
        errors.append("#%d 不认识的授权 %r（自定义写 other:<说明>）" % (idx, entry.get("license")))
    elif lic in _LIC_FALLBACK and _LIC_FALLBACK[lic][0] is False and entry.get("commercial") is True:
        errors.append("#%d 授权 %s 不允许商用，但登记写了 commercial=true" % (idx, lic))
    src = str(entry.get("source") or "")
    if src and not (src.startswith("http://") or src.startswith("https://")):
        warns.append("#%d source 不是链接（离线素材写路径或说明也行）" % idx)
    return errors, warns


def media_license_report(film, base_dir=""):
    """外部音乐/音效授权体检（供 gates 接线）：返回三态 {status: pass|fail|skipped}。

    口径：
      * assets.audio 为空 / 未写，且没有声明外部配乐文件  -> skipped（没登记≠通过）
      * 有登记条目，全部通过                               -> pass
      * 任一条目缺字段 / 授权不可商用却写 commercial=true /
        用了外部配乐文件却没登记 -> fail（errors 逐条列出）
      * 登记了但文件不存在 -> warning（交付前必须落地）

    为什么 skipped 而不是 pass：只查"没写 assets"无法区分"全程序化合成"与"用了外部
    素材却没登记"；三态语义里没查就是 skipped，调用方（gates）可按自己的严格度决定。
    """
    if film is None:
        film = {}
    if not isinstance(film, dict):
        return {"status": "fail", "ok": False, "detail": "film 必须是对象",
                "errors": ["film 必须是对象（收到 %s）" % type(film).__name__],
                "warnings": [], "entries": [], "needs_credit": [],
                "declared": False, "engine": "none"}
    assets = film.get("assets")
    if assets is None:
        assets = {}
    if not isinstance(assets, dict):
        return {"status": "fail", "ok": False, "detail": "assets 必须是对象",
                "errors": ["assets 必须是对象"], "warnings": [], "entries": [],
                "needs_credit": [], "declared": False, "engine": "none"}
    audio = assets.get("audio") or []
    if not isinstance(audio, list):
        return {"status": "fail", "ok": False, "detail": "assets.audio 必须是数组",
                "errors": ["assets.audio 必须是数组"], "warnings": [], "entries": [],
                "needs_credit": [], "declared": False, "engine": "none"}
    errors, warns, entries, needs_credit = [], [], [], []
    mod = _load_asset_license()
    engine = "asset_license" if mod is not None else "embedded-minimal"
    for i, e in enumerate(audio):
        if mod is not None:
            try:
                errs, w2 = mod.check_entry(e, i)
            except Exception as exc:                    # noqa: BLE001
                errs, w2 = ["#%d 校验异常：%s" % (i, exc)], []
        else:
            errs, w2 = _fallback_check_entry(e, i)
        errors += errs
        warns += w2
        if errs or not isinstance(e, dict):
            continue
        entries.append(e)
        if mod is not None:
            try:
                if mod.needs_credit(e):
                    needs_credit.append(e)
            except Exception:                           # noqa: BLE001
                pass
        else:
            lic = str(e.get("license") or "").strip()
            if (lic in _LIC_FALLBACK and _LIC_FALLBACK[lic][1]) or e.get("credit_required"):
                needs_credit.append(e)
        p = str(e.get("path") or "")
        if p:
            real = p if os.path.isabs(p) else os.path.join(str(base_dir or ""), p)
            if not os.path.exists(real):
                warns.append("#%d 文件不存在：%s（登记了但没落地，交付前必须补齐）" % (i, p))
    # 外部配乐声明但未登记：music.mode=file / music.file / design.audio.music.file
    mus = film.get("music") if isinstance(film.get("music"), dict) else {}
    plan_mus = ((film.get("_style") or {}).get("music") or {}) if isinstance(film.get("_style"), dict) else {}
    ext_file = str(mus.get("file") or plan_mus.get("file") or "").strip()
    ext_mode = str(mus.get("mode") or "").strip().lower()
    wants_external = bool(ext_file) or ext_mode in ("file", "external", "provided")
    declared = bool(audio) or wants_external
    if wants_external:
        matched = False
        if ext_file:
            bn = os.path.basename(ext_file)
            stem = os.path.splitext(bn)[0]
            matched = any(os.path.basename(str(e.get("path") or "")) in (bn, stem + ".wav", stem + ".mp3")
                          or str(e.get("path") or "") == ext_file for e in entries)
        else:
            matched = bool(entries)
        if not matched:
            errors.append("声明了外部配乐（%s）但 assets.audio 里没有对应登记：外部音乐必须写清 "
                          "path/title/author/source/license"
                          % (ext_file or "music.mode=file"))
    if errors:
        status, detail = "fail", "%d 处授权问题" % len(errors)
    elif not declared:
        status = "skipped"
        detail = ("未登记任何外部音乐/音效（assets.audio 为空）：全由 musicgen/sfxkit 合成则无需授权；"
                  "若用了外部素材须在 film.json 的 assets.audio 登记出处与许可")
    else:
        status = "pass"
        detail = "%d 条外部音频登记授权完整（需署名 %d 条）" % (len(entries), len(needs_credit))
    return {"status": status, "ok": status == "pass", "detail": detail,
            "errors": errors, "warnings": warns, "entries": entries,
            "needs_credit": needs_credit, "declared": bool(declared),
            "engine": engine}


def media_license_gate(film, base_dir=""):
    """gate 友好别名：返回 {status, detail, errors, warnings, ...}，与 media_license_report 相同。"""
    return media_license_report(film, base_dir)


# ---------------------------------------------------------------- CLI
def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                               # noqa: BLE001
            pass


def _load_request_arg(text):
    """--request / --status / --verify：内联 JSON 或 JSON 文件路径。"""
    s = str(text or "").strip()
    if not s:
        raise ValueError("需要请求 JSON（内联字符串或 JSON 文件路径）")
    if os.path.isfile(s):
        with open(s, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    else:
        doc = json.loads(s)
    if isinstance(doc, dict) and "request" in doc and "params" not in doc and "kind" not in doc:
        doc = doc["request"]
    if not isinstance(doc, dict):
        raise ValueError("请求必须是 JSON 对象（normalize_request 的产物）")
    if "kind" in doc and "params" in doc and "schema" in doc:
        return doc
    return normalize_request(doc.get("kind", ""),
                             doc.get("params") or {k: v for k, v in doc.items()
                                                   if k not in ("kind", "target")},
                             target=doc.get("target", ""))


def _print_list(data, as_json):
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return
    print("== 调用账本：%s" % data["root"])
    print("  claims=%d  unknown=%d  receipts=%d  resolved=%d"
          % (data["counts"].get("claims", 0), data["counts"].get("unknown", 0),
             data["counts"].get("receipts", 0), data["counts"].get("resolved", 0)))
    for row in data["unknown"]:
        print("  [UNKNOWN] %s  %s/%s  %s  %s" % (row.get("key"), row.get("kind"),
                                                row.get("target"), row.get("at"),
                                                row.get("error")))
    for row in data["claims"]:
        print("  [CLAIM]   %s  %s/%s  %s" % (row.get("key"), row.get("kind"),
                                              row.get("target"), row.get("at")))
    if data["unknown"]:
        print("  解除阻塞（确认可重试）：python <SKILL_DIR>/scripts/callledger.py --root %s --resolve <key>"
              % data["root"])


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="外部调用纪律账本：claim / unknown 阻塞 / 回执 / 人工解除（纯标准库）")
    ap.add_argument("--root", default="", help="账本目录（缺省 work/callclaims 或 VS_CALL_LEDGER）")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--list", action="store_true", help="列当前 claims / unknown / receipts")
    ap.add_argument("--status", default="", metavar="REQUEST",
                    help="查某请求的状态（内联 JSON 或 JSON 文件）")
    ap.add_argument("--resolve", default="", metavar="KEY",
                    help="人工确认可重试：清 unknown+claim 并写审计（支持唯一前缀）")
    ap.add_argument("--clear-claim", default="", metavar="KEY", help="只清残留 claim")
    ap.add_argument("--note", default="", help="--resolve 的备注（为什么可以重试）")
    ap.add_argument("--verify", default="", metavar="REQUEST",
                    help="校验回执：请求一致且输出文件 sha256 完好")
    ap.add_argument("--output", default="", help="--verify 时只校验这个输出文件")
    ap.add_argument("--check-media-license", default="", metavar="FILM_JSON",
                    help="外部音乐/音效授权体检（film.json 的 assets.audio）")
    ap.add_argument("--base-dir", default="", help="--check-media-license 的相对路径基准")
    a = ap.parse_args(argv)
    root = resolve_root(a.root)
    try:
        if a.list:
            data = list_ledger(root)
            _print_list(data, a.json)
            if not a.json and data["unknown"]:
                return 1
            return 0
        if a.status:
            req = _load_request_arg(a.status)
            st = status(root, req)
            if a.json:
                print(json.dumps(st, ensure_ascii=False, indent=1))
            else:
                print("key=%s  state=%s  blocked=%s  reusable=%s"
                      % (st["key"], st["state"], st["blocked"], st.get("reusable")))
                if st.get("unknown"):
                    print("  未知原因：%s" % (st["unknown"].get("error") or "-"))
            return 0
        if a.resolve:
            res = resolve(root, a.resolve, note=a.note)
            if a.json:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                if res["cleared_unknown"] or res["cleared_claim"]:
                    print("已解除：key=%s（unknown=%s claim=%s）；可以重新发起了"
                          % (res["key"], res["cleared_unknown"], res["cleared_claim"]))
                else:
                    print("没有找到需要解除的标记：key=%r（用 --list 查看当前账本）" % a.resolve)
            return 0 if (res["cleared_unknown"] or res["cleared_claim"]) else 1
        if a.clear_claim:
            res = clear_claim(root, a.clear_claim)
            if a.json:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                print(("已清理 claim：%s" % res["key"]) if res["cleared_claim"]
                      else ("没有找到 claim：%r" % a.clear_claim))
            return 0 if res["cleared_claim"] else 1
        if a.verify:
            req = _load_request_arg(a.verify)
            res = receipt_valid(root, req, output_path=(a.output or None))
            if a.json:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                print("回执校验：%s（%s） key=%s"
                      % ("OK" if res["ok"] else "FAIL", res["reason"], res["key"]))
            return 0 if res["ok"] else 1
        if a.check_media_license:
            try:
                with open(a.check_media_license, "r", encoding="utf-8") as fh:
                    film = json.load(fh)
            except Exception as exc:                    # noqa: BLE001
                print("[失败] 读不了 film.json：%s" % exc, file=sys.stderr)
                return 2
            base = a.base_dir or os.path.dirname(os.path.abspath(a.check_media_license))
            res = media_license_report(film, base_dir=base)
            if a.json:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                print("外部音频授权：%s（%s；engine=%s）"
                      % (res["status"].upper(), res["detail"], res["engine"]))
                for e in res["errors"]:
                    print("  [FAIL] " + e)
                for w in res["warnings"]:
                    print("  [WARN] " + w)
            return 1 if res["status"] == "fail" else 0
        ap.print_help()
        return 0
    except ValueError as exc:
        print("[错误] %s" % exc, file=sys.stderr)
        return 2
    except CallBlocked as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
