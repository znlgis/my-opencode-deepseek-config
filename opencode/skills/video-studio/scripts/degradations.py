# -*- coding: utf-8 -*-
"""degradations.py — 降级账本（work/degradations.json）：降级可以发生，但不能悄悄发生。

为什么需要它
------------
产线里有很多"出问题后退一步"的路径：TTS 重试后换句读完、字体找不到回退到系统字体、素材源被替换、
浏览器不可用退回 PIL、配乐生成失败改用静音/环境声……这些降级往往让流程"跑通了"，但成片质量已经
悄悄降了一档。ai-shortVideo-pipeline 的降级事件账本思路（仅借思想，净室重写）是把降级事件显式记到
work/degradations.json，交付摘要/QC 报告里能看见；**它不改变门禁三态语义**（pass/fail/skipped 仍由
gates.py 决定），只是把"这版为什么不是理想路径"留下证据。

事件格式（schema 1）
-------------------
    {"schema": 1, "updatedAt": "...", "events": [
      {"id": "deg-...", "at": "...", "category": "font_fallback", "stage": "frames",
       "code": "FONT_FALLBACK", "message": "找不到思源黑体，回退 Noto Sans SC",
       "fallback": "Noto Sans SC", "impact": "字形略有差异", "source": "preflight",
       "replaces": "Noto Sans SC"}]}

写入是 append-only + 原子替换（同目录 .tmp -> os.replace），上限 MAX_EVENTS 条（保留最近）；
连续重复（同 category+stage+code+message）不重复记账，避免重试循环把账本刷满。

用法
----
    python degradations.py --work work --list --json
    python degradations.py --work work --record --category tts_retry --stage tts \
        --message "第 2 句 edge-tts 失败后重试成功" --fallback edge-tts --impact "无"
    python degradations.py --work work --summary --json
    python degradations.py --work work --clear --confirm

退出码：0 = 成功（--list/--summary 即使 0 条事件也是成功）；2 = 参数/写盘错误。纯标准库、Python 3.9 语法。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

SCHEMA = 1
FILENAME = "degradations.json"
MAX_EVENTS = 200

# 约定类别（调用方也可用自定义字符串；这里只给常见类别的人读标签，便于 QC 报告汇总）
CATEGORIES = {
    "tts_retry": "TTS 重试",
    "tts_fallback": "TTS 回退后端",
    "font_fallback": "字体回退",
    "source_substitution": "素材替代/降级",
    "renderer_fallback": "渲染器回退（web→pil 等）",
    "music_fallback": "配乐回退",
    "sfx_fallback": "音效回退",
    "asr_unavailable": "ASR 复核不可用",
    "browser_unavailable": "浏览器采集不可用",
    "qa_skipped": "检查被跳过（非通过）",
    "other": "其他降级",
}


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def ledger_path(work="work"):
    """work 可以是目录，也可以直接是 degradations.json 文件路径。"""
    w = str(work or "work")
    if os.path.basename(os.path.normpath(w)) == FILENAME:
        return os.path.abspath(w)
    return os.path.join(os.path.abspath(w), FILENAME)


def _empty():
    return {"schema": SCHEMA, "updatedAt": "", "events": []}


def load(work="work"):
    """读账本；文件不存在返回空账本。坏 JSON/结构不对返回带 broken 标记的空账本（不抛，降级账本坏了不阻断出片）。"""
    p = ledger_path(work)
    if not os.path.isfile(p):
        return _empty()
    try:
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        d = _empty()
        d["broken"] = p
        return d
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        d = _empty()
        d["broken"] = p
        return d
    return data


def _atomic_write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def event_row(category, message, stage="", code="", fallback=None, impact=None,
              source="", replaces=None, **extra):
    """规范化一条降级事件（纯函数；不写盘）。"""
    cat = str(category or "other").strip() or "other"
    msg = str(message or "").strip()
    if not msg:
        raise ValueError("降级事件必须有 message（说清降级了什么）")
    row = {"id": "deg-%s-%s" % (time.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6]),
           "at": _now(), "category": cat, "label": CATEGORIES.get(cat, cat),
           "stage": str(stage or "").strip(), "code": str(code or cat).strip(),
           "message": msg[:400], "source": str(source or "").strip()}
    for k, v in (("fallback", fallback), ("impact", impact), ("replaces", replaces)):
        if v not in (None, ""):
            row[k] = str(v)[:200]
    for k, v in extra.items():
        if v not in (None, "") and not str(k).startswith("_"):
            row[str(k)] = v if isinstance(v, (int, float, bool, type(None))) else str(v)[:200]
    return row


def record(work="work", category="other", message="", stage="", code="", fallback=None,
           impact=None, source="", replaces=None, allow_duplicate=False, **extra):
    """追加一条降级事件并原子落盘。-> {ok, event, appended, path, count}。"""
    p = ledger_path(work)
    data = load(work)
    data.pop("broken", None)
    events = list(data.get("events") or [])
    row = event_row(category, message, stage=stage, code=code, fallback=fallback,
                    impact=impact, source=source, replaces=replaces, **extra)
    key = (row["category"], row["stage"], row["code"], row["message"])
    if not allow_duplicate and events:
        last = events[-1] if isinstance(events[-1], dict) else {}
        if (last.get("category"), last.get("stage"), last.get("code"), last.get("message")) == key:
            return {"ok": True, "event": last, "appended": False, "path": p, "count": len(events),
                    "deduplicated": True}
    events.append(row)
    events = events[-MAX_EVENTS:]
    data.update({"schema": SCHEMA, "updatedAt": _now(), "events": events})
    _atomic_write(p, data)
    return {"ok": True, "event": row, "appended": True, "path": p, "count": len(events)}


def record_to_file(path, **kw):
    """等价于 record(work=<file>)：path 直接是 degradations.json。"""
    return record(work=path, **kw)


def summary(work="work"):
    """汇总：总条数、按类别/阶段计数、最近事件、是否有坏账本。"""
    data = load(work)
    events = [e for e in (data.get("events") or []) if isinstance(e, dict)]
    by_cat, by_stage = {}, {}
    for e in events:
        c = str(e.get("category") or "other")
        s = str(e.get("stage") or "-")
        by_cat[c] = by_cat.get(c, 0) + 1
        by_stage[s] = by_stage.get(s, 0) + 1
    return {"schema": SCHEMA, "path": ledger_path(work), "total": len(events),
            "byCategory": by_cat, "byStage": by_stage, "broken": bool(data.get("broken")),
            "events": events[-20:], "updatedAt": data.get("updatedAt") or ""}


def count(work="work"):
    return len([e for e in (load(work).get("events") or []) if isinstance(e, dict)])


def report_lines(work="work", limit=10):
    """给 QC 报告/交付摘要用的简短降级清单（无事件返回 []；有则明说这不是通过）。"""
    data = load(work)
    events = [e for e in (data.get("events") or []) if isinstance(e, dict)]
    if not events:
        return []
    lines = ["## 降级记录（共 %d 条；降级不改变门禁三态，但必须如实暴露）" % len(events), ""]
    if data.get("broken"):
        lines += ["- [WARN] degradations.json 损坏读不了：降级事件无法核对（这不是「没有降级」）", ""]
    for e in events[-limit:]:
        bits = [str(e.get("category") or "other")]
        if e.get("stage"):
            bits.append("stage=%s" % e["stage"])
        if e.get("fallback"):
            bits.append("fallback=%s" % e["fallback"])
        line = "- [%s] %s" % ("/".join(bits), e.get("message") or "")
        if e.get("impact"):
            line += "（影响：%s）" % e["impact"]
        lines.append(line)
    if len(events) > limit:
        lines.append("- …其余 %d 条见 `%s`" % (len(events) - limit, FILENAME))
    lines.append("")
    return lines


def format_summary(data, prefix="[degradations] "):
    d = data if isinstance(data, dict) else {}
    head = prefix + "降级账本：%d 条事件" % int(d.get("total") or 0)
    if d.get("broken"):
        head += "（账本损坏读不了，不能当作没有降级）"
    if d.get("byCategory"):
        head += "；按类别 " + "、".join("%s×%d" % (k, v) for k, v in sorted(d["byCategory"].items()))
    return head


def clear(work="work", confirm=False):
    """清空账本（必须 confirm=True）。"""
    if confirm is not True:
        return {"ok": False, "error": "confirmation_required", "message": "清空降级账本需要显式 confirm=true"}
    p = ledger_path(work)
    existed = os.path.isfile(p)
    if existed:
        os.remove(p)
    return {"ok": True, "path": p, "deleted": existed}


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
    ap = argparse.ArgumentParser(prog="degradations.py",
                                 description="降级账本：记录 TTS 重试/字体回退/素材降级等事件到 work/degradations.json")
    ap.add_argument("--work", default="work", help="work 目录（默认 work）")
    ap.add_argument("--list", action="store_true", dest="do_list", help="列出全部降级事件（只读）")
    ap.add_argument("--summary", action="store_true", help="只读摘要")
    ap.add_argument("--record", action="store_true", help="追加一条降级事件")
    ap.add_argument("--category", default="other")
    ap.add_argument("--stage", default="")
    ap.add_argument("--code", default="")
    ap.add_argument("--message", default="")
    ap.add_argument("--fallback", default=None)
    ap.add_argument("--impact", default=None)
    ap.add_argument("--replaces", default=None)
    ap.add_argument("--source", default="cli")
    ap.add_argument("--clear", action="store_true")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--json", action="store_true", dest="as_json")
    a = ap.parse_args(argv)
    try:
        if a.record:
            res = record(a.work, a.category, a.message, stage=a.stage, code=a.code,
                         fallback=a.fallback, impact=a.impact, source=a.source, replaces=a.replaces)
        elif a.clear:
            res = clear(a.work, confirm=a.confirm)
        elif a.do_list:
            d = load(a.work)
            res = {"ok": True, "events": d.get("events") or [], "count": len(d.get("events") or []),
                   "broken": bool(d.get("broken"))}
        else:
            res = summary(a.work)
            res["ok"] = True
    except (OSError, ValueError) as exc:
        res = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if a.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    elif a.do_list:
        for e in res.get("events") or []:
            print("- [%s] %s %s" % (e.get("category"), e.get("message"), ("（%s）" % e.get("impact")) if e.get("impact") else ""))
    else:
        print(format_summary(summary(a.work) if res.get("ok") else res))
    return 0 if res.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
