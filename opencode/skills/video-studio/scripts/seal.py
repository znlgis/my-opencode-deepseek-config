# -*- coding: utf-8 -*-
"""seal.py — 交付前把评审材料冻成一个只读快照，事后能被复验。

为什么要有它
------------
这条产线的交付凭据不是"我说过了"，而是 out/film.mp4 + out/QC-REPORT.md +
work/review/ 里那批评审材料。问题在于它们**散在三处、随时会被下一次运行覆盖**：
重渲一次 film.mp4 变了、QC 报告重写、review 目录被新一版顶掉，于是"上一版交付时
评审看的是什么"再也拼不回来。seal 把当时那一套拷进 work/sealed/ 并写一份
带 sha256 的 MANIFEST.json：以后只要跑 seal.py --verify，就能证明"这份包没被动过"。

它不做的事
----------
不压缩、不转码、不校验视频内容（那是 gates/qatext 的活）。它只回答一个问题：
**这份快照里每个字节，还是封装那一刻的字节吗？**

用法（相对工程目录）
    python <SKILL_DIR>/scripts/seal.py --work work --out out --dest work/sealed
    python <SKILL_DIR>/scripts/seal.py --work work --out out --dest work/sealed --verify

退出码（与仓库其他门禁同口径）
    0 = 一致（--verify 打印 "SEAL OK n files"）
    1 = 校验出差异（逐条列出哪个文件、哪一项不符）
    2 = 包不完整/不存在（还没封、只剩一半、给了错的 --dest），要人先看清再动手

约束：只依赖标准库；Python 3.9 可运行；写盘用 tmp + os.replace（中途断掉不留半份
MANIFEST，否则下次 --verify 会基于坏清单做出"文件被改"的误判）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA = 1
MANIFEST = "MANIFEST.json"

# 打包清单：dest 内的相对路径 <- 工程内的来源。
# 为什么手动列而不是按目录整树拷：work/ 里有几百 MB 的中间产物（audio.wav / music.wav /
# segments/），整树拷既慢又会把"这版为什么是这样"的关键证据淹掉。这里只收交付时
# 评审真正会看的那几样，多一样少一样都要显式改这张表。
SEAL_ITEMS = (
    ("film.mp4", ("out", "film.mp4")),
    ("QC-REPORT.md", ("out", "QC-REPORT.md")),
    ("review", ("work", "review")),            # 整目录
    ("film.json", ("", "film.json")),
    ("FACTS.md", ("", "FACTS.md")),             # 可选
    ("design.json", ("work", "design.json")),
    ("gates.json", ("work", "gates.json")),
)

# 缺了这些，这一包就不算"交付凭据"，封装与校验都直接退 2 并点名。
REQUIRED = ("film.mp4", "QC-REPORT.md", "review", "film.json", "design.json", "gates.json")


def _setup_stdio():
    """输出被重定向时切 UTF-8（唯一实现在 stdio_setup，见该模块头注释）。"""
    from stdio_setup import setup_stdio
    setup_stdio()


def _sha256_file(path):
    """流式算 sha256：film.mp4 有几百 MB，一次性 read() 会把内存吃掉。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_out_dir(out):
    """--out 既可能是目录（默认 out）也可能是成片文件路径（make.py 的口径）；两种都收。"""
    if not out:
        return "out"
    p = os.path.abspath(out)
    if os.path.isfile(p):
        return os.path.dirname(p)
    ext = os.path.splitext(p)[1].lower()
    if ext in (".mp4", ".mov", ".webm", ".mkv", ".m4v"):
        # 文件还没生成：它所在目录才是"产出目录"，不要把文件名当目录名。
        return os.path.dirname(p)
    return p


def _iter_sources(work, out_dir, script, facts):
    """把 SEAL_ITEMS 展开成 (dst_rel, src_path) 列表；目录项递归展开成逐文件。

    目录项（review/）必须逐文件记账而不是"整目录一个哈希"：这样 --verify 才能
    指出到底是哪张帧图被换了，而不是只报一句"目录不一致"。
    """
    root = os.getcwd()
    rows = []
    for dst_rel, (src_dir, src_name) in SEAL_ITEMS:
        base = {"": root, "out": out_dir, "work": work}.get(src_dir, root)
        if dst_rel == "film.json" and script:
            src = os.path.abspath(script)
        elif dst_rel == "FACTS.md" and facts:
            src = os.path.abspath(facts)
        else:
            src = os.path.join(base, src_name)
        if os.path.isdir(src):
            for cur, _dirs, names in os.walk(src):
                for name in sorted(names):
                    full = os.path.join(cur, name)
                    rel = os.path.relpath(full, src).replace(os.sep, "/")
                    rows.append((dst_rel + "/" + rel, full))
        elif os.path.isfile(src):
            rows.append((dst_rel, src))
    return rows


def _content_hash(files):
    """整包指纹：把所有 (dst, sha256, bytes) 按 dst 排序后一起哈希。

    为什么不能只信 MANIFEST 里逐文件的 sha256：清单本身也可能被改（有人手工编辑、
    或拷到别处时被工具重排）。contentHash 是"清单 + 内容"的一把总钥匙，抄送/备份时
    比一长串文件哈希更好核对。
    """
    h = hashlib.sha256()
    for row in sorted(files, key=lambda r: r["dst"]):
        h.update(("%s|%s|%d\n" % (row["dst"], row["sha256"], int(row["bytes"]))).encode("utf-8"))
    return h.hexdigest()[:16]


def _load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def _run_id(work):
    """运行编号取 gates.json 的 runId（那是这一版的门禁账本标签）；没有就留空。"""
    g = _load_json(os.path.join(work, "gates.json"), default=None)
    if isinstance(g, dict):
        return str(g.get("runId") or "")
    return ""


def _missing_required(work, out_dir, script, facts):
    """返回缺项名字列表：封装前先一次性点清楚，别拷到一半才发现少东西。"""
    found = set()
    for dst_rel, _src in _iter_sources(work, out_dir, script, facts):
        found.add(dst_rel.split("/", 1)[0])
    return [name for name in REQUIRED if name not in found]


def cmd_seal(a):
    work = a.work
    out_dir = _resolve_out_dir(a.out)
    missing = _missing_required(work, out_dir, a.script, a.facts)
    if missing:
        print("[seal] 包不完整，缺 %d 项：%s" % (len(missing), "、".join(missing)))
        for name, need in (("film.mp4", "先出片"),
                           ("QC-REPORT.md", "先跑 make.py verify"),
                           ("review", "先跑 make.py verify --review"),
                           ("design.json", "先确认提案（propose.py --confirm）"),
                           ("gates.json", "先跑一次门禁（render.py --stage qa）")):
            if name in missing:
                print("  - %s：%s" % (name, need))
        return 2
    dest = os.path.abspath(a.dest)
    if os.path.isdir(dest) and os.listdir(dest) and not a.force:
        # 已有内容且不是空目录：默认拒绝，避免把上一版快照的残留和新的一版混在一起
        # （混起来 --verify 会出现"清单里没有的文件"这类说不清的差异）。
        # 确实是重新封装就加 --force（会先清空 dest）。
        print("[seal] %s 已存在且非空；重新封装加 --force（会清空该目录）" % dest)
        return 2
    if a.force and os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(dest, exist_ok=True)

    rows, total = [], 0
    t0 = time.time()
    for dst_rel, src in _iter_sources(work, out_dir, a.script, a.facts):
        dst = os.path.join(dest, dst_rel.replace("/", os.sep))
        parent = os.path.dirname(dst)
        if parent:
            os.makedirs(parent, exist_ok=True)
        shutil.copy2(src, dst)          # copy2 保 mtime：快照要能回答"这是哪一刻的文件"
        st = os.stat(src)
        rows.append({"src": os.path.relpath(os.path.abspath(src), os.path.abspath(os.getcwd())),
                     "dst": dst_rel, "bytes": int(st.st_size),
                     "sha256": _sha256_file(dst), "mtime": round(float(st.st_mtime), 3)})
        total += int(st.st_size)
    manifest = {"schema": SCHEMA,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "contentHash": _content_hash(rows),
                "runId": _run_id(work),
                "fileCount": len(rows),
                "bytesTotal": total,
                "dest": dest,
                "files": rows}
    path = os.path.join(dest, MANIFEST)
    # tmp + replace：写到一半被杀掉时，dest 里要么没有 MANIFEST、要么是完整的一份，
    # 不会留下一个半截 JSON 让下次 --verify 判成"清单坏了"。
    tmp = path + ".part-%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
        fh.write("\n")
    os.replace(tmp, path)
    print("[seal] 已封装 %d 个文件 / %.1f MB -> %s" % (len(rows), total / 1048576.0, dest))
    print("  contentHash=%s  runId=%s  用时 %.1fs"
          % (manifest["contentHash"], manifest["runId"] or "-", time.time() - t0))
    print("  清单：%s" % path)
    print("  复核：python <SKILL_DIR>/scripts/seal.py --work %s --out %s --dest %s --verify"
          % (work, a.out, a.dest))
    return 0


def cmd_verify(a):
    dest = os.path.abspath(a.dest)
    path = os.path.join(dest, MANIFEST)
    if not os.path.isdir(dest):
        print("[verify] 目录不存在：%s（还没封装过？）" % dest)
        return 2
    if not os.path.isfile(path):
        print("[verify] %s 里没有 %s：不是一份封装快照（或封装没跑完）" % (dest, MANIFEST))
        return 2
    manifest = _load_json(path, default=None)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        print("[verify] %s 不是合法清单（JSON 坏了或结构不对）" % path)
        return 2
    diffs = []
    for row in manifest["files"]:
        dst_rel = str(row.get("dst") or "")
        full = os.path.join(dest, dst_rel.replace("/", os.sep))
        if not os.path.isfile(full):
            diffs.append("%s：文件不见了" % dst_rel)
            continue
        actual_bytes = os.path.getsize(full)
        if actual_bytes != int(row.get("bytes") or 0):
            diffs.append("%s：大小 %d != 清单 %s" % (dst_rel, actual_bytes, row.get("bytes")))
            continue
        actual = _sha256_file(full)
        if actual != str(row.get("sha256") or ""):
            diffs.append("%s：sha256 %s != 清单 %s"
                         % (dst_rel, actual[:16], str(row.get("sha256"))[:16]))
    # 清单之外多出来的文件不算"内容被改"（评审时可以往包里放笔记），但必须报出来，
    # 否则 --dest 误指到已有工作目录时，会得到一句莫名其妙的 "SEAL OK"。
    listed = {str(r.get("dst") or "") for r in manifest["files"]}
    extra = []
    for cur, _dirs, names in os.walk(dest):
        for name in sorted(names):
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, dest).replace(os.sep, "/")
            if rel != MANIFEST and rel not in listed:
                extra.append(rel)
    if diffs:
        print("[verify] 校验失败：%d 处与清单不符" % len(diffs))
        for line in diffs[:20]:
            print("  - " + line)
        if len(diffs) > 20:
            print("  ...另有 %d 处" % (len(diffs) - 20))
        return 1
    # 逐文件都过了，再复核一次整包指纹：它把"清单顺序/内容"也纳入计算，
    # 能发现"文件都对但清单本身被编辑过"这一档。
    if _content_hash(manifest["files"]) != str(manifest.get("contentHash") or ""):
        print("[verify] 校验失败：逐文件都对，但 contentHash 与清单记录不一致"
              "（MANIFEST.json 被编辑过？）")
        return 1
    print("SEAL OK %d files" % len(manifest["files"]))
    print("  contentHash=%s  runId=%s  封装于 %s"
          % (manifest.get("contentHash"), manifest.get("runId") or "-",
             manifest.get("createdAt") or "-"))
    if extra:
        print("  注意：清单外还有 %d 个文件（不影响本次判定）：%s"
              % (len(extra), "、".join(extra[:8])))
    return 0


def main(argv=None):
    _setup_stdio()
    ap = argparse.ArgumentParser(
        description="交付前冻结评审材料（film.mp4 / QC 报告 / review / design / gates），"
                    "写带 sha256 的 MANIFEST.json，事后可 --verify")
    ap.add_argument("--work", default="work", help="中间产物目录（默认 work）")
    ap.add_argument("--out", default="out",
                    help="产出目录（默认 out；也接受 out/film.mp4 这种文件路径）")
    ap.add_argument("--dest", default=os.path.join("work", "sealed"),
                    help="快照目录（默认 work/sealed）")
    ap.add_argument("--script", default="film.json", help="剧本路径（默认 film.json）")
    ap.add_argument("--facts", default="FACTS.md", help="事实清单（默认 FACTS.md；不存在不拷）")
    ap.add_argument("--verify", action="store_true", help="只校验已有快照（逐文件比对 sha256/bytes）")
    ap.add_argument("--force", action="store_true", help="dest 已存在时清空后重新封装")
    a = ap.parse_args(argv)
    try:
        return cmd_verify(a) if a.verify else cmd_seal(a)
    except OSError as e:
        print("[seal] 文件操作失败：%s" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
