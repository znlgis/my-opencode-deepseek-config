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


def patch(project, eid, ops):
    d, meta = _load(project, eid)
    if meta.get("applied"):
        return {"ok": False, "error": "already_applied", "message": "该实验已应用，不能继续改候选"}
    cur = _read_json(os.path.join(d, "candidate", meta["file"]))
    new = _apply_patch(cur, ops)
    _write_json(os.path.join(d, "candidate", meta["file"]), new)
    meta["revision"] = int(meta.get("revision") or 0) + 1
    meta["status"] = "patched"
    # 改动后旧的测试结论不再对应当前候选：apply 只认最近一次 run 的摘要。
    meta.pop("tested", None)
    _save(meta, d)
    return {"ok": True, "id": eid, "revision": meta["revision"], "status": "patched"}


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
        checks["baseline"] = {"filmcheck": _check_film(os.path.join(bdir, fname), root),
                              "precheck": _check_precheck(os.path.join(bdir, fname), os.path.join(d, "design.json"), root)}
        checks["candidate"] = {"filmcheck": _check_film(os.path.join(cdir, fname), root),
                               "precheck": _check_precheck(os.path.join(cdir, fname), os.path.join(d, "design.json"), root)}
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


def apply(project, eid, confirm=False):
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
    p = sub.add_parser("run"); p.add_argument("--id", required=True); p.add_argument("--frames", type=int, default=2)
    p = sub.add_parser("apply"); p.add_argument("--id", required=True); p.add_argument("--confirm", action="store_true")
    p = sub.add_parser("discard"); p.add_argument("--id", required=True)
    p = sub.add_parser("status"); p.add_argument("--id", default="")
    ap.add_argument("--json", action="store_true", dest="as_json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help(); return 2
    try:
        if a.cmd == "create": res = create(a.project, a.target)
        elif a.cmd == "patch": res = patch(a.project, a.id, json.loads(a.ops))
        elif a.cmd == "run": res = run(a.project, a.id, a.frames)
        elif a.cmd == "apply": res = apply(a.project, a.id, a.confirm)
        elif a.cmd == "discard": res = discard(a.project, a.id)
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
