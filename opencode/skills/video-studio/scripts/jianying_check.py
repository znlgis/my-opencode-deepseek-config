# -*- coding: utf-8 -*-
"""jianying_check.py — 剪映草稿结构化校验（把"导出后打不开"提前成本地失败）。

为什么需要
----------
jianying.py 只负责**生成**草稿（draft_content.json / draft_meta_info.json / 三份 body），
但没人校验它结构上`能不能被剪映打开`。实测坏法都是结构性的：duration 写成浮点秒而不是
整数微秒、segment.material_id 指向不存在的素材、target_timerange 写成字符串、三份 body
互相不一致。这些在导出那一刻就能本地判出来，不必等用户双击草稿报错。

判据（全部来自剪映草稿的真实结构，不依赖剪映本体）
--------------------------------------------------
  * 顶层必需键；
  * duration 必须是**正整数**（微秒）且与 tracks 里最晚结束点一致（容差 1ms）；
  * 每个 segment.material_id 必须在该草稿的 materials 里存在；
  * target_timerange.start / .duration 必须是整数（微秒）；
  * 媒体路径必须是占位符（$MEDIA_DIR/...）或绝对路径；绝对路径必须真实存在；
  * 三份 body 若同时存在，draft_id / duration / canvas_config 必须一致。

CLI::

    python jianying_check.py --draft work/jianying/draft
    python jianying_check.py --draft work/jianying/draft --json
    python jianying_check.py --selftest
"""
from __future__ import annotations

import argparse
import json
import os
import sys

REQUIRED_TOP = ("canvas_config", "duration", "materials", "tracks", "version")
BODY_FILES = ("draft_content.json", "draft_meta_info.json", "draft_body.json")
# 三份 body 的职责不同：剪映真实草稿里 duration/canvas_config 只在 content/body 上，元信息
# 文件只有 draft_id（无 duration/canvas_config）。所以按文件分别要求关键字段，而不是对每份
# 统一要求三项；否则拿真实草稿去校验会被误报"缺 duration"。
_REQUIRED_BODY_KEYS = {
    "draft_content.json": ("duration", "canvas_config"),
    "draft_meta_info.json": ("draft_id",),
    "draft_body.json": ("duration", "canvas_config"),
}


def _setup_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:                                   # noqa: BLE001
            pass


def _iter_segments(doc):
    for tr in (doc.get("tracks") or []):
        for seg in (tr.get("segments") or []):
            if isinstance(seg, dict):
                yield seg


def _material_groups(doc):
    """遍历 materials：dict（videos / audios 分组）与 list（无分组）两种形态都支持。"""
    mats = doc.get("materials") or {}
    if isinstance(mats, dict):
        for name, group in mats.items():
            if isinstance(group, list):
                yield str(name), [m for m in group if isinstance(m, dict)]
    elif isinstance(mats, list):
        yield "list", [m for m in mats if isinstance(m, dict)]


def _material_ids(doc):
    ids = set()
    for _group, items in _material_groups(doc):
        for m in items:
            if m.get("id"):
                ids.add(str(m["id"]))
    return ids


def _int_us(value):
    """微秒必须是**整数**（bool 不算，浮点/字符串都不算）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def check_draft(doc, *, base_dir="", check_media_paths=True):
    """校验一份 draft_content.json 结构。返回 {ok, errors:[], warns:[]}。"""
    errors, warns = [], []
    if not isinstance(doc, dict):
        return dict(ok=False, errors=["草稿不是一个对象（顶层必须是 dict）"], warns=[])
    for k in REQUIRED_TOP:
        if k not in doc:
            errors.append("缺顶层键 %r" % k)
    dur = _int_us(doc.get("duration"))
    if dur is None:
        errors.append("duration 必须是整数微秒（实际 %r，%s）"
                      % (doc.get("duration"), type(doc.get("duration")).__name__))
    elif dur <= 0:
        errors.append("duration 必须为正（实际 %d）" % dur)
    ids = _material_ids(doc)
    latest_end = 0
    for i, seg in enumerate(_iter_segments(doc)):
        mid = seg.get("material_id")
        if mid is None:
            errors.append("第 %d 个 segment 缺 material_id" % i)
        elif str(mid) not in ids:
            errors.append("第 %d 个 segment 的 material_id=%r 在 materials 里不存在（剪映会打不开）"
                          % (i, mid))
        tr = seg.get("target_timerange") or {}
        st = _int_us(tr.get("start"))
        du = _int_us(tr.get("duration"))
        if st is None or du is None:
            errors.append("第 %d 个 segment 的 target_timerange.start/duration 必须是整数微秒（实际 %r）"
                          % (i, tr))
        else:
            latest_end = max(latest_end, st + du)
    if dur and latest_end and abs(dur - latest_end) > 1000:
        errors.append("duration=%d 与 tracks 最晚结束点 %d 差 %dus（>1ms）"
                      % (dur, latest_end, abs(dur - latest_end)))
    if check_media_paths:
        base = str(base_dir or "")
        # 真实剪映草稿的媒体路径在 materials[*].path：segment 只有 material_id 指向素材，
        # 没有 _media_path 这种字段。过去只读 seg._media_path，而全仓没有任何生成器写它，
        # 于是这条判据在**生产数据上恒不触发**——素材盘里的文件被删了，校验器照样说结构合法。
        # 两个来源都收：materials 是权威（真实草稿），seg._media_path 兼容旧/合成草稿。
        found = []
        for i, seg in enumerate(_iter_segments(doc)):
            path = seg.get("_media_path") or seg.get("media_path") or ""
            if path:
                found.append(("第 %d 个 segment 的媒体路径" % i, path))
        for group, items in _material_groups(doc):
            for k, m in enumerate(items):
                path = m.get("path") or ""
                if path:
                    found.append(("materials.%s[%d] 的媒体路径" % (group, k), path))
        seen = set()
        for label, path in found:
            path = str(path)
            if path in seen:
                continue                    # 同一文件被多个素材引用：只报一次，别刷屏
            seen.add(path)
            if path.startswith("$"):
                continue                    # 占位符：安装后由剪映侧替换
            if not os.path.isabs(path):
                errors.append("%s既不是占位符也不是绝对路径：%r" % (label, path))
                continue
            probe_path = path
            if base and not os.path.exists(probe_path):
                alt = os.path.join(base, os.path.basename(probe_path))
                probe_path = alt if os.path.exists(alt) else probe_path
            if not os.path.exists(probe_path):
                errors.append("%s指向的媒体文件不存在：%s" % (label, path))
    return dict(ok=not errors, errors=errors, warns=warns)


def check_bodies(base_dir):
    """三份 body 若同时存在，关键字段必须一致。"""
    found, docs = [], {}
    for name in BODY_FILES:
        p = os.path.join(str(base_dir), name)
        if not os.path.exists(p):
            continue
        found.append(name)
        try:
            with open(p, encoding="utf-8") as fh:
                docs[name] = json.load(fh)
        except (OSError, json.JSONDecodeError) as e:
            return dict(ok=False, errors=["%s 读不了：%s" % (name, e)], warns=[], found=found)
    errors = []
    for name in found:
        doc = docs[name]
        if not isinstance(doc, dict):
            errors.append("%s 顶层不是对象，无法做一致性校验" % name)
            continue
        for key in _REQUIRED_BODY_KEYS.get(name, ()):
            if key not in doc or doc.get(key) is None:
                errors.append("%s 缺关键字段 %r（该文件不能参与/通过一致性校验）" % (name, key))
    if len(found) < 2:
        warn = ["只找到 %d 份 body（%s）：一致性没法比（没比 != 通过）"
                % (len(found), " / ".join(found) or "无")]
        return dict(ok=not errors, errors=errors, warns=warn, found=found)
    # 只比较双方都有的字段；缺失已在上面按文件类型报过（元信息文件本来就没有 duration/canvas_config）。
    # draft_id 是"同一草稿"的身份：所有带 draft_id 的 body 都必须一致（旧实现漏了这个 key）。
    # 不在 draft_content 里强制 draft_id（真实剪映草稿的 content 可以没有），但只要 meta 带了，
    # 其余带 draft_id 的文件就必须与它相同。
    warns = []
    for key in ("draft_id", "duration", "canvas_config"):
        have = [(name, docs[name][key]) for name in found
                if isinstance(docs[name], dict) and key in docs[name]]
        if len(have) >= 2:
            first_name, first_val = have[0]
            for name, val in have[1:]:
                if val != first_val:
                    errors.append("%s 的 %r 与 %s 不一致（%r != %r）"
                                  % (name, key, first_name, val, first_val))
    if not any(isinstance(docs[name], dict) and "draft_id" in docs[name] for name in found):
        warns.append("所有 body 都没有 draft_id：无法核对是否同一草稿（没比 != 通过）")
    return dict(ok=not errors, errors=errors, warns=warns, found=found)


def _selftest():
    import tempfile

    ok = 0
    fails = []

    def check(name, fn):
        nonlocal ok
        try:
            fn()
            ok += 1
            print("  PASS", name)
        except AssertionError as e:
            fails.append((name, str(e)))
            print("  FAIL %s  -> %s" % (name, e))

    def good():
        return {
            "duration": 3_000_000,
            "version": 360000,
            "canvas_config": {"width": 1080, "height": 1920},
            "materials": {"videos": [{"id": "M1", "path": "$MEDIA_DIR/a.mp4"}],
                          "audios": [{"id": "A1", "path": "$MEDIA_DIR/a.wav"}]},
            "tracks": [{"type": "video", "segments": [
                {"material_id": "M1",
                 "target_timerange": {"start": 0, "duration": 3_000_000}}]}],
        }

    def t_good():
        r = check_draft(good())
        assert r["ok"], r["errors"]

    def t_float_duration():
        d = good()
        d["duration"] = 3.0
        r = check_draft(d)
        assert not r["ok"] and any("整数微秒" in e for e in r["errors"]), r["errors"]

    def t_dangling_material():
        d = good()
        d["tracks"][0]["segments"][0]["material_id"] = "NOPE"
        r = check_draft(d)
        assert any("不存在" in e for e in r["errors"]), r["errors"]

    def t_str_timerange():
        d = good()
        d["tracks"][0]["segments"][0]["target_timerange"] = {"start": "0", "duration": "3000000"}
        r = check_draft(d)
        assert any("整数微秒" in e for e in r["errors"]), r["errors"]

    def t_duration_mismatch():
        d = good()
        d["duration"] = 5_000_000
        r = check_draft(d)
        assert any("最晚结束点" in e for e in r["errors"]), r["errors"]

    def t_missing_media():
        with tempfile.TemporaryDirectory() as d:
            doc = good()
            doc["materials"]["videos"][0]["path"] = os.path.join(d, "nope.mp4")
            doc["tracks"][0]["segments"][0]["_media_path"] = os.path.join(d, "nope.mp4")
            r = check_draft(doc, base_dir=d)
            assert any("媒体文件不存在" in e for e in r["errors"]), r["errors"]

    def t_materials_path_missing():
        with tempfile.TemporaryDirectory() as d:
            # 真实剪映草稿的媒体路径只在 materials[*].path（segment 只有 material_id），
            # 这条判据必须在那里触发——只查 seg._media_path 时它恒不触发。
            doc = good()
            doc["materials"]["videos"][0]["path"] = os.path.join(d, "nope.mp4")
            r = check_draft(doc, base_dir=d)
            assert any("媒体文件不存在" in e for e in r["errors"]), r["errors"]

    def t_bodies_inconsistent():
        with tempfile.TemporaryDirectory() as d:
            a = good()
            b = good()
            b["duration"] = 4_000_000
            open(os.path.join(d, "draft_content.json"), "w", encoding="utf-8").write(json.dumps(a))
            open(os.path.join(d, "draft_body.json"), "w", encoding="utf-8").write(json.dumps(b))
            r = check_bodies(d)
            assert not r["ok"] and any("不一致" in e for e in r["errors"]), r

    def t_bodies_insufficient():
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "draft_content.json"), "w", encoding="utf-8").write(json.dumps(good()))
            r = check_bodies(d)
            assert r["ok"] and r["warns"], "只有一份 body 时必须说没比（没比 != 通过）：%r" % r

    def t_empty_materials_dangling():
        # materials 为空时 ids 为空集，旧实现 `elif ids and ...` 跳过 -> 悬空引用被放行。
        d = good()
        d["materials"] = {}
        d["tracks"][0]["segments"][0]["material_id"] = "NOPE"
        r = check_draft(d)
        assert not r["ok"] and any("不存在" in e for e in r["errors"]), r["errors"]

    def t_bodies_draft_id_mismatch():
        with tempfile.TemporaryDirectory() as d:
            meta = {"draft_id": "D-1", "draft_name": "x", "tm_duration": 3_000_000}
            body = good()
            body["draft_id"] = "D-2"
            open(os.path.join(d, "draft_meta_info.json"), "w", encoding="utf-8").write(json.dumps(meta))
            open(os.path.join(d, "draft_body.json"), "w", encoding="utf-8").write(json.dumps(body))
            r = check_bodies(d)
            assert not r["ok"] and any("draft_id" in e for e in r["errors"]), r

    def t_bodies_required_key_missing():
        with tempfile.TemporaryDirectory() as d:
            body = good()
            del body["duration"]
            open(os.path.join(d, "draft_content.json"), "w", encoding="utf-8").write(json.dumps(body))
            open(os.path.join(d, "draft_body.json"), "w", encoding="utf-8").write(json.dumps(good()))
            r = check_bodies(d)
            assert not r["ok"] and any("缺关键字段" in e for e in r["errors"]), r

    for name, fn in [
        ("合法草稿通过", t_good),
        ("浮点 duration 被抓", t_float_duration),
        ("悬空 material_id 被抓", t_dangling_material),
        ("字符串时间轴被抓", t_str_timerange),
        ("duration 与轨道不一致被抓", t_duration_mismatch),
        ("媒体文件缺失被抓", t_missing_media),
        ("materials 路径缺失被抓", t_materials_path_missing),
        ("三份 body 不一致被抓", t_bodies_inconsistent),
        ("body 不足时明说没比", t_bodies_insufficient),
        ("空 materials 的悬空 material_id 被抓", t_empty_materials_dangling),
        ("body 间 draft_id 不一致被抓", t_bodies_draft_id_mismatch),
        ("body 缺关键字段被抓", t_bodies_required_key_missing),
    ]:
        check(name, fn)
    print("-" * 60)
    print("PASS %d / FAIL %d（共 %d 条）" % (ok, len(fails), ok + len(fails)))
    return 0 if not fails else 1


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(description="剪映草稿结构化校验（导出前本地判，不依赖剪映本体）")
    ap.add_argument("--draft", default="", help="草稿目录（含 draft_content.json）或直接给 json 路径")
    ap.add_argument("--json", action="store_true", help="机读输出")
    ap.add_argument("--selftest", action="store_true", help="跑内置用例")
    a = ap.parse_args(argv)
    if a.selftest:
        return _selftest()
    if not a.draft:
        ap.print_help()
        return 0
    path = str(a.draft)
    if os.path.isdir(path):
        base, doc_path = path, os.path.join(path, "draft_content.json")
    else:
        base, doc_path = os.path.dirname(path), path
    if not os.path.exists(doc_path):
        print("[jianying_check] 找不到 %s" % doc_path)
        return 2
    try:
        with open(doc_path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        print("[jianying_check] %s 读不了：%s" % (doc_path, e))
        return 2
    res = check_draft(doc, base_dir=base)
    bodies = check_bodies(base)
    merged = dict(ok=res["ok"] and bodies["ok"],
                  errors=list(res["errors"]) + list(bodies["errors"]),
                  warns=list(res["warns"]) + list(bodies["warns"]))
    if a.json:
        sys.stdout.write(json.dumps(merged, ensure_ascii=False, indent=1) + "\n")
    else:
        for e in merged["errors"]:
            print("  [ERROR] %s" % e)
        for w in merged["warns"]:
            print("  [WARN]  %s" % w)
        print("结论：%s（%d error / %d warn）"
              % ("结构合法" if merged["ok"] else "结构不合法", len(merged["errors"]), len(merged["warns"])))
    return 0 if merged["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())